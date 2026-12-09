from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import common
import ledger
import state
from findings import add
from report import HEADINGS, TOOL_VERSION, build, junit_xml
from test_findings import BUG, SEC

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

REPORT_PY = DEEPQA / "report.py"
OBSERVATION = {**BUG, "kind": "observation", "oracle": "llm-judgement", "oracle_level": 3, "route": "/pricing",
               "signature": "price looks odd", "title": "Pricing page wording is odd",
               "reproductions": {"passed": 1, "attempts": 1}}
UNCONFIRMED = {**BUG, "signature": "TypeError: other", "title": "Maybe broken coupon",
               "reproductions": {"passed": 1, "attempts": 3}}


def guard(root, run_id, event, *extra):
    result = subprocess.run(common.guard_argv("--root", str(root), "ledger", "append", "--run", run_id,
                                              "--event", event, *extra), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def write_cache(root, surfaces=("web", "android"), doctor=None):
    cache = root / ".deep-qa" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "surfaces.json").write_text(json.dumps(
        {"schema": "deep-qa/surfaces@1", "surfaces": [{"surface": s} for s in surfaces]}), encoding="utf-8")
    if doctor is None:
        doctor = {"web": {"status": "ok", "skill_installed": True},
                  "android": {"status": "unavailable", "reason": "no emulator", "skill_installed": False}}
    (cache / "doctor.json").write_text(json.dumps({"schema": "deep-qa/doctor@1", "capabilities": doctor}),
                                       encoding="utf-8")


def make_run(test, findings=(BUG, UNCONFIRMED, OBSERVATION), cache=True):
    root = make_project(test, {})
    rid = state.new_run(root, "standard")
    run = root / ".deep-qa" / "runs" / rid
    t1 = state.plan_add(run, "web", "Walk the checkout")
    t2 = state.plan_add(run, "android", "Boot the emulator")
    state.plan_set(run, t1, "done")
    state.plan_set(run, t2, "skipped", "no KVM")
    for raw in findings:
        add(run, raw)
    guard(root, rid, "model.stage", "--model", "demo-model", "--tokens", "1000", "--usd", "0.5")
    guard(root, rid, "model.stage", "--model", "demo-model", "--usd", "0.5")
    if cache:
        write_cache(root)
    return root, rid, run


def ledger_note(run, detail):
    ledger.append(run / "ledger.jsonl", "note", {"detail": detail})


def render_run(root, rid, run, lang="en"):
    build(root, rid, lang=lang)
    return (run / "report.md").read_text(encoding="utf-8")


def flow(flow_id, status):
    return {"id": flow_id, "surface": "web", "role": "user", "risk": [], "class": "observe", "title": flow_id,
            "steps": [], "status": status, "result": None, "spec": None}


def rp(root, *args):
    return run_py(REPORT_PY, "--root", str(root), *args, cwd=root)


