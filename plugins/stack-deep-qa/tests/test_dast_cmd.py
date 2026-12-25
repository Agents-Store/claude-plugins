"""`dast_cmd.py`: one replay of a `DAST-` candidate on its single URL, run through the guard and the scanner network.

No test here touches a real Docker engine or a real scanner: a scripted runner answers every command and writes the output
the scanner would have left, the egress proxy's `start` and `stop` are replaced by recorders, and the templates folder is a
temporary one."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
from unittest import mock

from helpers import *  # noqa: F401,F403
import common
import dast_cmd
import dast_import
import egress
import findings
import provision
import scanrun
import secrets_scrub
import tools

RUN = "20261209-101500-abcd"
PORT = 49153
BASE = "http://127.0.0.1:%d" % PORT
TOKENS = {"DEEP_QA_ALICE_TOKEN": "tok-alice-example", "DEEP_QA_BOB_TOKEN": "tok-bob-example"}
LOCK = provision.load_lock()
FIXTURES = PLUGIN / "tests" / "fixtures"
DALFOX_REF = provision.image_ref("dalfox", LOCK)
SCOPE = """version: 1
project: acme-shop
capability_level: L2
lease_budget_eur: 0
targets:
  - id: local-ip
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 5, burst: 10}
  - id: slow
    kind: host
    match: slow.example.test
    env: staging
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 0.5, burst: 2}
  - id: medium
    kind: host
    match: medium.example.test
    env: staging
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 1.5, burst: 2}
  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan, exploit]
    rate: {rps: 5, burst: 10}
roles:
  - name: alice
    token: ${DEEP_QA_ALICE_TOKEN}
  - name: bob
    token: ${DEEP_QA_BOB_TOKEN}
"""
NUCLEI_LOG = ("[INF] Templates loaded for current scan: 1\n[INF] Targets loaded for current scan: 1\n"
              "[INF] Scan completed in 1.2s. 1 matches found.\n")
STAGING = "http://shop.example.test"
THIRD_PARTY = ("remote-payloads", "remote-wordlists", "blind", "blind-oob", "blind-oob-secret", "blind-oob-wait", "custom-blind-xss-payload",
               "analyze-external-js", "follow-redirects")


def sha16(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def allow_all():
    judge = mock.Mock()
    judge.decide.return_value = mock.Mock(verdict="allow", target_id="staging")
    return judge


def make_candidate(tool, oracle, uri, param=None, *, method="GET", template=None, role=None):
    """A candidate as `dast_import` writes it, and its evidence file's content."""
    from urllib.parse import urlsplit
    from app_model import norm_path
    path = norm_path(urlsplit(uri).path or "/")
    key = "%s|%s|%s|%s|%s" % (tool, oracle, method, path, param or "")
    digest = sha16(key)
    location = {"method": method, "uri": uri}
    if param:
        location["parameter"] = param
    candidate = {"id": "DAST-" + digest[:8], "tool": tool, "title": "demo " + oracle, "surface": "security", "kind": "security",
                 "severity": "high", "oracle": oracle, "route": "%s %s" % (method, path), "signature": "|".join((tool, oracle, method, path, param or "-")),
                 "rule_id": oracle, "oracle_level": 1, "reproductions": {"passed": 1, "attempts": 1},
                 "invocation": {"tool": tool, "mode": "full", "role": role}, "location": location,
                 "evidence": ["evidence/dast/%s/%s.json" % (tool, digest)]}
    evidence = {"tool": tool, "oracle": oracle, "uri": uri, "method": method, "request": {"line": "GET %s HTTP/1.1" % path, "header_names": []}}
    if template:
        evidence["template"] = template
    return candidate, evidence