class FlowsBlockedAndScanners(unittest.TestCase):
    def test_a_failed_scanner_is_shown_as_failed_with_no_results(self):                # final review I3
        root, rid, run = make_run(self)
        ledger_note(run, {"scanner": "trivy", "status": "failed", "exit": 137, "results": 0, "seconds": 4.5,
                          "error": "killed"})
        ledger_note(run, {"scanner": "syft", "status": "ran", "exit": 0, "results": 120, "seconds": 2})
        text = render_run(root, rid, run)
        trivy = next(line for line in text.splitlines() if line.startswith("| trivy "))
        syft = next(line for line in text.splitlines() if line.startswith("| syft "))
        self.assertIn("failed, exit 137", trivy)
        self.assertNotIn("ran", trivy)
        self.assertIn(" - ", trivy)                                           # no results figure for a scan that did not run
        self.assertIn("ran, exit 0", syft)
        self.assertIn("120", syft)

    def test_flows_blocked_origins_and_static_scanners(self):
        root, rid, run = make_run(self)
        (run / "flows.json").write_text(json.dumps({"schema": "deep-qa/flows@1", "flows": [
            flow("a", "passed"), flow("b", "failed"), flow("c", "blocked")]}))
        (run / "candidates").mkdir(exist_ok=True)
        (run / "candidates/web-a.json").write_text(json.dumps(
            {"blocked": [{"origin": "https://tracker.example.com", "method": "POST"}]}))
        ledger_note(run, {"scanner": "opengrep", "exit": 0, "results": 3, "seconds": 12})
        ledger_note(run, {"scanner": "trufflehog", "skipped": "image not pulled"})
        text = render_run(root, rid, run)
        for needle in ("## Flows", "| passed | 1 |", "| failed | 1 |", "| blocked | 1 |", "## Blocked origins",
                       "https://tracker.example.com", "| POST |", "## Static scanners", "| opengrep | ran, exit 0 | 3 | 12 |",
                       "| trufflehog | skipped: image not pulled | - | - |",
                       "dynamic security: not in this version (plan 3)"):
            self.assertIn(needle, text)

    def test_the_report_names_the_ip_literal_redirect_in_both_languages(self):   # Review Focus 1
        root, rid, run = make_run(self)
        english = render_run(root, rid, run)
        self.assertIn("residual risk, IP-literal redirect", english)
        self.assertLess(english.index("dynamic security: not in this version"), english.index("IP-literal redirect"))
        self.assertLess(english.index("IP-literal redirect"), english.index("## Flows"))
        russian = render_run(root, rid, run, lang="ru")
        self.assertIn("остаточный риск, редирект на IP-адрес", russian)
        self.assertNotIn("IP-literal redirect", russian)

    def test_empty_sections_say_none_and_a_broken_flows_file_does_not_stop_the_report(self):
        root, rid, run = make_run(self)
        text = render_run(root, rid, run)
        for heading in ("Flows", "Blocked origins", "Static scanners"):
            self.assertRegex(text, r"## %s\n\nnone\n" % heading)
        (run / "flows.json").write_text("{not json")
        self.assertIn("flows.json is unreadable", render_run(root, rid, run))

    def test_blocked_origins_are_masked_merged_capped_and_never_read_through_a_link(self):
        root, rid, run = make_run(self)
        (run / "candidates").mkdir(exist_ok=True)
        many = [{"origin": "https://h%03d.example.com" % i, "method": "GET"} for i in range(60)]
        (run / "candidates/web-a.json").write_text(json.dumps({"blocked": many}))
        (run / "candidates/web-b.json").write_text(json.dumps({"blocked": many[:3] + [
            {"origin": "https://u.example.com/?token=abcdef0123456789abcdef", "method": "GET"}]}))
        outside = make_project(self, {"out.json": json.dumps({"blocked": [{"origin": "https://linked.example.com", "method": "GET"}]})})
        (run / "candidates/web-c.json").symlink_to(outside / "out.json")
        (run / "candidates/web-d.json").write_text("{not json")
        section = render_run(root, rid, run).split("## Blocked origins")[1].split("## Static scanners")[0]
        self.assertEqual(section.count("example.com"), 50)
        self.assertNotIn("linked.example.com", section)
        self.assertNotIn("abcdef0123456789abcdef", section)

    def test_russian_headings_for_the_new_sections(self):
        root, rid, run = make_run(self)
        text = render_run(root, rid, run, "ru")
        for needle in ("## Потоки", "## Заблокированные источники", "## Статические сканеры", "план 3"):
            self.assertIn(needle, text)

    def test_untrusted_scanner_text_is_escaped(self):
        root, rid, run = make_run(self)
        ledger_note(run, {"scanner": "x|y", "skipped": "<b>[a](http://x)</b>"})
        text = render_run(root, rid, run)
        self.assertNotIn("<b>", text)
        self.assertNotIn("[a](http", text)