class Replay(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        doc = {"schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [], "services": {"web": {"3000": PORT}}}
        (self.run_dir / "env.json").write_text(json.dumps(doc))
        self.templates = make_project(self, {"nuclei-templates-10.5.4/dast/x.yaml": "id: demo\n"}) / "nuclei-templates-10.5.4"
        self.seen, self.notes, self.private, self.egress_calls, self.order = [], [], {}, [], []
        self.engine_rows = []
        self.guard_status = 0
        self.writes = (0, 1)                   # the exit codes with which the scripted scanner leaves its report
        self.image = True
        self.output = {}                      # tool -> text the scanner leaves in its folder
        self.log = ""
        self.explode = False
        for stream in ("sys.stderr", "sys.stdout"):
            quiet = mock.patch(stream, io.StringIO())
            quiet.start()
            self.addCleanup(quiet.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    # ---- fixtures

    def store(self, candidate, evidence=None):
        folder = self.run_dir / "candidates"
        folder.mkdir(exist_ok=True)
        path = folder / ("dast-%s.json" % candidate["tool"])
        known = json.loads(path.read_text())["candidates"] if path.exists() else []
        known = [c for c in known if c["id"] != candidate["id"]]          # the same issue stored again replaces the earlier copy
        path.write_text(json.dumps({"candidates": known + [candidate]}))
        if evidence is not None:
            target = self.run_dir / candidate["evidence"][0]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(evidence))
        return candidate["id"]

    def zap_candidate(self, oracle="zap-40018", uri=BASE + "/rest/products/search?q=apple&lang=en", param="q", **kw):
        return self.store(*make_candidate("zap", oracle, uri, param, **kw))

    def nuclei_candidate(self, oracle="nuclei-error-based-sqli", template="error-based-sqli", uri=BASE + "/rest/products/search?q=apple",
                         param="q", **kw):
        return self.store(*make_candidate("nuclei", oracle, uri, param, template=template, **kw))

    def dalfox_candidate(self, uri=BASE + "/search?q=probe", param="q", **kw):
        return self.store(*make_candidate("dalfox", "dalfox-xss", uri, param, **kw))

    # ---- the scripted runner

    def runner(self, argv, **kw):
        argv = list(argv)
        self.seen.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image else 1), "", ""
        if argv[:3] == ["docker", "ps", "-a"]:
            return 0, "\n".join(json.dumps(r) for r in self.engine_rows) + "\n", ""
        if argv[:2] == ["docker", "rm"]:
            self.order.append("rm")
            return 0, "", ""
        if any(w.endswith("qa_guard.py") for w in argv[:3]):
            self.guard_argv = argv
            for word in argv:
                for suffix in (":/cfg/dalfox.json:ro", ":/cfg/secrets.yaml:ro"):
                    if word.endswith(suffix):
                        path = Path(word[:-len(suffix)])
                        self.private["file"] = (stat.S_IMODE(path.stat().st_mode), path.read_text(), path, stat.S_IMODE(path.parent.stat().st_mode))
            if "--env-file" in argv:
                path = Path(argv[argv.index("--env-file") + 1])
                self.private["env"] = (stat.S_IMODE(path.stat().st_mode), path.read_text(), path)
            if self.explode:
                raise OSError("the runner broke")
            self.folder = next((Path(w.split(":")[0]) for w in argv if w.endswith((":/out:rw", ":/zap/work:rw"))), None)
            self.files = {p.name: p.read_text() for p in self.folder.iterdir() if p.is_file()} if self.folder else {}
            tool = self.folder.parent.name if self.folder else None
            if self.guard_status in self.writes and tool in self.output:
                name = {"zap": "report.json", "nuclei": "nuclei.jsonl", "dalfox": "dalfox.json"}[tool]
                (self.folder / name).write_text(self.output[tool])
            return self.guard_status, self.log, "err"
        return 0, "", ""

    def main(self, *args, env=None, judge=None, dry=False):
        out = io.StringIO()
        fake_start = lambda root, run_id, allowed, **kw: (self.egress_calls.append(("start", run_id, list(allowed))) or
                                                          egress.Egress(egress.network_in(run_id), "http://%s:3128" % egress.proxy_name(run_id),
                                                                        egress.proxy_name(run_id)))
        fake_stop = lambda root, run_id, runner=None: (self.egress_calls.append(("stop", run_id)), self.order.append("stop")) and 0
        patches = [mock.patch.object(dast_cmd, "RUNNER", self.runner), mock.patch.object(scanrun.egress, "start", fake_start),
                   mock.patch.object(scanrun.egress, "stop", fake_stop), mock.patch.dict(os.environ, {**TOKENS, **(env or {})}),
                   mock.patch.object(scanrun.common, "note", lambda root, run, detail, *, surface: self.notes.append(dict(detail))),
                   mock.patch.object(provision, "release_path", lambda name, lock, environ: self.templates),
                   mock.patch("sys.stdout", out)]
        if judge is not None:
            patches.append(mock.patch.object(dast_cmd, "_judge", lambda root, run, flow=None: judge))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            rc = dast_cmd.main(["--root", str(self.root), *args, *(["--dry-run"] if dry else [])])
        return rc, out.getvalue()

    def replay(self, cid, *extra, **kw):
        return self.main("replay", "--run", RUN, "--candidate", cid, *extra, **kw)

    def result(self, cid, *extra, **kw):
        rc, out = self.replay(cid, *extra, **kw)
        self.assertEqual(rc, 0, out)
        return json.loads(out.strip().splitlines()[-1])

    def dry(self, cid, *extra, **kw):
        rc, out = self.replay(cid, *extra, dry=True, **kw)
        self.assertEqual(rc, 0, out)
        return json.loads(out)

    @staticmethod
    def tail(argv):
        return argv[argv.index("--") + 1:]

    @staticmethod
    def inside(argv, ref):
        tail = argv[argv.index("--") + 1:]
        return tail[tail.index(ref) + 1:]


class Choice(Replay):
    """What a candidate is replayed with."""

    def test_a_zap_candidate_runs_only_its_rule_on_its_url(self):               # Task 8 stub: test_replay_runs_only_the_candidates_rule_on_its_url
        cid = self.zap_candidate()
        shown = self.dry(cid)
        self.assertEqual((shown["tool"], shown["scanner"], shown["fallback"]), ("zap", "zap", None))
        self.assertEqual(self.result(cid)["replayer"], "zap")
        plan = scope_plan(self.files["plan.yaml"])
        self.assertEqual(plan["env"]["contexts"][0]["urls"], [BASE + "/rest/products/search"])             # the path: ZAP attacks nothing under a query
        kinds = [j["type"] for j in plan["jobs"]]
        self.assertEqual(kinds, ["requestor", "passiveScan-wait", "activeScan", "report", "report"])
        active = plan["jobs"][2]
        self.assertEqual(active["policyDefinition"]["defaultThreshold"], "Off")
        self.assertEqual([r["id"] for r in active["policyDefinition"]["rules"]], [40018])         # every other rule is off
        self.assertEqual(plan["jobs"][0]["requests"], [{"url": BASE + "/rest/products/search?q=apple&lang=en", "method": "GET"}])
        guard = self.guard_argv
        self.assertEqual(guard[guard.index("--class") + 1], "active-scan")
        self.assertEqual(guard[guard.index("--surface") + 1], "security")
        self.assertEqual(guard[guard.index("--target") + 1], BASE + "/rest/products/search")     # the guard sees the URL, never its query
        self.assertEqual(tools.required_class(self.tail(guard)), "active-scan")

    def test_a_nuclei_candidate_runs_its_one_template_on_its_url(self):
        cid = self.nuclei_candidate()
        self.log = NUCLEI_LOG
        result = self.result(cid)
        self.assertEqual(result["replayer"], "nuclei")
        args = self.inside(self.guard_argv, provision.image_ref("nuclei", LOCK))
        self.assertEqual((args[args.index("-id") + 1], args[args.index("-u") + 1]), ("error-based-sqli", BASE + "/rest/products/search?q=apple"))
        self.assertEqual(args[args.index("-t") + 1], "/templates/dast")
        self.assertNotIn("-l", args)
        self.assertIn(str(self.templates) + ":/templates:ro", self.guard_argv)
        self.assertEqual(self.guard_argv[self.guard_argv.index("--class") + 1], "active-scan")
        self.assertEqual(tools.tool_of(self.tail(self.guard_argv)), "nuclei")

    def test_sqli_candidates_are_confirmed_by_a_second_scanner_run(self):       # no sqlmap (owner)
        self.log = NUCLEI_LOG
        for cid, replayer in ((self.zap_candidate(oracle="zap-40018"), "zap"), (self.nuclei_candidate(), "nuclei")):
            result = self.result(cid)
            self.assertEqual(result["replayer"], replayer)                              # the scanner that found it, on the same URL and rule
        text = json.dumps(self.seen)
        self.assertNotIn("sqlmap", text)
        self.assertNotIn("dalfox", " ".join(" ".join(a) for a in self.seen if "qa_guard.py" in " ".join(a[:3])))

    def test_reflected_xss_candidates_are_confirmed_by_dalfox(self):
        url = BASE + "/search?q=zapprobe&page=2"
        for cid in (self.zap_candidate(oracle="zap-40012", uri=url), self.nuclei_candidate(oracle="nuclei-reflected-xss", template="reflected-xss", uri=url),
                    self.nuclei_candidate(oracle="nuclei-xss-in-search", template="xss-in-search", uri=url), self.dalfox_candidate(uri=url)):
            shown = self.dry(cid)
            self.assertEqual((shown["replayer"], shown["fallback"]), ("dalfox", None), cid)
            args = self.inside(shown["argv"], DALFOX_REF)
            self.assertEqual(args[:3], [dast_cmd.DALFOX_BIN, "scan", url])
            self.assertEqual(args[args.index("-p") + 1], "q:query")
            guard = shown["argv"]
            self.assertEqual(guard[guard.index("--class") + 1], "exploit")
            self.assertEqual(guard[guard.index("--target") + 1], BASE + "/search")
            self.assertEqual((tools.tool_of(self.tail(guard)), tools.required_class(self.tail(guard))), ("dalfox", "exploit"))

    def test_a_persistent_or_dom_xss_is_replayed_by_the_scanner_that_found_it_and_never_by_a_reflection_check(self):
        # dalfox looks for its payload in the reply to the request that carried it: that shows a reflection, not a stored or a DOM flow
        self.log = NUCLEI_LOG
        url = BASE + "/search?q=zapprobe"
        for oracle in ("zap-40014", "zap-40026"):
            shown = self.dry(self.zap_candidate(oracle=oracle, uri=url))
            self.assertEqual((shown["replayer"], shown["scanner"], shown["fallback"]), ("zap", "zap", None), oracle)       # no excuse needed: it is the rule
        for oracle, template in (("nuclei-stored-xss", "stored-xss"), ("nuclei-dom-xss-sink-8a1b2c", "dom.xss.sink"),
                                 ("nuclei-persistent-xss", "persistent-xss"), ("nuclei-blind-xss", "blind_xss")):
            shown = self.dry(self.nuclei_candidate(oracle=oracle, template=template, uri=url))
            self.assertEqual((shown["replayer"], shown["scanner"]), ("nuclei", "nuclei"), oracle)
        # an id that merely contains the letters is not the word: `domain-xss` is not DOM-based
        self.assertEqual(self.dry(self.nuclei_candidate(oracle="nuclei-domain-xss", template="domain-xss", uri=url))["replayer"], "dalfox")
        cid = self.zap_candidate(oracle="zap-40014", uri=url)
        self.result(cid)
        self.assertFalse([a for a in self.seen if dast_cmd.DALFOX_BIN in a])
        plan = scope_plan(self.files["plan.yaml"])
        self.assertEqual([r["id"] for r in plan["jobs"][2]["policyDefinition"]["rules"]], [40014])

    def test_an_xss_candidate_dalfox_cannot_aim_at_falls_back_to_the_scanner_that_found_it(self):
        self.log = NUCLEI_LOG
        # the parameter is not in the query string, or there is none, or the rule is not an XSS one
        cid = self.zap_candidate(oracle="zap-40012", uri=BASE + "/search?other=1", param="q")
        shown = self.dry(cid)
        self.assertEqual((shown["replayer"], shown["scanner"]), ("zap", "zap"))
        self.assertIn("query string", shown["fallback"])
        self.assertEqual(self.dry(self.nuclei_candidate(oracle="nuclei-reflected-xss", template="reflected-xss", uri=BASE + "/search?q=1",
                                                        param=None))["replayer"], "nuclei")
        self.assertEqual(self.dry(self.zap_candidate(oracle="zap-10038", uri=BASE + "/search?q=1", param="q"))["replayer"], "zap")
        # a parameter name that could be read as something else is never given to dalfox
        self.assertEqual(self.dry(self.zap_candidate(oracle="zap-40012", uri=BASE + "/s?a=1", param="a:body"))["replayer"], "zap")
        # a dalfox candidate has no other scanner to fall back to
        rc, _ = self.replay(self.dalfox_candidate(uri=BASE + "/search?x=1", param="q"), dry=True)
        self.assertEqual(rc, 4)

    def test_a_dalfox_replay_is_exploit_class_which_the_guard_allows_only_at_level_l2(self):
        cid = self.zap_candidate(oracle="zap-40012", uri=BASE + "/search?q=1")
        self.assertEqual(self.dry(cid)["replayer"], "dalfox")
        guard = self.dry(cid)["argv"]
        self.assertEqual(guard[guard.index("--class") + 1], "exploit")
        confirm_scope(self.root, RUN)
        judge = scanrun.judge_for(self.root, RUN)
        self.assertEqual(judge.decide(BASE + "/search", "exploit").verdict, "allow")             # the scope of these tests is level L2
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("capability_level: L2", "capability_level: L0"))
        confirm_scope(self.root, RUN)
        judge = scanrun.judge_for(self.root, RUN)
        decision = judge.decide(BASE + "/search", "exploit")
        self.assertEqual((decision.verdict, decision.reason), ("deny", "capability-level"))

    def test_a_request_that_is_not_a_get_is_blocked_not_replayed_without_its_body(self):
        cid = self.zap_candidate(oracle="zap-40018", uri=BASE + "/api/login", param="email", method="POST")
        rc, _ = self.replay(cid)
        self.assertEqual(rc, 4)
        self.assertFalse([a for a in self.seen if any(w.endswith("qa_guard.py") for w in a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual(self.notes, [])

    def test_a_nuclei_candidate_whose_evidence_names_no_template_is_blocked(self):       # no exploit, no report: nothing to replay from
        candidate, _evidence = make_candidate("nuclei", "nuclei-error-based-sqli", BASE + "/x?q=1", "q", template="error-based-sqli")
        self.store(candidate, None)                                                        # no evidence file at all
        self.assertEqual(self.replay(candidate["id"])[0], 4)
        candidate2, evidence2 = make_candidate("nuclei", "nuclei-other", BASE + "/y?q=1", "q", template="a,b")
        self.store(candidate2, evidence2)                                                  # a template id that is a list
        self.assertEqual(self.replay(candidate2["id"])[0], 4)
        for number, bad in enumerate(("../x", "a b", "")):
            candidate3, evidence3 = make_candidate("nuclei", "nuclei-more", BASE + "/z%d?q=1" % number, "q", template=bad or None)
            self.store(candidate3, evidence3)
            self.assertEqual(self.replay(candidate3["id"])[0], 4, bad)
        self.assertFalse([a for a in self.seen if any(w.endswith("qa_guard.py") for w in a[:3])])

    def test_a_candidate_whose_evidence_file_is_missing_or_unreadable_is_refused_before_anything_runs(self):
        # the finding could never be stored (no exploit, no report): the attempts would be spent for nothing
        self.log = NUCLEI_LOG
        cases = []
        for maker in (lambda: make_candidate("zap", "zap-40018", BASE + "/a?q=1", "q"), lambda: make_candidate("dalfox", "dalfox-xss", BASE + "/b?q=1", "q"),
                      lambda: make_candidate("nuclei", "nuclei-error-based-sqli", BASE + "/c?q=1", "q", template="error-based-sqli")):
            candidate, _evidence = maker()
            cases.append(self.store(candidate, None))                                    # the candidate, no evidence file
        broken, evidence = make_candidate("zap", "zap-40018", BASE + "/d?q=1", "q")
        self.store(broken, evidence)
        path = self.run_dir / broken["evidence"][0]
        path.write_text("not json")                                                      # unreadable
        cases.append(broken["id"])
        listed, evidence = make_candidate("zap", "zap-40018", BASE + "/e?q=1", "q")
        self.store(listed, evidence)
        listed["evidence"] = []                                                          # it names none
        cases.append(self.store(listed))
        err = io.StringIO()
        for cid in cases:
            with mock.patch("sys.stderr", err):
                self.assertEqual(self.replay(cid)[0], 4, cid)
                self.assertEqual(self.replay(cid, dry=True)[0], 4, cid)
        self.assertIn("evidence file is missing or unreadable", err.getvalue())
        self.assertFalse([a for a in self.seen if any(w.endswith("qa_guard.py") for w in a[:3])])
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual(self.notes, [])

    def test_the_attempt_folder_is_reserved_once_after_the_checks_and_the_job_is_built_for_it(self):
        # another replay already took dast/zap/1: this one is /2 in its mounts, its plan, its invocation and its result
        (self.run_dir / "dast/zap/1").mkdir(parents=True)
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        calls = []
        real = dast_cmd.cmdkit.out_dir
        with mock.patch.object(dast_cmd.cmdkit, "out_dir", lambda base, create: calls.append(create) or real(base, create)):
            result = self.result(cid)
        self.assertEqual(calls, [True])                                                  # one reservation, not a look and a second one
        expected = self.run_dir / "dast/zap/2"
        self.assertEqual((self.folder, Path(result["attempt_dir"])), (expected, expected))
        self.assertIn(str(expected) + ":/zap/work:rw", self.guard_argv)
        self.assertEqual({"plan.yaml", "invocation.json", "report.json", "run.log"} - set(p.name for p in expected.iterdir()), set())
        self.assertEqual(list((self.run_dir / "dast/zap/1").iterdir()), [])              # the other replay's folder is left alone
        self.assertEqual((result["completed"], result["reproduced"]), (True, True))
        # a replay that fails a check after the others passed leaves no folder behind
        with mock.patch.object(dast_cmd.nuclei_cmd, "templates_folder", side_effect=dast_cmd.Stop(4, "the templates are not installed")):
            rc, _ = self.replay(self.nuclei_candidate())
        self.assertEqual(rc, 4)
        self.assertFalse((self.run_dir / "dast/nuclei").exists() and list((self.run_dir / "dast/nuclei").iterdir()))
        self.image = False
        self.replay(self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/2", param=None))
        self.assertFalse((self.run_dir / "dast/zap/3").exists())                         # a missing image is found before the folder is made

    def test_the_oracle_that_reproduced_it_is_named_in_the_result(self):
        finding = {"type": "V", "method": "GET", "param": "q", "data": BASE + "/search?q=x", "payload": "p", "severity": "High", "cwe": "CWE-79",
                   "location": "Query", "inject_type": "inHTML", "evidence": "verified"}
        self.output["dalfox"] = json.dumps({"findings": [finding], "meta": {"incomplete": False}})
        zap = self.zap_candidate(oracle="zap-40012", uri=BASE + "/search?q=zapprobe", param="q")
        result = self.result(zap)
        self.assertEqual((result["scanner"], result["replayer"], result["reproduced_by"]), ("zap", "dalfox", "dalfox-xss"))
        self.output["dalfox"] = json.dumps({"findings": [], "meta": {"incomplete": False}})
        self.assertNotIn("reproduced_by", self.result(zap))

    def test_only_a_dast_candidate_of_a_known_tool_is_replayed(self):
        for cid in ("SEC-0123abcd", "API-0123abcd", "WEB-0123abcd", "not-an-id", "DAST-xyz"):
            self.assertEqual(self.replay(cid)[0], 2, cid)
        candidate, evidence = make_candidate("zap", "zap-40018", BASE + "/a?q=1", "q")
        candidate["tool"] = "sqlmap"
        self.store(candidate, evidence)
        self.assertEqual(self.replay(candidate["id"])[0], 2)
        candidate, evidence = make_candidate("zap", "weird-oracle", BASE + "/b?q=1", "q")
        self.store(candidate, evidence)
        self.assertEqual(self.replay(candidate["id"])[0], 2)
        candidate, evidence = make_candidate("zap", "zap-40018", BASE + "/c?q=1", "q")
        candidate["location"]["uri"] = "javascript:alert"
        self.store(candidate, evidence)
        self.assertEqual(self.replay(candidate["id"])[0], 2)
        self.assertEqual(self.replay("DAST-00000000")[0], 2)                               # no such candidate

    def test_a_replay_function_returns_the_argv_without_running_anything(self):
        cid = self.zap_candidate()
        candidate = findings.find_candidate(self.run_dir, cid)
        with mock.patch.object(dast_cmd, "RUNNER", self.runner):
            shown = dast_cmd.replay(candidate, run_dir=self.run_dir, environ=dict(TOKENS))
        self.assertEqual(shown["replayer"], "zap")
        self.assertTrue(shown["argv"][2].endswith("qa_guard.py"))
        self.assertEqual(shown["target"], BASE + "/rest/products/search")
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual(self.seen, [])


def scope_plan(text):
    import scope_yaml
    return scope_yaml.loads(text)


class Dalfox(Replay):
    URL = BASE + "/search?q=probe"

    def candidate(self, **kw):
        return self.dalfox_candidate(uri=self.URL, **kw)

    def args(self):
        return self.inside(self.guard_argv, DALFOX_REF)

    def test_the_command_has_the_mandatory_flags_and_none_that_reach_third_parties(self):
        self.result(self.candidate())
        args = self.args()
        for flag in ("--no-color", "--skip-mining", "--skip-reflection-header", "--skip-reflection-cookie", "--skip-reflection-path",
                     "--include-request", "--include-response"):
            self.assertIn(flag, args)
        self.assertEqual((args[args.index("-f") + 1], args[args.index("-o") + 1]), ("json", "/out/dalfox.json"))
        self.assertEqual((args[args.index("--timeout") + 1], args[args.index("--workers") + 1], args[args.index("-r") + 1]), ("10", "2", "5"))
        self.assertGreaterEqual(int(args[args.index("--scan-timeout") + 1]), 10)
        self.assertNotIn("--proxy", args)                                              # a sandbox target: the forwarder's namespace, no proxy
        tail = " ".join(self.tail(self.guard_argv))
        for part in ("--network container:qa-%s-fwd" % RUN, "--read-only", "--cap-drop ALL", "--label deep-qa.run=" + RUN,
                     "--label deep-qa.tool=dalfox", "--cpus 2", "--memory 2g", "-e HOME=/dalfox-home", ":/out:rw"):
            self.assertIn(part, tail)
        for never in ("--network bridge", "--privileged", "docker.sock"):
            self.assertNotIn(never, tail)

    def test_dalfox_never_gets_remote_payloads_or_blind_oob(self):               # Task 8 stub
        judge = allow_all()
        for target_uri, role in ((self.URL, None), (STAGING + "/search?q=probe", None), (self.URL, "alice"), (STAGING + "/search?q=probe", "bob")):
            cid = self.dalfox_candidate(uri=target_uri, role=role)
            self.result(cid, judge=judge)
            args = self.args()
            for flag in THIRD_PARTY:
                self.assertNotIn("--" + flag, args)
                self.assertFalse([a for a in args if a.startswith("--%s=" % flag)], flag)
            for short in ("-b", "-F", "-W"):
                self.assertNotIn(short, args)
            for value in args:
                self.assertNotRegex(value, r"^--(remote|blind|oob)", value)
        dry = self.dry(self.dalfox_candidate(uri=self.URL))["argv"]
        self.assertNotIn("--remote-payloads", dry)

    def test_the_staging_route_has_the_mandatory_proxy_flag_and_the_internal_network(self):
        judge = allow_all()
        cid = self.dalfox_candidate(uri=STAGING + "/search?q=probe")
        shown = self.dry(cid, judge=judge)
        self.assertEqual(self.egress_calls, [])                                         # a dry run starts nothing
        tail = self.tail(shown["argv"])
        self.assertEqual(tail[tail.index("--network") + 1], "qa-%s_egress_in" % RUN)
        args = self.inside(shown["argv"], DALFOX_REF)
        self.assertEqual(args[args.index("--proxy") + 1], "http://qa-%s-egress:3128" % RUN)    # dalfox ignores HTTP_PROXY: the flag is not optional
        self.result(cid, judge=judge)
        self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])
        self.assertEqual(self.egress_calls[0][2], [egress.Allowed("shop.example.test", 80)])
        guard = self.guard_argv
        self.assertEqual(guard[guard.index("--class") + 1], "exploit")
        self.assertEqual(guard[guard.index("--target") + 1], STAGING + "/search")
        self.assertNotIn("container:", " ".join(guard))

    def test_a_staging_target_the_guard_does_not_allow_is_refused_before_anything_starts(self):
        judge = mock.Mock()
        judge.decide.return_value = mock.Mock(verdict="deny", target_id=None)
        rc, _ = self.replay(self.dalfox_candidate(uri=STAGING + "/search?q=probe"), judge=judge)
        self.assertEqual(rc, 4)
        self.assertEqual(self.egress_calls, [])
        self.assertFalse((self.run_dir / "dast").exists())
        self.assertEqual(self.notes, [])

    def test_a_loopback_url_that_is_not_the_sandbox_is_never_replayed(self):
        cid = self.dalfox_candidate(uri="http://127.0.0.1:1/search?q=probe")
        self.assertEqual(self.replay(cid, dry=True)[0], 4)
        self.assertEqual([a for a in self.seen if a[:2] == ["docker", "run"]], [])

    def test_the_pace_is_the_scopes_rounded_down_to_whole_requests_a_second(self):
        self.result(self.candidate())
        args = self.args()
        self.assertEqual((args[args.index("-r") + 1], args[args.index("--workers") + 1]), ("5", "2"))
        self.assertNotIn("--delay", args)
        judge = allow_all()
        self.result(self.dalfox_candidate(uri="http://medium.example.test/search?q=probe"), judge=judge)        # 1.5 a second: never above it
        self.assertEqual(self.args()[self.args().index("-r") + 1], "1")

    def test_dalfox_cannot_keep_to_less_than_one_request_a_second_so_the_scanner_that_found_it_replays(self):
        judge = allow_all()
        self.log = NUCLEI_LOG
        url = "http://slow.example.test/search?q=probe"
        zap = self.zap_candidate(oracle="zap-40012", uri=url)
        shown = self.dry(zap, judge=judge)
        self.assertEqual((shown["replayer"], shown["scanner"]), ("zap", "zap"))
        self.assertIn("less than 1 request a second", shown["fallback"])
        nuclei = self.nuclei_candidate(oracle="nuclei-reflected-xss", template="reflected-xss", uri=url)
        self.assertEqual(self.dry(nuclei, judge=judge)["replayer"], "nuclei")
        self.result(zap, judge=judge)
        self.assertFalse([a for a in self.seen if dast_cmd.DALFOX_BIN in a])
        # a dalfox candidate has no other scanner: blocked, with what to change
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.replay(self.dalfox_candidate(uri=url), judge=judge, dry=True)
        self.assertEqual(rc, 4)
        self.assertIn("scope.yml", err.getvalue())
        with self.assertRaises(ValueError):
            dast_cmd.dalfox_rate_flags(common.Pace(1, 30))
        self.assertEqual(dast_cmd.dalfox_rate_flags(common.Pace(1, 90)), ["-r", "1", "--workers", "2"])

    def test_a_role_reaches_dalfox_in_a_private_config_file_and_nowhere_else(self):
        cid = self.dalfox_candidate(uri=self.URL, role="alice")
        self.result(cid)
        mode, text, path, folder_mode = self.private["file"]
        self.assertEqual((mode, folder_mode), (0o600, 0o700))
        self.assertTrue(path.name.endswith(".json"))
        self.assertEqual(json.loads(text), {"scan": {"headers": ["Authorization: Bearer tok-alice-example"]}})
        self.assertFalse(path.exists())                                                  # removed when the run ends
        self.assertEqual(self.args()[self.args().index("--config") + 1], "/cfg/dalfox.json")
        self.assertIn(str(path) + ":/cfg/dalfox.json:ro", self.guard_argv)
        self.assertNotIn("tok-alice-example", json.dumps(self.seen))                     # on no command line
        self.assertNotIn("--env-file", self.guard_argv)
        for found in self.folder.rglob("*"):
            if found.is_file():
                self.assertNotIn("tok-alice-example", found.read_text(errors="replace"), found.name)
        self.assertEqual(json.loads((self.folder / "invocation.json").read_text())["role"], "alice")

    def test_nothing_makes_dalfox_call_anyone_but_the_target(self):
        # dalfox 3.3.0 has no update check, version ping or analytics (src/main.rs, startup.rs read at the tag); its only other outbound calls
        # are the remote payload and wordlist fetches (src/payload/remote.rs) and the interactsh server (src/oob), all behind flags the wrapper
        # never passes, and a config file could switch them on, so the one the wrapper writes holds a header list and nothing else
        self.assertEqual(json.loads(dast_cmd.dalfox_config("tok")), {"scan": {"headers": ["Authorization: Bearer tok"]}})
        for key in ("remote_payloads", "remote_wordlists", "blind_callback_url", "blind_oob", "analyze_external_js", "follow_redirects",
                    "custom_blind_xss_payload", "proxy", "sxss_url"):
            self.assertNotIn(key, dast_cmd.dalfox_config("tok").decode())
        self.result(self.candidate())
        self.assertNotIn("--config", self.args())                                       # without a role there is no config file at all: dalfox writes its own, inside its memory folder
        self.assertEqual(self.guard_argv[self.guard_argv.index("--network") + 1], "container:qa-%s-fwd" % RUN)    # and no other network is there to call out on

    def test_the_scheme_word_of_the_login_recipe_is_the_header_dalfox_sends_and_without_one_it_is_bearer(self):           # plan 6, B5
        self.assertEqual(json.loads(dast_cmd.dalfox_config("tok", "JWT")), {"scan": {"headers": ["Authorization: JWT tok"]}})
        self.assertEqual(json.loads(dast_cmd.dalfox_config("tok")), {"scan": {"headers": ["Authorization: Bearer tok"]}})
        cid = self.dalfox_candidate(uri=self.URL, role="alice")
        common.write_login(self.run_dir, "alice", {"path": "/api/login", "fields": ["email"], "token_field": "token", "scheme": "JWT"})
        self.result(cid)
        self.assertEqual(json.loads(self.private["file"][1])["scan"]["headers"], ["Authorization: JWT tok-alice-example"])
        self.private.clear()
        self.result(cid, "--role", "bob")                                                                       # bob has no recipe
        self.assertEqual(json.loads(self.private["file"][1])["scan"]["headers"], ["Authorization: Bearer tok-bob-example"])

    def test_the_scheme_word_of_the_login_recipe_is_the_word_zap_sends_in_a_replay(self):
        cid = self.zap_candidate(role="alice")
        common.write_login(self.run_dir, "alice", {"path": "/api/login", "fields": ["email"], "token_field": "token", "scheme": "JWT"})
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        self.result(cid)
        self.assertIn("ZAP_AUTH_HEADER_VALUE=JWT tok-alice-example", self.private["env"][1])

    def test_a_token_that_needs_quoting_stays_one_header(self):
        cid = self.dalfox_candidate(uri=self.URL, role="alice")
        for token in ('a"b', "a\\b", "x: y # z", "a'bé"):
            self.private.clear()
            self.result(cid, env={"DEEP_QA_ALICE_TOKEN": token})
            self.assertEqual(json.loads(self.private["file"][1])["scan"]["headers"], ["Authorization: Bearer " + token])

    def test_no_role_means_no_config_and_the_role_option_replaces_the_candidates_own(self):
        self.result(self.candidate())
        self.assertNotIn("file", self.private)
        self.assertNotIn("--config", self.args())
        self.result(self.candidate(), "--role", "bob")
        self.assertIn("tok-bob-example", self.private["file"][1])
        self.private.clear()
        cid = self.dalfox_candidate(uri=BASE + "/search?q=other", role="alice")
        self.result(cid, "--role", "bob")
        self.assertIn("tok-bob-example", self.private["file"][1])
        self.assertEqual(self.replay(cid, "--role", "nobody")[0], 2)
        self.assertEqual(self.replay(cid, env={"DEEP_QA_ALICE_TOKEN": ""})[0], 2)             # the candidate's own role has no token set

    def test_replay_dry_run_names_with_secrets(self):                                          # gap 66: a role variable that is not set says how a lease supplies it
        cid = self.dalfox_candidate(uri=self.URL, role="alice")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.replay(cid, env={"DEEP_QA_ALICE_TOKEN": ""}, dry=True)
        self.assertEqual(rc, 2)
        self.assertIn("DEEP_QA_ALICE_TOKEN", err.getvalue())
        self.assertIn("remote.py exec --with-secrets", err.getvalue())
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.replay(cid, "--role", "nobody", dry=True)                          # another refusal does not borrow the hint
        self.assertEqual(rc, 2)
        self.assertNotIn("--with-secrets", err.getvalue())

    def test_a_dry_run_shows_the_private_file_as_a_stand_in(self):
        shown = json.dumps(self.dry(self.dalfox_candidate(uri=self.URL, role="alice")))
        self.assertIn("<private>", shown)
        self.assertNotIn("tok-alice-example", shown)
        self.assertEqual(self.private, {})

    def test_dalfox_exit_two_is_not_clean(self):                                          # Task 8 stub
        for status in (2,):
            self.guard_status = status
            self.output["dalfox"] = json.dumps({"findings": [], "meta": {"incomplete": True, "failed_requests": 9}})
            rc, out = self.replay(self.candidate())
            self.assertEqual(rc, 0)
            result = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((result["status"], result["exit"]), ("failed", 2))
            self.assertEqual((result["completed"], result["reproduced"]), (False, False))
            note = self.notes[-1]
            self.assertEqual((note["scanner"], note["status"], note["exit"], note["results"]), ("dalfox", "failed", 2, 0))
            self.assertIn("dalfox exited with 2", note["error"])
            self.assertTrue(note["replay"])
        self.assertFalse((self.run_dir / "verify").exists())                               # nothing is imported from a run that did not finish

    def test_an_exit_zero_that_found_nothing_is_a_completed_attempt_that_did_not_reproduce(self):
        self.output["dalfox"] = json.dumps({"findings": [], "meta": {"incomplete": False, "failed_requests": 0}})
        result = self.result(self.candidate())
        self.assertEqual((result["status"], result["completed"], result["reproduced"]), ("ran", True, False))

    def test_a_report_that_says_incomplete_with_no_finding_is_not_a_completed_attempt(self):
        self.output["dalfox"] = json.dumps({"findings": [], "meta": {"incomplete": True, "failed_requests": 31}})
        result = self.result(self.candidate())
        self.assertEqual((result["status"], result["completed"], result["reproduced"]), ("ran", False, False))
        self.assertIn("incomplete", result["why"])

    def test_a_verified_finding_on_the_same_parameter_reproduces_the_candidate_of_another_scanner(self):
        finding = {"type": "V", "method": "GET", "param": "q", "data": BASE + "/search?q=%22%3E%3Cb%3Eprobe", "payload": "\"><b>probe",
                   "severity": "High", "cwe": "CWE-79", "location": "Query", "inject_type": "inHTML", "evidence": "DOM verification"}
        self.output["dalfox"] = json.dumps({"findings": [finding], "meta": {"incomplete": False}})
        zap = self.zap_candidate(oracle="zap-40012", uri=BASE + "/search?q=zapprobe", param="q")
        result = self.result(zap)
        self.assertEqual((result["replayer"], result["scanner"], result["completed"], result["reproduced"]), ("dalfox", "zap", True, True))
        written = json.loads(Path(result["candidates_file"]).read_text())
        self.assertEqual([c["oracle"] for c in written["candidates"]], ["dalfox-xss"])
        for other in ({**finding, "param": "other"}, {**finding, "data": BASE + "/elsewhere?q=1"}, {**finding, "type": "R"}):
            self.output["dalfox"] = json.dumps({"findings": [other], "meta": {"incomplete": False}})
            result = self.result(zap)
            self.assertEqual((result["completed"], result["reproduced"]), (True, False), other)


class Outcome(Replay):
    """What a finished attempt reports, writes and leaves."""

    def test_a_zap_replay_reproduces_when_the_same_rule_fires_on_the_same_route_and_parameter(self):
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        sqli = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        result = self.result(sqli)
        self.assertEqual((result["status"], result["completed"], result["reproduced"], result["replayer"]), ("ran", True, True, "zap"))
        written = json.loads(Path(result["candidates_file"]).read_text())
        self.assertIn(sqli, [c["id"] for c in written["candidates"]])
        self.assertEqual(Path(result["candidates_file"]).parent, self.run_dir / "verify")
        self.assertTrue(Path(result["candidates_file"]).name.startswith(sqli + "-"))
        # the same fixture does not reproduce a rule or a parameter it does not hold
        for oracle, uri, param in (("zap-10096", BASE + "/rest/products/1?id=2", "id"), ("zap-99999", BASE + "/rest/products/1", None),
                                   ("zap-10096", BASE + "/rest/orders/1", None)):
            other = self.zap_candidate(oracle=oracle, uri=uri, param=param)
            result = self.result(other)
            self.assertEqual((result["completed"], result["reproduced"]), (True, False), (oracle, uri))

    def test_a_nuclei_replay_reproduces_on_the_same_template_route_and_parameter(self):
        line = {"template-id": "error-based-sqli", "info": {"name": "SQLi", "severity": "high", "classification": {"cwe-id": ["cwe-89"]}},
                "type": "http", "matched-at": BASE + "/rest/products/search?q=%27", "request": "GET /rest/products/search?q=%27 HTTP/1.1\r\nHost: x\r\n\r\n",
                "response": "HTTP/1.1 500 Error\r\n\r\nSQLITE_ERROR", "fuzzing_method": "GET", "fuzzing_parameter": "q"}
        self.output["nuclei"] = json.dumps(line) + "\n"
        self.log = NUCLEI_LOG
        cid = self.nuclei_candidate()
        result = self.result(cid)
        self.assertEqual((result["completed"], result["reproduced"], result["results"]), (True, True, 1))
        self.output["nuclei"] = json.dumps({**line, "template-id": "other-template"}) + "\n"
        self.assertEqual(self.result(cid)["reproduced"], False)                           # another template fired: not this issue
        self.output["nuclei"] = ""                                                         # Nuclei writes an empty file when nothing matched
        result = self.result(cid)
        self.assertEqual((result["status"], result["completed"], result["reproduced"]), ("ran", True, False))

    def zap_report(self, warns=(), errors=()):
        document = json.loads((FIXTURES / "zap" / "report.json").read_text())
        document["afPlanWarns"], document["afPlanErrors"] = list(warns), list(errors)
        return json.dumps(document)

    def test_a_zap_plan_error_is_not_a_completed_attempt(self):
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        self.output["zap"] = self.zap_report()
        self.guard_status = 1                                     # ZAP: an error in the plan (the target was down, a job failed)
        result = self.result(cid)
        self.assertEqual((result["status"], result["completed"], result["reproduced"]), ("failed", False, False))
        self.assertIn("ZAP exited with 1", self.notes[-1]["error"])

    # ---- a passive rule is replayed passively, and an attempt counts only when ZAP ended normally (plan 6, T4: gap 83)

    def attempt_file(self, result):
        return json.loads(Path(result["candidates_file"]).read_text())["attempt"]

    def test_a_passive_rule_is_replayed_with_a_passive_only_plan_and_counts_when_the_rule_fires_again(self):
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)           # Timestamp Disclosure: a passive rule
        self.output["zap"] = self.zap_report()
        result = self.result(cid)
        kinds = [j["type"] for j in scope_plan(self.files["plan.yaml"])["jobs"]]
        self.assertEqual(kinds, ["requestor", "passiveScan-wait", "report", "report"])                    # no active-scan job to ask for an unknown rule id
        self.assertNotIn("policyDefinition", self.files["plan.yaml"])
        self.assertEqual((result["status"], result["exit"], result["completed"], result["reproduced"], result["plan"]),
                         ("ran", 0, True, True, "passive"))
        self.assertNotIn("plan_notes", result)
        self.assertEqual(self.attempt_file(result), {"plan": "passive", "zap_exit": 0, "plan_notes": []})
        # the passive scan of the replayed request did not flag it: a real non-reproduction (the rule was run)
        self.output["zap"] = self.zap_report().replace('"10096"', '"10097"')
        result = self.result(cid)
        self.assertEqual((result["status"], result["completed"], result["reproduced"], result["plan"]), ("ran", True, False, "passive"))

    def test_a_passive_replay_is_marked_weak(self):                                          # plan 6, lane security-dast, F13
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)           # a passive rule
        self.assertIn(10096, dast_cmd.zap_cmd.PASSIVE_RULES)
        self.output["zap"] = self.zap_report()
        result = self.result(cid)
        self.assertEqual((result["reproduced"], result["plan"], result["evidence_strength"]), (True, "passive", "weak"))
        self.assertIn("a passive rule reads one response", result["note"])
        self.assertIn("rate it down if it is only a header", result["note"])
        # a passive replay that did not reproduce says nothing of strength
        self.output["zap"] = self.zap_report().replace('"10096"', '"10097"')
        result = self.result(cid)
        self.assertEqual(result["reproduced"], False)
        self.assertNotIn("evidence_strength", result)
        self.assertNotIn("note", result)
        # an active candidate's answer has no such key, reproduced or not
        active = self.zap_candidate(oracle="zap-40014", uri=BASE + "/search?q=zapprobe", param="q")
        self.output["zap"] = self.zap_report().replace('"40012"', '"40014"')
        result = self.result(active)
        self.assertEqual((result["plan"], result["completed"]), ("active", True))
        self.assertNotIn("evidence_strength", result)
        self.assertNotIn("note", result)

    def test_an_active_rule_keeps_its_active_plan_and_records_its_exit(self):
        cid = self.zap_candidate(oracle="zap-40012", uri=BASE + "/search?q=zapprobe", param="q")           # reflected XSS goes to dalfox: use the persistent one
        cid = self.zap_candidate(oracle="zap-40014", uri=BASE + "/search?q=zapprobe", param="q")
        self.output["zap"] = self.zap_report().replace('"40012"', '"40014"')
        result = self.result(cid)
        kinds = [j["type"] for j in scope_plan(self.files["plan.yaml"])["jobs"]]
        self.assertEqual(kinds, ["requestor", "passiveScan-wait", "activeScan", "report", "report"])
        self.assertEqual((result["plan"], result["completed"]), ("active", True))
        self.assertEqual(self.attempt_file(result)["plan"], "active")

    def test_an_active_replay_whose_scan_hit_its_time_cap_is_not_a_completed_attempt(self):                  # minors M6, L567
        cid = self.zap_candidate(oracle="zap-40014", uri=BASE + "/search?q=zapprobe", param="q")
        self.output["zap"] = self.zap_report().replace('"40012"', '"40099"')                                # no matching alert
        self.log = "Job activeScan finished, time taken: 0:00:59\n"
        result = self.result(cid, "--max-minutes", "1")
        self.assertEqual((result["status"], result["exit"], result["completed"], result["reproduced"], result["plan"]), ("ran", 0, False, False, "active"))
        self.assertEqual(result["why"], "ZAP's active scan was cut by its time cap; the replay does not count")
        self.assertNotIn("candidates_file", result)
        self.assertFalse((self.run_dir / "verify").exists())                                                 # no attempt file, no attempt number taken
        self.log = "Job activeScan finished, time taken: 0:00:20\n"                                         # the same replay that ended on its own counts
        result = self.result(cid, "--max-minutes", "1")
        self.assertEqual((result["completed"], result["reproduced"]), (True, False))
        self.assertTrue(Path(result["candidates_file"]).is_file())
        self.log = "Job activeScan stopped: the maximum scan duration was reached\n"                        # a stop the log names is a cut whatever time it printed
        self.assertEqual(self.result(cid, "--max-minutes", "5")["completed"], False)

    def test_the_outcome_helper_has_no_defaults_that_fail_open(self):                                         # minors M7, X19: a caller that leaves out the log must not read "not cut"
        import inspect
        parameters = inspect.signature(dast_cmd._outcome).parameters
        for name in ("log", "minutes"):
            self.assertIs(parameters[name].kind, inspect.Parameter.KEYWORD_ONLY, name)
            self.assertIs(parameters[name].default, inspect.Parameter.empty, name)
        plan = None                                                                                         # the calls below fail on the signature before they read any argument
        with self.assertRaises(TypeError):
            dast_cmd._outcome(Path("."), {}, plan, Path("."), True, 0, minutes=1)
        with self.assertRaises(TypeError):
            dast_cmd._outcome(Path("."), {}, plan, Path("."), True, 0, log="")

    def test_a_passive_replay_is_not_judged_by_an_active_scan_time(self):                                    # minors M6, L567: no active scan job in the plan
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        self.output["zap"] = self.zap_report()
        self.log = "Job activeScan finished, time taken: 0:00:59\n"
        result = self.result(cid, "--max-minutes", "1")
        self.assertEqual((result["plan"], result["completed"], result["reproduced"]), ("passive", True, True))

    def test_exit_two_with_the_unknown_rule_warning_is_a_failed_attempt_even_when_an_alert_fired(self):
        with mock.patch.object(dast_cmd.zap_cmd, "PASSIVE_RULES", ()):                                      # a passive rule this list does not know
            cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
            warning = "Unrecognised active scan rule ID for job activeScan : 10096"
            self.guard_status, self.writes = 2, (0, 1, 2)
            self.output["zap"] = self.zap_report(warns=[warning])
            result = self.result(cid)
        self.assertEqual((result["status"], result["exit"], result["completed"], result["reproduced"]), ("failed", 2, False, False))
        self.assertEqual(result["plan_notes"], ["warning: " + warning])                                     # the warning is still shown
        self.assertIn("does not know rule 10096 as an active scan rule", self.notes[-1]["error"])
        self.assertEqual((self.notes[-1]["status"], self.notes[-1]["exit"]), ("failed", 2))
        self.assertFalse((self.run_dir / "verify").exists())                                                 # nothing is imported from it

    def test_a_passive_replay_that_exited_two_is_not_a_completed_attempt_either(self):
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        self.guard_status, self.writes = 2, (0, 1, 2)
        for warns, errors in (([], []), (["Something else was not set"], []), ([], ["A job failed"])):
            self.output["zap"] = self.zap_report(warns=warns, errors=errors)
            result = self.result(cid)
            self.assertEqual((result["completed"], result["reproduced"]), (False, False), (warns, errors))
            self.assertEqual(result["exit"], 2)
        self.assertFalse((self.run_dir / "verify").exists())
        self.guard_status = 0
        self.output["zap"] = self.zap_report(warns=["Something else was not set"])                           # exit 0 with a warning in the report is no different
        self.assertEqual(self.result(cid)["completed"], False)
        self.output["zap"] = self.zap_report()
        self.assertEqual((self.result(cid)["completed"], self.result(cid)["reproduced"]), (True, True))

    def test_every_attempt_is_a_ledger_note_with_the_scanner_and_a_replay_marker(self):
        cid = self.zap_candidate()
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        self.result(cid)
        note = self.notes[-1]
        self.assertEqual((note["scanner"], note["status"], note["exit"], note["replay"], note["candidate"]), ("zap", "ran", 0, True, cid))
        self.assertEqual(set(note) - {"replay", "candidate"}, {"scanner", "status", "exit", "results", "seconds"})
        want = {124: ("failed", "timeout", "timed out"), 125: ("refused", "refused", "refused"),
                126: ("failed", "failed", "could not be executed"), 127: ("failed", "failed", "not found")}
        for code, (note_status, shown_status, words) in want.items():
            self.notes.clear()
            self.guard_status = code
            rc, out = self.replay(cid)
            self.assertEqual(rc, code)
            self.assertEqual((self.notes[-1]["status"], self.notes[-1]["replay"], self.notes[-1]["candidate"]), (note_status, True, cid))
            self.assertIn(words, self.notes[-1]["error"])
            summary = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((summary["status"], summary["completed"], summary["reproduced"]), (shown_status, False, False), code)

    def test_the_attempt_folder_says_it_is_a_replay_and_holds_no_secret(self):
        cid = self.zap_candidate(role="alice")
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        self.result(cid)
        invocation = json.loads((self.folder / "invocation.json").read_text())
        self.assertEqual((invocation["mode"], invocation["candidate"], invocation["role"], invocation["tool"]), ("replay", cid, "alice", "zap"))
        self.assertEqual(self.folder, self.run_dir / "dast" / "zap" / "1")
        self.assertIn("ZAP_AUTH_HEADER_VALUE=Bearer tok-alice-example", self.private["env"][1])       # ZAP reads its header from its environment
        self.assertEqual(self.private["env"][0], 0o600)
        self.assertFalse(self.private["env"][2].exists())
        for found in self.run_dir.rglob("*"):
            if found.is_file():
                self.assertNotIn("tok-alice-example", found.read_text(errors="replace"), found.name)
        self.result(cid)
        self.assertEqual(self.folder, self.run_dir / "dast" / "zap" / "2")                 # one folder per attempt

    def test_the_verify_file_is_numbered_by_the_attempt_and_not_by_the_scanner_folder(self):             # plan 6, T4: gap 84
        first = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        other = self.zap_candidate(oracle="zap-10038", uri=BASE + "/", param=None)
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        names = []
        for cid in (first, first, other, first):                                  # the folders are dast/zap/1 to 4; the attempts of `first` are 1, 2 and 3
            names.append(Path(self.result(cid)["candidates_file"]).name)
        self.assertEqual(names, ["%s-1.json" % first, "%s-2.json" % first, "%s-1.json" % other, "%s-3.json" % first])
        self.assertEqual(sorted(p.name for p in (self.run_dir / "dast" / "zap").iterdir()), ["1", "2", "3", "4"])
        # an attempt that did not complete leaves no file and takes no number
        self.guard_status, self.writes = 1, (0, 1)
        self.assertEqual(self.result(first)["completed"], False)
        self.guard_status = 0
        self.assertEqual(Path(self.result(first)["candidates_file"]).name, "%s-4.json" % first)

    def test_a_refused_second_scanner_leaves_no_new_numbered_folder(self):                  # plan 6, T4, carried from T8
        cid = self.zap_candidate()
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        self.assertEqual(self.result(cid)["completed"], True)
        base = self.run_dir / "dast" / "zap"
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["1"])
        fd = scanrun._hold_scanner(self.root, RUN, "nuclei")
        try:
            rc, _ = self.replay(cid)
        finally:
            scanrun.locking.release(fd)
        self.assertEqual(rc, 4)
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["1"])                       # the folder `prepare` reserved is gone again
        self.assertEqual(self.notes[-1]["scanner"], "zap")                                     # and no new note was written for the refused try
        self.assertEqual(len(self.notes), 1)

    def test_the_evidence_of_the_replayed_candidate_is_left_as_it_was(self):
        cid = self.zap_candidate(oracle="zap-10096", uri=BASE + "/rest/products/1", param=None)
        evidence = self.run_dir / findings.find_candidate(self.run_dir, cid)["evidence"][0]
        original = evidence.read_text()
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text()
        self.result(cid)
        self.assertEqual(evidence.read_text(), original)

    def test_the_role_value_is_hidden_in_what_the_scanner_wrote(self):
        self.output["zap"] = (FIXTURES / "zap" / "report.json").read_text().replace("zapprobe", "tok-alice-example")
        cid = self.zap_candidate(role="alice")
        self.result(cid)
        for found in self.run_dir.rglob("*"):
            if found.is_file():
                self.assertNotIn("tok-alice-example", found.read_text(errors="replace"), found.name)

    def test_the_container_and_then_the_proxy_go_when_the_run_fails(self):                # Review Focus 5
        judge = allow_all()
        cid = self.zap_candidate(uri=STAGING + "/rest/products/search?q=apple")
        for code, rows in ((125, []), (124, [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}])):
            self.egress_calls.clear()
            self.order.clear()
            self.guard_status = code
            self.engine_rows = rows
            rc, _ = self.replay(cid, judge=judge)
            self.assertEqual(rc, code)
            self.assertEqual([c[0] for c in self.egress_calls], ["start", "stop"])
            self.assertEqual(self.order, ["rm", "stop"] if rows else ["stop"])

    def test_a_replay_that_starts_a_scanner_takes_the_lock_of_the_run(self):                # plan 6, T8 (62): ZAP, Nuclei and dalfox replays are heavy scanners too
        cid = self.zap_candidate(uri=BASE + "/rest/products/1")
        fd = scanrun._hold_scanner(self.root, RUN, "nuclei")
        self.addCleanup(lambda: scanrun.locking.release(fd) if fd is not None else None)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.replay(cid)
        self.assertEqual(rc, 4)
        self.assertIn("another scanner (nuclei, started ", err.getvalue())
        self.assertEqual([a for a in self.seen if any(w.endswith("qa_guard.py") for w in a[:3])], [])      # no guard command: nothing started
        scanrun.locking.release(fd)
        fd = None
        self.assertEqual(self.replay(cid)[0], 0)                                                 # and the lock is free again once the holder ended
        again = scanrun._hold_scanner(self.root, RUN, "zap")                                     # the replay released its own
        scanrun.locking.release(again)

    def test_a_runner_that_raises_still_removes_the_container_and_the_proxy(self):
        self.explode = True
        self.engine_rows = [{"ID": "0123456789ab", "Names": "x", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        cid = self.zap_candidate(uri=STAGING + "/rest/products/search?q=apple")
        rc, _ = self.replay(cid, judge=allow_all())
        self.assertEqual(rc, 5)                                                              # the command's own "cannot read or write state"
        self.assertEqual(self.order, ["rm", "stop"])

    def test_a_missing_image_is_exit_4_before_anything_runs(self):
        self.image = False
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc, _ = self.replay(self.zap_candidate())
        self.assertEqual(rc, 4)
        self.assertIn("provision.py install --tool zap", err.getvalue())
        self.assertFalse(any(any(w.endswith("qa_guard.py") for w in a[:3]) for a in self.seen))
        self.assertFalse((self.run_dir / "dast").exists())

    def test_the_time_budget_is_checked_and_caps_the_run(self):
        cid = self.zap_candidate()
        for bad in ("0", "31", "-2"):
            self.assertEqual(self.replay(cid, "--max-minutes", bad)[0], 2, bad)
        self.result(cid, "--max-minutes", "7")
        plan = scope_plan(self.files["plan.yaml"])
        self.assertEqual(plan["env"]["parameters"]["maxDuration"], (7 + 5) * 60)
        guard = self.guard_argv
        self.assertEqual(int(guard[guard.index("--timeout") + 1]), (7 + 5) * 60 + 180 - 30)       # the guard stops the tool a little before the runner gives up

    def test_a_bad_run_or_an_unreadable_candidates_folder_is_exit_2(self):
        cid = self.zap_candidate()
        self.assertEqual(self.main("replay", "--run", "20260101-000000-ffff", "--candidate", cid)[0], 2)
        self.assertEqual(self.main("replay", "--run", RUN, "--candidate", "SEC-0123abcd")[0], 2)
        (self.run_dir / "candidates" / "dast-zap.json").write_text("not json")
        self.assertEqual(self.replay(cid)[0], 2)


class Matching(unittest.TestCase):
    def pair(self, **new):
        original, _ = make_candidate("zap", "zap-10096", "http://x.example.test/rest/products/1?id=3", "id")
        other = {"route": original["route"], "oracle": original["oracle"], "tool": "zap", "location": {"parameter": "id"}}
        other.update(new)
        return original, other

    def test_the_same_tool_needs_the_same_oracle_route_and_parameter(self):
        original, other = self.pair()
        self.assertTrue(dast_cmd.same_issue(original, other, "zap"))
        for change in ({"oracle": "zap-10038"}, {"route": "GET /other"}, {"location": {"parameter": "x"}}, {"location": {}}):
            original, other = self.pair(**change)
            self.assertFalse(dast_cmd.same_issue(original, other, "zap"), change)

    def test_dalfox_confirms_another_scanners_candidate_with_a_verified_finding_on_the_same_route_and_parameter(self):
        original, other = self.pair(oracle="dalfox-xss", tool="dalfox")
        self.assertTrue(dast_cmd.same_issue(original, other, "dalfox"))
        original, other = self.pair(oracle="zap-10096", tool="dalfox")
        self.assertFalse(dast_cmd.same_issue(original, other, "dalfox"))                 # only dalfox's own oracle confirms for dalfox
        original, other = self.pair(oracle="dalfox-xss", tool="dalfox", route="GET /other")
        self.assertFalse(dast_cmd.same_issue(original, other, "dalfox"))

    def test_odd_shapes_never_match(self):
        original, other = self.pair()
        for bad in (None, {}, {"location": "x"}):
            self.assertFalse(dast_cmd.same_issue(original, bad or {}, "zap"))
        original["location"] = "x"
        self.assertFalse(dast_cmd.same_issue(original, other, "zap"))


class NoExploitNoReport(unittest.TestCase):
    """A `DAST-` candidate becomes a finding only with its evidence and two reproductions."""
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        patcher = mock.patch.dict(os.environ, TOKENS)                  # the scope names both tokens: set, so no "not set" warning is printed
        patcher.start()
        self.addCleanup(patcher.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def test_a_dast_candidate_needs_evidence_and_two_reproductions(self):                # Task 8 stub
        candidate, evidence = make_candidate("zap", "zap-10096", "http://shop.example.test/rest/products/1", None)
        with secrets_scrub.active(self.root):
            twice = findings.from_candidate(candidate, confidence="high", oracle_level=1, reproductions=2, attempts=2)
            self.assertTrue(findings.is_confirmed(findings.normalize(twice)))
            once = findings.from_candidate(candidate, confidence="low", oracle_level=1, reproductions=1, attempts=2)
            self.assertFalse(findings.is_confirmed(findings.normalize(once)))               # one reproduction is not enough
            self.assertTrue(findings.normalize(once)["evidence"])
            bare = dict(candidate)
            bare.pop("evidence")
            with self.assertRaisesRegex(findings.FindingError, "no exploit, no report"):
                findings.normalize(findings.from_candidate(bare, confidence="high", oracle_level=1, reproductions=2, attempts=2))
            empty = dict(candidate, evidence=[])
            with self.assertRaisesRegex(findings.FindingError, "no exploit, no report"):
                findings.normalize(findings.from_candidate(empty, confidence="high", oracle_level=1, reproductions=2, attempts=2))

    def test_the_importer_writes_candidates_that_carry_their_evidence_and_replay_can_read_it(self):
        run_dir = self.root / ".deep-qa/runs" / RUN
        folder = run_dir / "dast/nuclei/1"
        folder.mkdir(parents=True)
        shutil.copy(str(FIXTURES / "nuclei" / "out.jsonl"), str(folder / "nuclei.jsonl"))
        with secrets_scrub.active(self.root):
            found = dast_import.candidates("nuclei", folder, run_dir=run_dir)
            for candidate in found["candidates"]:
                evidence = dast_import.read_evidence(run_dir, candidate)
                self.assertIsInstance(evidence, dict)
                self.assertTrue(evidence["template"])
                plan = None
                try:
                    plan = dast_cmd.plan_replay(candidate, evidence)
                except dast_cmd.Cannot:
                    self.assertNotEqual(candidate["location"]["method"], "GET")        # only a request with a body is blocked
                if plan is not None:
                    self.assertIn(plan.tool, ("nuclei", "dalfox"))
                    if plan.tool == "nuclei":
                        self.assertEqual(plan.template, evidence["template"])
        self.assertIsNone(dast_import.read_evidence(run_dir, {"evidence": ["../../etc/passwd"]}))
        self.assertIsNone(dast_import.read_evidence(run_dir, {"evidence": []}))
        self.assertIsNone(dast_import.read_evidence(run_dir, {"evidence": ["evidence/dast/nuclei/0123456789abcdef.json"]}))
        link = run_dir / "evidence/dast/nuclei/0123456789abcdef.json"
        link.symlink_to(self.root / ".deep-qa/scope.yml")
        self.assertIsNone(dast_import.read_evidence(run_dir, {"evidence": ["evidence/dast/nuclei/0123456789abcdef.json"]}))


class CommandLine(unittest.TestCase):
    """The real command, without the scripted runner: usage errors and the guard's own refusal."""

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)

    def cli(self, *args):
        return run_py(SECQA / "dast_cmd.py", "--root", str(self.root), *args, cwd=self.root, env={"DEEP_QA_ALICE_TOKEN": "tok-alice-example"})

    def test_usage_errors(self):
        self.assertEqual(self.cli("replay", "--run", RUN).returncode, 2)
        self.assertEqual(self.cli("replay", "--run", RUN, "--candidate", "SEC-0123abcd").returncode, 2)
        self.assertEqual(self.cli("replay", "--run", "nope", "--candidate", "DAST-0123abcd").returncode, 2)
        self.assertEqual(self.cli("sqlmap").returncode, 2)
        self.assertEqual(self.cli("replay", "--run", RUN, "--candidate", "DAST-0123abcd", "--dry-run").returncode, 2)     # no candidate file yet