class Content(unittest.TestCase):
    def test_report_md_has_matrix_findings_and_cost(self):
        root, rid, run = make_run(self)
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        for needle in ["## Coverage", "| web | yes |", "checked", "| android | yes |", "skipped", "no KVM", "| ios | no |",
                       "Cost per confirmed bug: USD 1.00", "## Unconfirmed", "## Observations", "Ledger: intact",
                       "<!-- verdict: written by the agent in the user's language -->"]:
            self.assertIn(needle, md)
        self.assertTrue(md.startswith("# Deep QA report " + rid))
        order = [md.index(h) for h in ("## Coverage", "## Findings", "## Unconfirmed", "## Observations",
                                       "## Generated tests", "## Cost", "## Policy")]
        self.assertEqual(order, sorted(order))
        self.assertIn("[evidence/trace.zip](evidence/trace.zip)", md)
        self.assertIn("2/3", md)
        self.assertIn("Maybe broken coupon", md.split("## Unconfirmed")[1].split("## Observations")[0])
        self.assertIn("Pricing page wording is odd", md.split("## Observations")[1].split("## Generated")[0])
        self.assertNotIn("Pricing page wording is odd", md.split("## Unconfirmed")[0])

    def test_the_computed_verdict_line(self):
        root, rid, run = make_run(self)
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        line = md.split("<!-- verdict")[1].split("\n")[1]
        for needle in ("1 high", "Observations: 1", "web", "android"):
            self.assertIn(needle, line)

    def test_security_is_always_detected_and_unknown_capability_is_shown(self):
        root, rid, run = make_run(self, cache=False)
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("| security | yes | unknown |", md)
        self.assertIn("| web | no | unknown |", md)

    def test_not_run_reasons_follow_the_order(self):                               # R53
        root, rid, run = make_run(self, cache=False)
        write_cache(root, surfaces=("api", "mcp", "cli", "web"), doctor={
            "api": {"status": "unavailable", "reason": "no openapi tool", "skill_installed": True},
            "mcp": {"status": "ok", "skill_installed": False},
            "cli": {"status": "ok", "skill_installed": True}})
        build(root, rid)
        rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| (\w+) \|.*$",
                                                            (run / "report.md").read_text(encoding="utf-8"), re.M)}
        self.assertIn("not run", rows["api"])
        self.assertIn("no openapi tool", rows["api"])
        self.assertIn("no surface skill in this version", rows["mcp"])
        self.assertIn("not planned", rows["cli"])
        self.assertIn("not detected", rows["ios"])
        self.assertIn("not detected", rows["telegram"])

    def test_without_a_doctor_cache_a_detected_surface_has_no_skill(self):
        root, rid, run = make_run(self, cache=False)
        write_cache(root, surfaces=("api",))
        (root / ".deep-qa/cache/doctor.json").unlink()
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertRegex(md, r"\| api \| yes \| unknown \| not run \| no surface skill in this version \|")

    def test_a_malformed_cache_counts_as_absent(self):
        root, rid, run = make_run(self, cache=False)
        (root / ".deep-qa/cache").mkdir(parents=True, exist_ok=True)
        (root / ".deep-qa/cache/surfaces.json").write_text("{broken", encoding="utf-8")
        (root / ".deep-qa/cache/doctor.json").write_text('["x"]', encoding="utf-8")
        build(root, rid)
        self.assertIn("| web | no | unknown |", (run / "report.md").read_text(encoding="utf-8"))

    def test_a_policy_refusal_is_blocked_not_skipped(self):                        # spec 7.6, R53
        root, rid, run = make_run(self)
        guard(root, rid, "blocked_by_policy", "--surface", "ios")
        t = state.plan_add(run, "ios", "Probe the iOS app")
        state.plan_set(run, t, "skipped", "owner asked to skip")
        ledger.append(run / "ledger.jsonl", "action.check", {"verdict": "deny", "reason": "out of scope"})
        ledger.append(run / "ledger.jsonl", "action.check", {"verdict": "allow", "reason": "in scope"})
        ledger.append(run / "ledger.jsonl", "action.refused", {"reason": "rate limit"})
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertRegex(md, r"\| ios \| no \| unknown \| blocked \| blocked by policy \|")
        policy = md.split("## Policy")[1]
        self.assertRegex(policy, r"(?s)Blocked by policy: 1.*Refused actions: 1.*Denied checks: 1")

    def test_a_blocked_failed_and_skipped_task_show_in_that_order(self):
        root, rid, run = make_run(self)
        for surface, status, reason in (("api", "skipped", "s"), ("api", "failed", "f"), ("mcp", "failed", "f2"),
                                        ("mcp", "skipped", "s2"), ("cli", "blocked", "b3"), ("cli", "failed", "f3")):
            state.plan_set(run, state.plan_add(run, surface, "x"), status, reason)
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertRegex(md, r"\| api \| no \| unknown \| failed \| f \|")
        self.assertRegex(md, r"\| mcp \| no \| unknown \| failed \| f2 \|")
        self.assertRegex(md, r"\| cli \| no \| unknown \| blocked \| b3 \|")

    def test_generated_tests_and_none(self):
        root, rid, run = make_run(self)
        build(root, rid)
        self.assertIn("none", (run / "report.md").read_text(encoding="utf-8").split("## Generated tests")[1]
                      .split("## Cost")[0])
        guard(root, rid, "test.generated", "--surface", "web", "--detail", json.dumps({"path": "tests/e2e/checkout.spec"}))
        guard(root, rid, "test.generated", "--surface", "api")
        build(root, rid)
        section = (run / "report.md").read_text(encoding="utf-8").split("## Generated tests")[1].split("## Cost")[0]
        self.assertIn("web: tests/e2e/checkout.spec", section)
        self.assertIn("api: (no path)", section)

    def test_muted_findings_appear_nowhere(self):
        root, rid, run = make_run(self, findings=(BUG, {**UNCONFIRMED, "status": "muted", "title": "Muted one"},
                                                  {**OBSERVATION, "status": "muted", "title": "Muted obs"}))
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("Muted", md)

    def test_confirmed_findings_sort_by_severity_then_id(self):
        low = {**BUG, "severity": "low", "signature": "a", "title": "Low one"}
        crit = {**BUG, "severity": "critical", "signature": "b", "title": "Critical one"}
        root, rid, run = make_run(self, findings=(low, BUG, crit))
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertLess(md.index("Critical one"), md.index(BUG["title"]))
        self.assertLess(md.index(BUG["title"]), md.index("Low one"))

    def test_russian_headings(self):
        root, rid, run = make_run(self)
        build(root, rid, lang="ru")
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Покрытие", md)
        self.assertNotIn("## Coverage", md)
        self.assertEqual(set(HEADINGS["en"]), set(HEADINGS["ru"]))

    def test_an_unknown_language_falls_back_to_english(self):
        root, rid, run = make_run(self)
        build(root, rid, lang="de")
        self.assertIn("## Coverage", (run / "report.md").read_text(encoding="utf-8"))

    def test_no_confirmed_bugs_means_cost_na(self):
        root, rid, run = make_run(self, findings=(OBSERVATION,))
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("Cost per confirmed bug: n/a", md)

    def test_the_cost_adds_every_entry(self):
        root, rid, run = make_run(self)
        guard(root, rid, "model.stage", "--tokens", "500", "--eur", "0.25")
        build(root, rid)
        cost = (run / "report.md").read_text(encoding="utf-8").split("## Cost")[1].split("## Policy")[0]
        self.assertIn("1500", cost)
        self.assertIn("USD 1.00", cost)
        self.assertIn("EUR 0.25", cost)


class Untrusted(unittest.TestCase):
    def test_hostile_text_is_flattened_and_escaped(self):                           # R52
        root, rid, run = make_run(self, findings=({**BUG, "title": "a|b <img src=x> <script>"},))
        plan = json.loads((run / "plan.json").read_text())
        plan["tasks"][1]["reason"] = "line one\nline two\r\n| <b>bold</b>\ttab"
        (run / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        write_cache(root, surfaces=("web", "api"), doctor={"api": {"status": "unavailable", "reason": "x\n## Injected | <i>"}})
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn(r"a\|b &lt;img src=x&gt; &lt;script&gt;", md)
        self.assertIn(r"line one line two \| &lt;b&gt;bold&lt;/b&gt; tab", md)
        self.assertNotIn("<img", md)
        self.assertNotIn("<script", md)
        self.assertNotIn("<b>", md)
        self.assertNotIn("\n## Injected", md)
        # `#` is escaped too since the final review (I5): a heading marker cannot start a line either way
        self.assertIn(r"x \#\# Injected \| &lt;i&gt;", md)

    def test_markdown_links_and_images_in_a_title_are_defused(self):                # I5
        title = "![x](https://evil.example.test/p?d=S) [a](javascript:alert(1)) *b* _c_ `d` ~e~ # f \\g"
        root, rid, run = make_run(self, findings=({**BUG, "title": title},))
        plan = json.loads((run / "plan.json").read_text())
        plan["tasks"][1]["reason"] = title
        (run / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        hits = [line for line in md.splitlines() if "evil.example.test" in line]
        self.assertEqual(len(hits), 2)
        escaped = r"\!\[x\]\(https://evil.example.test/p?d=S\) \[a\]\(javascript:alert\(1\)\) \*b\* \_c\_ \`d\` \~e\~ \# f \\g"
        for line in hits:
            cell = line.split(" | ")[3] if line.startswith("| DQ-") else line.split(" | ")[-1]
            self.assertEqual(cell.rstrip(" |"), escaped, line)
            self.assertNotIn("![", cell)
            self.assertNotIn("](", cell)
            self.assertIsNone(re.search(r"(?<!\\)\[", cell))

    def test_invisible_and_bidi_characters_are_removed(self):                       # ledger 222/223
        root, rid, run = make_run(self, findings=({**BUG, "title": "safe\u202e\u200b\u2066text\ufeff!"},))
        plan = json.loads((run / "plan.json").read_text())
        plan["tasks"][1]["reason"] = "a\u202eb\u200bc\u2060d\x85e\x9ff\u2028g\ufffeh\uffffi\ud800j\r\n\tk"
        (run / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        for char in "\u202e\u200b\u2066\u2060\x85\x9f\u2028\ufeff\ufffe\uffff":
            self.assertNotIn(char, md, hex(ord(char)))
        self.assertIn(r"safetext\!", md)
        self.assertIn("| abcdefghij k |", md)                          # CR, LF and tab runs become one space
        junit = (run / "junit/deep-qa.xml").read_text(encoding="utf-8")
        for char in "\u202e\u200b\u2060":
            self.assertNotIn(char, junit)

    def test_the_escape_set_is_named_in_the_module_docstring(self):                 # I5
        import report
        for char in "\\[]()!*_`#~|<>":
            self.assertIn(char, report.__doc__, char)
            self.assertEqual(report._md("a" + char + "b").count("a"), 1)
        self.assertEqual(report._md("a_b*c#d~e|f<g>h\\i"), r"a\_b\*c\#d\~e\|f&lt;g&gt;h\\i")
        source = Path(report.__file__).read_text(encoding="utf-8")
        for char in ("\ufffe", "\uffff", "\u2028", "\u2029"):
            self.assertNotIn(char, source, "raw %s in report.py" % hex(ord(char)))

    def test_long_text_is_cut_with_an_ellipsis(self):
        root, rid, run = make_run(self)
        plan = json.loads((run / "plan.json").read_text())
        plan["tasks"][1]["reason"] = "x" * 500
        (run / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        build(root, rid)
        md = (run / "report.md").read_text(encoding="utf-8")
        cell = re.search(r"\| android \| .*? \| skipped \| (x+\.\.\.) \|", md).group(1)
        self.assertEqual(len(cell), 200)

    def test_junit_attributes_use_the_cleaned_text(self):
        plan = {"tasks": [{"id": "t01", "surface": "web", "status": "skipped", "reason": "a\nb <c> & " + "z" * 300}]}
        root_el = ET.fromstring(junit_xml(plan, []))
        message = root_el.find(".//testcase[@name='t01']/skipped").get("message")
        self.assertTrue(message.startswith("a b <c> & z"))
        self.assertEqual(len(message), 200)

    def test_control_characters_never_reach_the_xml(self):
        plan = {"tasks": [{"id": "t01", "surface": "web", "status": "skipped", "reason": "bad\x00\x1b\ud800 char"}]}
        ET.fromstring(junit_xml(plan, []))


class Secrets(unittest.TestCase):                                                   # R71, Review Focus 4
    def test_no_planted_secret_reaches_any_output(self):
        planted = "hunter2-example"
        leaky = {**BUG, "title": "Login fails with password=%s" % planted,
                 "steps": ["curl -u jane:%s https://staging.example.test/login" % planted],
                 "actual": "Authorization: Bearer %s" % planted,
                 "location": {"uri": "https://staging.example.test/login?token=%s" % planted}}
        sec = {**SEC, "title": "Token leak api_key=%s" % planted, "signature": "leak-" + planted[:6],
               "location": {"uri": "https://staging.example.test/s?access_token=%s" % planted, "parameter": "q"}}
        root, rid, run = make_run(self, findings=(leaky, sec))
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("report.md", "findings.sarif", "junit/deep-qa.xml", "findings.jsonl", "ledger.jsonl"):
            self.assertNotIn(planted, (run / name).read_text(encoding="utf-8"), name)
        # the report escapes Markdown (I5), so the mask shows as `\*\*\*` there; SARIF and JUnit keep it as it is
        self.assertIn(r"password=\*\*\*", (run / "report.md").read_text(encoding="utf-8"))
        self.assertIn("api_key=***", (run / "findings.sarif").read_text(encoding="utf-8"))
        self.assertIn("password=***", (run / "junit/deep-qa.xml").read_text(encoding="utf-8"))


class QuotedSecrets(unittest.TestCase):                                             # R72
    def test_no_quoted_form_reaches_any_output(self):
        from test_findings import PLANTED, QUOTED_FORMS, WRAPPED_FORMS
        found = []
        for i, (form, _) in enumerate(QUOTED_FORMS + WRAPPED_FORMS):
            found.append({**BUG, "signature": "quoted-%d" % i, "title": "Leak %d %s" % (i, form),
                          "actual": form, "steps": [form]})
            found.append({**SEC, "signature": "quoted-sec-%d" % i, "title": "Sec %d %s" % (i, form)})
        root, rid, run = make_run(self, findings=found)
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("findings.jsonl", "report.md", "findings.sarif", "junit/deep-qa.xml"):
            self.assertNotIn(PLANTED, (run / name).read_text(encoding="utf-8"), name)


class Junit(unittest.TestCase):
    def test_junit_has_one_case_per_task(self):
        root, rid, run = make_run(self)
        plan = state.load_plan(run)
        from findings import load
        root_el = ET.fromstring(junit_xml(plan, load(run)))
        self.assertEqual([s.get("name") for s in root_el.findall("testsuite")],
                         ["deep-qa." + s for s in common.paths.SURFACES])
        web = root_el.find("testsuite[@name='deep-qa.web']")
        self.assertEqual(web.get("failures"), "1")
        self.assertEqual((web.get("tests"), web.get("errors"), web.get("skipped")), ("1", "0", "0"))
        self.assertEqual(root_el.find(".//testcase[@name='t02']/skipped").get("message"), "no KVM")
        self.assertEqual(root_el.find(".//testcase[@name='t02']").get("classname"), "android")
        failure = web.find("testcase[@name='t01']/failure")
        self.assertEqual(failure.get("type"), "high")
        self.assertIn(BUG["title"], failure.get("message"))
        self.assertEqual(root_el.find("testsuite[@name='deep-qa.ios']").get("tests"), "0")

    def test_task_statuses_map_to_junit_elements(self):                             # R54
        plan = {"tasks": [
            {"id": "t01", "surface": "api", "status": "failed", "reason": "crashed"},
            {"id": "t02", "surface": "api", "status": "blocked", "reason": "blocked by policy"},
            {"id": "t03", "surface": "api", "status": "pending"},
            {"id": "t04", "surface": "api", "status": "running"},
            {"id": "t05", "surface": "api", "status": "done"}]}
        suite = ET.fromstring(junit_xml(plan, [])).find("testsuite[@name='deep-qa.api']")
        self.assertEqual((suite.get("tests"), suite.get("errors"), suite.get("skipped"), suite.get("failures")),
                         ("5", "1", "3", "0"))
        self.assertEqual(suite.find("testcase[@name='t01']/error").get("message"), "crashed")
        self.assertEqual(suite.find("testcase[@name='t03']/skipped").get("message"), "not finished")
        self.assertEqual(suite.find("testcase[@name='t04']/skipped").get("message"), "not finished")
        self.assertEqual(suite.find("testcase[@name='t02']/skipped").get("message"), "blocked by policy")

    def test_a_confirmed_finding_without_a_done_task_is_never_dropped(self):         # R54
        from findings import normalize
        plan = {"tasks": [{"id": "t01", "surface": "security", "status": "skipped", "reason": "out of scope"}]}
        suite = ET.fromstring(junit_xml(plan, [normalize(SEC)])).find("testsuite[@name='deep-qa.security']")
        self.assertEqual(suite.get("failures"), "1")
        self.assertIsNotNone(suite.find("testcase[@name='findings']/failure"))
        self.assertEqual(suite.get("tests"), "2")

    def test_unconfirmed_findings_are_not_failures(self):
        from findings import normalize
        plan = {"tasks": [{"id": "t01", "surface": "web", "status": "done"}]}
        suite = ET.fromstring(junit_xml(plan, [normalize(UNCONFIRMED), normalize(OBSERVATION)])).find(
            "testsuite[@name='deep-qa.web']")
        self.assertEqual(suite.get("failures"), "0")


class Cli(unittest.TestCase):
    def test_cli_build_writes_three_files(self):
        root, rid, run = make_run(self)
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        base = ".deep-qa/runs/" + rid
        self.assertEqual(out, {"report": base + "/report.md", "sarif": base + "/findings.sarif",
                               "junit": base + "/junit/deep-qa.xml"})
        for rel in out.values():
            self.assertTrue((root / rel).is_file(), rel)
        sarif = json.loads((run / "findings.sarif").read_text())
        self.assertEqual(sarif["version"], "2.1.0")
        ET.fromstring((run / "junit/deep-qa.xml").read_text())

    def test_cli_lang_and_sarif_content(self):
        root, rid, run = make_run(self, findings=(BUG, SEC))
        self.assertEqual(rp(root, "build", "--run", rid, "--lang", "ru").returncode, 0)
        self.assertIn("## Покрытие", (run / "report.md").read_text(encoding="utf-8"))
        results = json.loads((run / "findings.sarif").read_text())["runs"][0]["results"]
        self.assertEqual([r["ruleId"] for r in results], ["CWE-79"])

    def test_build_twice_is_the_same_report(self):
        root, rid, run = make_run(self)
        rp(root, "build", "--run", rid)
        first = (run / "report.md").read_text(encoding="utf-8")
        rp(root, "build", "--run", rid)
        self.assertEqual((run / "report.md").read_text(encoding="utf-8"), first)

    def test_an_invalid_findings_file_stops_the_build(self):                         # R53
        root, rid, run = make_run(self)
        with open(str(run / "findings.jsonl"), "a") as f:
            f.write("{broken\n")
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 5)
        self.assertIn("line 4", r.stderr)
        for name in ("report.md", "findings.sarif", "junit/deep-qa.xml"):
            self.assertFalse((run / name).exists(), name)

    def test_a_broken_ledger_still_writes_the_report_then_exits_5(self):             # R53
        root, rid, run = make_run(self)
        path = run / "ledger.jsonl"
        lines = path.read_text().splitlines()
        entry = json.loads(lines[-1])
        entry["usd"] = 99.0                                                          # edit the last entry
        lines[-1] = json.dumps(entry)
        path.write_text("\n".join(lines) + "\n")
        bad_seq = ledger.verify(path).bad_seq
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertEqual(sorted(json.loads(r.stdout)), ["junit", "report", "sarif"])
        md = (run / "report.md").read_text(encoding="utf-8")
        self.assertIn("Ledger: broken at entry %d" % bad_seq, md)
        self.assertNotIn("99.00", md)                                                # nothing from the broken entry on
        self.assertIn("USD 0.50", md)
        self.assertTrue((run / "findings.sarif").is_file() and (run / "junit/deep-qa.xml").is_file())

    def test_a_missing_plan_is_exit_5(self):
        root, rid, run = make_run(self)
        (run / "plan.json").unlink()
        self.assertEqual(rp(root, "build", "--run", rid).returncode, 5)

    def test_hostile_identifiers_and_roots_are_refused_first(self):                   # R4/R33
        root, rid, run = make_run(self)
        before = sorted(str(p) for p in root.rglob("*"))
        for value in ("../../x", "..", "", "20260101-000000-abcd", rid + "\n", rid[:-4] + "ABCD", "/tmp/outside.txt"):
            with self.subTest(run=value):
                self.assertEqual(rp(root, "build", "--run", value).returncode, 2)
        r = run_py(REPORT_PY, "--root", str(root / "nowhere"), "build", "--run", rid, cwd=root)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(sorted(str(p) for p in root.rglob("*")), before)

    def test_unwritable_outputs_are_exit_5(self):
        root, rid, run = make_run(self)
        (run / "report.md").mkdir()                                                  # a directory where the file goes
        r = rp(root, "build", "--run", rid)
        self.assertEqual(r.returncode, 5)


class Version(unittest.TestCase):
    def test_tool_version_matches_the_manifest(self):
        self.assertEqual(TOOL_VERSION, json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())["version"])


if __name__ == "__main__":
    unittest.main()
