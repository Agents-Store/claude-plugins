from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import common
import ledger
import report as report_module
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
    result = guard_in_process(["--root", str(root), "ledger", "append", "--run", run_id, "--event", event, *extra])   # a set-up step: the guard's own code, no child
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


def ledger_note(run, detail, surface=None):
    fields = {"detail": detail} if surface is None else {"detail": detail, "surface": surface}
    ledger.append(run / "ledger.jsonl", "note", fields)


def section_of(text, heading, following):
    return text.split("## %s" % heading)[1].split("## %s" % following)[0]


def security_run(test, notes, surface="security"):
    """A run whose security task is done and whose ledger holds `notes` (each a scanner's detail) on `surface`."""
    root, rid, run = make_run(test)
    state.plan_set(run, state.plan_add(run, surface, "Scan"), "done")
    for detail in notes:
        ledger_note(run, detail, surface=surface)
    return root, rid, run


def ran(scanner, **more):
    return {"scanner": scanner, "status": "ran", "exit": 0, "results": 1, "seconds": 3, **more}


def failed(scanner, **more):
    return {"scanner": scanner, "status": "failed", "exit": 1, "results": 0, "seconds": 3, "error": "it broke", **more}


def row_of(text, surface):
    return next(line for line in text.splitlines() if line.startswith("| %s |" % surface))


def render_run(root, rid, run, lang="en"):
    build(root, rid, lang=lang)
    return (run / "report.md").read_text(encoding="utf-8")


def flow(flow_id, status):
    return {"id": flow_id, "surface": "web", "role": "user", "risk": [], "class": "observe", "title": flow_id,
            "steps": [], "status": status, "result": None, "spec": None}


def rp(root, *args):                                                               # S5: the script's own `main` in this process; `rp_process` starts the real one
    return run_main(report_module, "--root", str(root), *args, cwd=root)


def rp_process(root, *args):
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
                       "| trufflehog | skipped: image not pulled | - | - |"):
            self.assertIn(needle, text)
        self.assertNotIn("not in this version (plan 3)", text)

    def test_the_report_names_the_ip_literal_redirect_in_both_languages(self):   # Review Focus 1
        root, rid, run = make_run(self)
        english = render_run(root, rid, run)
        self.assertIn("residual risk, IP-literal redirect", english)
        self.assertLess(english.index("## Coverage"), english.index("IP-literal redirect"))
        self.assertLess(english.index("IP-literal redirect"), english.index("## Flows"))
        russian = render_run(root, rid, run, lang="ru")
        self.assertIn("остаточный риск, редирект на IP-адрес", russian)
        self.assertNotIn("IP-literal redirect", russian)

    def test_empty_sections_say_none_and_a_broken_flows_file_does_not_stop_the_report(self):
        root, rid, run = make_run(self)
        text = render_run(root, rid, run)
        for heading in ("Flows", "Blocked origins", "Static scanners", "Dynamic scanners"):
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
        for needle in ("## Потоки", "## Заблокированные источники", "## Статические сканеры", "## Динамические сканеры"):
            self.assertIn(needle, text)
        self.assertNotIn("план 3", text)

    def test_untrusted_scanner_text_is_escaped(self):
        root, rid, run = make_run(self)
        ledger_note(run, {"scanner": "x|y", "skipped": "<b>[a](http://x)</b>"})
        text = render_run(root, rid, run)
        self.assertNotIn("<b>", text)
        self.assertNotIn("[a](http", text)


MATRIX_SPEC = {"paths": {
    "/orders/{id}": {"get": {"responses": {}}, "delete": {"responses": {}}},
    "/shops/{shop}/orders/{id}": {"get": {"responses": {}}},
    "/files/{name}": {"get": {"responses": {}}},
    "/health": {"get": {"responses": {}}}}}


def write_matrix(run, owned=("/orders/{}",)):
    """`api/matrix/matrix.json` of the run, built by the matrix's own code: three single-parameter operations, one with two."""
    import role_matrix
    operations, _counts = role_matrix.operations_of(MATRIX_SPEC)
    owners = [{"object": key, "id": "1001", "role": "alice", "stale": False} for key in owned]
    role_matrix.save(run, role_matrix.assemble(operations, ["alice", "bob", "anonymous"], owners))


class DynamicScanners(unittest.TestCase):
    def test_dynamic_scanners_section_replaces_the_plan_3_line(self):
        root, rid, run = security_run(self, [{"scanner": "zap", "status": "ran", "exit": 0, "results": 3, "seconds": 120}])
        text = render_run(root, rid, run)
        self.assertIn("## Dynamic scanners", text)
        self.assertNotIn("not in this version", text.replace("no surface skill in this version", ""))
        self.assertIn("| zap | ran, exit 0 | 3 | 120 |", section_of(text, "Dynamic scanners", "Findings"))

    def test_static_and_dynamic_scanners_are_listed_apart(self):
        notes = [ran("trivy"), ran("zap"), ran("opengrep"), ran("nuclei"), failed("dalfox", exit=124), ran("syft")]
        root, rid, run = security_run(self, notes)
        ledger_note(run, ran("role-matrix", results=2), surface="api")
        text = render_run(root, rid, run)
        static = section_of(text, "Static scanners", "Dynamic scanners")
        dynamic = section_of(text, "Dynamic scanners", "Findings")
        for name in ("trivy", "opengrep", "syft"):
            self.assertIn("| %s |" % name, static)
            self.assertNotIn("| %s |" % name, dynamic)
        for name in ("zap", "nuclei", "dalfox", "role-matrix"):
            self.assertIn("| %s |" % name, dynamic)
            self.assertNotIn("| %s |" % name, static)
        self.assertIn("| dalfox | failed, exit 124: it broke | - | 3 |", dynamic)

    def test_a_replay_is_shown_as_a_replay_of_its_scanner_and_not_as_a_scan(self):
        notes = [ran("zap"), ran("zap", replay=True, candidate="DAST-0a1b2c3d"), failed("nuclei", exit=124, replay=True),
                 ran("role-matrix", replay=True)]
        root, rid, run = security_run(self, notes)
        dynamic = section_of(render_run(root, rid, run), "Dynamic scanners", "Findings")
        self.assertIn("| zap | ran, exit 0 | 1 | 3 |", dynamic)
        self.assertIn("| replay of zap | ran, exit 0 | 1 | 3 |", dynamic)
        self.assertIn("| replay of nuclei | failed, exit 124: it broke | - | 3 |", dynamic)
        self.assertIn("| replay of role-matrix |", dynamic)
        self.assertEqual(sum(1 for line in dynamic.splitlines() if line.startswith("| zap |")), 1)
        self.assertNotIn("DAST-0a1b2c3d", dynamic)                                  # the report names no candidate in a scanner row

    def test_a_refused_scan_is_not_shown_as_a_run(self):
        root, rid, run = security_run(self, [{"scanner": "zap", "status": "refused", "exit": 125, "results": 0, "seconds": 0.2,
                                              "error": "refused by the guard"}])
        row = next(line for line in render_run(root, rid, run).splitlines() if line.startswith("| zap |"))
        self.assertIn("refused, exit 125: refused by the guard", row)
        self.assertNotIn("ran", row)

    def test_the_section_states_the_limits_the_run_cannot_see_past(self):
        root, rid, run = security_run(self, [ran("zap")])
        dynamic = section_of(render_run(root, rid, run), "Dynamic scanners", "Findings")
        self.assertRegex(dynamic, r"(?i)request is not a GET cannot be replayed.*never confirmed")
        self.assertNotIn("role matrix has no cells", dynamic)                      # no matrix in this run: no counts to give

    def test_the_matrix_counts_of_operations_without_cells_come_from_the_matrix(self):
        root, rid, run = security_run(self, [ran("zap")])
        write_matrix(run)                          # /orders/{id}: owned, 2 ops; /files/{name}: no owner; /shops/.../{id}: two parameters
        dynamic = section_of(render_run(root, rid, run), "Dynamic scanners", "Findings")
        self.assertIn("role matrix: 2 of 4 operations have no cells (1 with several path parameters, 1 with no owner recorded)", dynamic)
        write_matrix(run, owned=("/orders/{}", "/files/{}"))
        dynamic = section_of(render_run(root, rid, run), "Dynamic scanners", "Findings")
        self.assertIn("role matrix: 1 of 4 operations have no cells (1 with several path parameters, 0 with no owner recorded)", dynamic)

    def test_a_damaged_matrix_does_not_stop_the_report(self):
        root, rid, run = security_run(self, [ran("zap")])
        (run / "api" / "matrix").mkdir(parents=True)
        (run / "api" / "matrix" / "matrix.json").write_text("{not json")
        dynamic = section_of(render_run(root, rid, run), "Dynamic scanners", "Findings")
        self.assertIn("role matrix could not be read", dynamic)

    def test_the_russian_section_and_limits(self):
        root, rid, run = security_run(self, [ran("zap"), ran("zap", replay=True)])
        write_matrix(run)
        text = render_run(root, rid, run, "ru")
        dynamic = section_of(text, "Динамические сканеры", "Находки")
        for needle in ("| zap | выполнен, код 0 | 1 | 3 |", "| повтор zap | выполнен, код 0 | 1 | 3 |", "не GET", "матрица ролей"):
            self.assertIn(needle, dynamic)
        self.assertNotIn("Dynamic scanners", text)

    def test_untrusted_dynamic_scanner_text_is_escaped(self):
        root, rid, run = security_run(self, [failed("zap", error="<b>[a](http://x)</b>|"), ran("x|y")])
        text = render_run(root, rid, run)
        self.assertNotIn("<b>", text)
        self.assertNotIn("[a](http", text)


class CoverageOfFailedScanners(unittest.TestCase):                                  # LEDGER:476
    def test_a_surface_whose_scanners_all_failed_is_not_checked(self):
        root, rid, run = security_run(self, [failed("trivy"), failed("zap", exit=124), {"scanner": "nuclei", "status": "refused",
                                                                                       "exit": 125, "results": 0, "seconds": 0}])
        text = render_run(root, rid, run)
        row = row_of(text, "security")
        self.assertIn("| failed |", row)
        self.assertIn("every scanner failed: nuclei, trivy, zap", row)
        self.assertRegex(text.split("\n")[3], r"Not done: .*security")
        self.assertNotRegex(text.split("\n")[3], r"Checked: [^.]*security")

    def test_one_scanner_that_ran_keeps_the_surface_checked(self):
        root, rid, run = security_run(self, [failed("trivy"), ran("syft")])
        self.assertIn("| checked |", row_of(render_run(root, rid, run), "security"))

    def test_the_latest_note_of_a_scanner_counts(self):
        root, rid, run = security_run(self, [failed("trivy"), ran("trivy")])
        self.assertIn("| checked |", row_of(render_run(root, rid, run), "security"))
        root, rid, run = security_run(self, [ran("trivy"), failed("trivy")])
        self.assertIn("| failed |", row_of(render_run(root, rid, run), "security"))

    def test_skipped_scanners_and_replays_do_not_decide_the_surface(self):
        root, rid, run = security_run(self, [{"scanner": "trufflehog", "skipped": "image not pulled"}, failed("zap", replay=True)])
        self.assertIn("| checked |", row_of(render_run(root, rid, run), "security"))
        root, rid, run = security_run(self, [failed("trivy"), {"scanner": "trufflehog", "skipped": "image not pulled"},
                                             ran("zap", replay=True)])
        self.assertIn("| failed |", row_of(render_run(root, rid, run), "security"))

    def test_a_failed_role_matrix_does_not_make_a_done_api_surface_failed(self):
        root, rid, run = security_run(self, [ran("trivy")])
        state.plan_set(run, state.plan_add(run, "api", "Replay roles"), "done")
        ledger_note(run, failed("role-matrix"), surface="api")
        text = render_run(root, rid, run)
        self.assertIn("| checked |", row_of(text, "api"))                 # Schemathesis, CATS and Hurl write no notes: one engine is not all
        self.assertNotIn("every scanner failed", row_of(text, "api"))
        self.assertRegex(text.split("\n")[3], r"Checked: [^.]*api")
        self.assertIn("| role-matrix | failed, exit 1: it broke | - | 3 |", section_of(text, "Dynamic scanners", "Findings"))

    def test_the_notes_of_another_scanner_on_the_api_surface_still_decide_it(self):
        root, rid, run = security_run(self, [ran("trivy")])
        state.plan_set(run, state.plan_add(run, "api", "Scan"), "done")
        ledger_note(run, failed("role-matrix"), surface="api")
        ledger_note(run, failed("hurl"), surface="api")
        self.assertIn("every scanner failed: hurl", row_of(render_run(root, rid, run), "api"))

    def test_the_role_matrix_module_is_put_last_on_the_path(self):
        import sys
        folder = str(APIQA)
        saved = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), saved))
        sys.path[:] = [p for p in sys.path if p != folder]
        import report
        report._role_matrix()
        self.assertEqual(sys.path[-1], folder)

    def test_a_task_that_was_not_done_keeps_its_own_reason(self):
        root, rid, run = make_run(self)
        state.plan_set(run, state.plan_add(run, "security", "Scan"), "skipped", "owner asked to skip")
        ledger_note(run, failed("trivy"), surface="security")
        row = row_of(render_run(root, rid, run), "security")
        self.assertIn("| skipped |", row)
        self.assertIn("owner asked to skip", row)

    def test_notes_without_a_surface_or_with_another_surface_are_not_counted(self):
        root, rid, run = security_run(self, [])
        ledger_note(run, failed("trivy"))                               # no surface field
        ledger_note(run, failed("zap"), surface="web")
        self.assertIn("| checked |", row_of(render_run(root, rid, run), "security"))

    def test_the_failed_reason_is_flattened_and_escaped_in_russian_too(self):
        root, rid, run = security_run(self, [failed("<i>x</i>")])
        row = row_of(render_run(root, rid, run, "ru"), "security")
        self.assertIn("| сбой |", row)
        self.assertIn("все сканеры завершились сбоем", row)
        self.assertNotIn("<i>", row)


class SecurityCapabilityFold(unittest.TestCase):
    """The doctor reports `security-static` and `security-dynamic`; the report's one `security` row folds them."""

    def row(self, static, dynamic):
        root, rid, run = make_run(self, cache=False)
        write_cache(root, surfaces=("web",), doctor={"security-static": static, "security-dynamic": dynamic})
        return row_of(render_run(root, rid, run), "security")

    def test_both_ok_is_ok_and_the_static_half_alone_is_limited(self):
        ok = {"status": "ok", "skill_installed": True}
        self.assertIn("| security | yes | ok |", self.row(ok, ok))
        row = self.row(ok, {"status": "limited", "skill_installed": True, "reason": "not ready: zap"})
        self.assertIn("| security | yes | limited |", row)
        row = self.row(ok, {"status": "unavailable", "skill_installed": True, "reason": "docker: an engine is needed"})
        self.assertIn("| security | yes | limited |", row)

    def test_no_static_half_means_unavailable_with_its_reason_when_the_task_did_not_run(self):
        root, rid, run = make_run(self, cache=False)
        write_cache(root, surfaces=("web",), doctor={
            "security-static": {"status": "unavailable", "reason": "docker: engine needed", "skill_installed": True},
            "security-dynamic": {"status": "unavailable", "reason": "docker: an engine is needed", "skill_installed": True}})
        row = row_of(render_run(root, rid, run), "security")
        self.assertIn("| security | yes | unavailable | not run | docker: engine needed |", row)

    def test_an_older_cache_with_one_security_entry_still_reads(self):
        root, rid, run = make_run(self, cache=False)
        write_cache(root, surfaces=("web",), doctor={"security": {"status": "ok", "skill_installed": True}})
        self.assertIn("| security | yes | ok |", row_of(render_run(root, rid, run), "security"))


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
            "mcp": {"status": "ok", "skill_installed": True},
            "cli": {"status": "ok", "skill_installed": True}})
        build(root, rid)
        rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| (\w+) \|.*$",
                                                            (run / "report.md").read_text(encoding="utf-8"), re.M)}
        self.assertIn("not run", rows["api"])
        self.assertIn("no openapi tool", rows["api"])
        self.assertIn("not planned", rows["mcp"])                                  # an installed MCP skill is no longer an example of a missing one: the next test removes a real file
        self.assertIn("not planned", rows["cli"])
        self.assertIn("not detected", rows["ios"])
        self.assertIn("not detected", rows["telegram"])

    def test_report_names_a_surface_whose_skill_file_is_missing_without_the_old_mcp_example(self):
        """The doctor's own `skill_installed` reads the file, so a surface whose SKILL.md is gone from a temporary copy of the plugin's skills is `no surface skill in this version`; the shipped folder has a file for every surface."""
        import collections
        import doctor
        import pathlib
        import shutil
        import tempfile
        checks = collections.defaultdict(lambda: {"status": "ok", "detail": ""})                 # every check answers ok: only the skill files differ

        def installed(skills):
            caps = doctor.capabilities(checks, {}, skills)
            return {surface: cap["skill_installed"] for surface, cap in caps.items()}, caps
        real, _caps = installed(PLUGIN / "skills")
        self.assertEqual([s for s, ok in real.items() if not ok], [])                          # the shipped plugin has a skill for every surface the doctor names
        for gone, surface in (("mcp-qa", "mcp"), ("cli-qa", "cli"), ("telegram-qa", "telegram")):
            with tempfile.TemporaryDirectory() as folder:
                copy = pathlib.Path(folder)
                for source in PLUGIN.glob("skills/*/SKILL.md"):
                    (copy / source.parent.name).mkdir()
                    shutil.copy(source, copy / source.parent.name / "SKILL.md")
                (copy / gone / "SKILL.md").unlink()
                flags, caps = installed(copy)
            self.assertEqual([s for s, ok in flags.items() if not ok], [surface])
            root, rid, run = make_run(self, cache=False)
            write_cache(root, surfaces=(surface, "cli" if surface != "cli" else "mcp"), doctor={s: {"status": c["status"], "skill_installed": c["skill_installed"]} for s, c in caps.items()})
            build(root, rid)
            rows = {m.group(1): m.group(0) for m in re.finditer(r"^\| (\w+) \|.*$", (run / "report.md").read_text(encoding="utf-8"), re.M)}
            self.assertIn("no surface skill in this version", rows[surface])
            other = "cli" if surface != "cli" else "mcp"
            self.assertNotIn("no surface skill in this version", rows[other])                  # a surface whose file is there is `not planned`, not missing
            self.assertIn("not planned", rows[other])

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


class UnmeasuredTokens(unittest.TestCase):                                       # g125: tokens nobody logged are not 0
    def cost(self, run):
        return (run / "report.md").read_text(encoding="utf-8").split("## Cost")[1].split("## Policy")[0]

    def test_a_run_whose_stages_carry_no_tokens_says_unmeasured(self):
        root = make_project(self, {})
        rid = state.new_run(root, "standard")
        run = root / ".deep-qa" / "runs" / rid
        guard(root, rid, "model.stage", "--model", "demo-model", "--usd", "0.5")      # a stage that reported no tokens
        build(root, rid)
        cost = self.cost(run)
        self.assertIn("- Tokens: unmeasured", cost)
        self.assertNotIn("Tokens: 0", cost)
        self.assertIn("USD 0.50", cost)                                              # the rest of the cost section is as before

    def test_a_run_with_tokens_shows_the_number(self):
        root, rid, run = make_run(self)                                              # one stage carries 1000
        build(root, rid)
        self.assertIn("- Tokens: 1000", self.cost(run))

    def test_the_russian_report_says_so_too(self):
        root = make_project(self, {})
        rid = state.new_run(root, "standard")
        run = root / ".deep-qa" / "runs" / rid
        build(root, rid, lang="ru")
        cost = (run / "report.md").read_text(encoding="utf-8").split("## " + HEADINGS["ru"]["cost"])[1].split("## " + HEADINGS["ru"]["policy"])[0]
        self.assertIn("Токены: не измерено", cost)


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


class Machines(unittest.TestCase):
    """Plan 4 task 5: the rented machines of a run, from the ledger's `lease.created` and `lease.deleted` entries."""

    T0 = 1_790_000_000.0

    def lease_event(self, run, event, lease_id, eur, at, **detail):
        ledger.append(run / "ledger.jsonl", event, {"surface": "android", "eur": eur, "detail": {"lease": lease_id, "kind": "elastic-metal", **detail}},
                      clock=lambda: self.T0 + at)

    def test_report_lists_machines_and_flags_a_running_one(self):
        root, rid, run = make_run(self)
        self.lease_event(run, "lease.created", "lease-aaaa0001", 1.052, 0)
        self.lease_event(run, "lease.deleted", "lease-aaaa0001", 0.789, 42 * 60)
        self.lease_event(run, "lease.created", "lease-bbbb0002", 1.052, 60)
        text = render_run(root, rid, run)
        section = section_of(text, "Machines", "Cost")
        self.assertIn("| lease-aaaa0001 | elastic-metal | 42 min | 0.79 | deleted |", section)             # the actual cost, not the reservation
        self.assertIn("| lease-bbbb0002 | elastic-metal | RUNNING | 1.05 | RUNNING |", section)
        self.assertIn("lease.py sweep", section)
        self.assertIn("provider console", section)
        self.assertIn("EUR 1.84", text)                                                                     # 0.789 actual + 1.052 still reserved, no double count

    def test_without_leases_there_is_no_machines_section_and_nothing_changes(self):
        root, rid, run = make_run(self)
        text = render_run(root, rid, run)
        self.assertNotIn("## Machines", text)
        self.assertIn("EUR 0.00", text)

    def test_a_deleted_machine_raises_no_warning(self):
        root, rid, run = make_run(self)
        self.lease_event(run, "lease.created", "lease-aaaa0001", 1.0, 0)
        self.lease_event(run, "lease.deleted", "lease-aaaa0001", 0.3, 600)
        section = section_of(render_run(root, rid, run), "Machines", "Cost")
        self.assertNotIn("RUNNING", section)
        self.assertNotIn("sweep", section)

    def test_machine_text_from_the_ledger_is_flattened_and_escaped(self):
        root, rid, run = make_run(self)
        self.lease_event(run, "lease.created", "../x\nline | [evil](http://example.test)", 1.0, 0, kind="elastic\x1b[31m|metal")
        section = section_of(render_run(root, rid, run), "Machines", "Cost")
        self.assertIn("(unnamed", section)
        self.assertNotIn("[evil]", section)
        self.assertNotIn("\x1b", section)
        self.assertEqual(len([line for line in section.splitlines() if line.startswith("|")]), 3)           # header, rule, one row

    def test_russian_headings_for_the_machines(self):
        root, rid, run = make_run(self)
        self.lease_event(run, "lease.created", "lease-aaaa0001", 1.0, 0)
        text = render_run(root, rid, run, lang="ru")
        self.assertIn("## Машины", text)
        self.assertIn("РАБОТАЕТ", text)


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
    def test_the_script_runs_as_a_process_with_its_streams_and_exit_codes(self):       # S5: the process boundary of `report.py`, kept
        root, rid, run = make_run(self)
        done = rp_process(root, "build", "--run", rid)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sorted(json.loads(done.stdout)), ["junit", "report", "sarif"])
        self.assertTrue((run / "report.md").is_file())
        self.assertEqual(rp_process(root, "build", "--run", "../x").returncode, 2)
        self.assertEqual(rp_process(root, "--no-such-option").returncode, 2)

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


class MobileScanners(unittest.TestCase):
    """Plan 4 task 9: the scanners of the android surface."""

    def test_report_lists_maestro_under_dynamic_and_mobsfscan_under_static(self):
        notes = [ran("maestro"), ran("monkey"), ran("traffic"), ran("mobsfscan"), ran("mobsf"), ran("jadx")]
        root, rid, run = security_run(self, notes, surface="android")
        text = render_run(root, rid, run)
        static = section_of(text, "Static scanners", "Dynamic scanners")
        dynamic = section_of(text, "Dynamic scanners", "Findings")
        for name in ("mobsfscan", "mobsf", "jadx"):
            self.assertIn("| %s |" % name, static)
            self.assertNotIn("| %s |" % name, dynamic)
        for name in ("maestro", "monkey", "traffic"):
            self.assertIn("| %s | ran, exit 0 | 1 | 3 |" % name, dynamic)
            self.assertNotIn("| %s |" % name, static)
        self.assertEqual(report_module.DYNAMIC_SCANNERS[-3:], ("maestro", "monkey", "traffic"))

    def test_a_driver_that_did_not_start_shows_its_hint_in_the_language_of_the_report(self):
        note = failed("maestro", hint="driver-start", error="the Maestro driver did not start on the device (api 35)")
        root, rid, run = security_run(self, [note], surface="android")
        row = next(line for line in section_of(render_run(root, rid, run), "Dynamic scanners", "Findings").splitlines() if line.startswith("| maestro |"))
        self.assertIn("failed, exit 1: the Maestro driver did not start", row)
        self.assertIn("try an API 34 emulator: device.py up --api 34", row)
        russian = next(line for line in render_run(root, rid, run, "ru").splitlines() if line.startswith("| maestro |"))
        self.assertIn("попробуйте эмулятор API 34", russian)
        self.assertIn("device.py up --api 34", russian)
        for lang in ("en", "ru"):
            self.assertIn("hint_driver_start", report_module.HEADINGS[lang])
        other = failed("maestro", hint="something-else")                       # only the code the plugin writes is shown
        root, rid, run = security_run(self, [other], surface="android")
        row = next(line for line in section_of(render_run(root, rid, run), "Dynamic scanners", "Findings").splitlines() if line.startswith("| maestro |"))
        self.assertNotIn("emulator", row)

    def test_the_android_surface_is_not_a_check_when_its_only_scanner_failed(self):
        root, rid, run = security_run(self, [failed("maestro", hint="driver-start")], surface="android")
        row = row_of(render_run(root, rid, run), "android")
        self.assertIn("failed", row)
        self.assertIn("every scanner failed: maestro", row)


class McpCliTelegramScanners(unittest.TestCase):
    """Plan 5 task 2 (PF-34): the scanner note names of MCP, CLI and Telegram."""

    DYNAMIC = ("inspector", "conformance", "mcp-probe", "cli-run", "tui-test", "bats", "fuzz", "tg-seams", "tg-http", "tg-miniapp", "telethon", "tg-relay")
    STATIC = ("mcp-lint", "cli-discover", "tg-rules")

    def test_report_lists_inspector_under_dynamic_and_mcp_lint_under_static_in_both_languages(self):
        notes = [ran(name) for name in self.DYNAMIC + self.STATIC]
        root, rid, run = security_run(self, notes, surface="mcp")
        for lang, static_heading, dynamic_heading, findings_heading in (("en", "Static scanners", "Dynamic scanners", "Findings"),
                                                                        ("ru", report_module.HEADINGS["ru"]["scanners"], report_module.HEADINGS["ru"]["dynamic_scanners"],
                                                                         report_module.HEADINGS["ru"]["findings"])):
            text = render_run(root, rid, run, lang)
            static = section_of(text, static_heading, dynamic_heading)
            dynamic = section_of(text, dynamic_heading, findings_heading)
            for name in self.DYNAMIC:
                self.assertIn("| %s | " % name, dynamic, (lang, name))
                self.assertNotIn("| %s |" % name, static, (lang, name))
            for name in self.STATIC:
                self.assertIn("| %s | " % name, static, (lang, name))
                self.assertNotIn("| %s |" % name, dynamic, (lang, name))

    def test_the_scanner_names_are_the_fixed_ones_and_the_mobile_tail_is_unchanged(self):
        self.assertEqual(set(self.DYNAMIC) - set(report_module.DYNAMIC_SCANNERS), set())
        self.assertEqual(set(self.STATIC) & set(report_module.DYNAMIC_SCANNERS), set())
        self.assertEqual(report_module.DYNAMIC_SCANNERS[-3:], ("maestro", "monkey", "traffic"))
        self.assertEqual(len(set(report_module.DYNAMIC_SCANNERS)), len(report_module.DYNAMIC_SCANNERS))

    def test_a_failed_inspector_run_is_no_check_of_the_mcp_surface(self):
        root, rid, run = security_run(self, [failed("inspector")], surface="mcp")
        self.assertIn("every scanner failed: inspector", row_of(render_run(root, rid, run), "mcp"))


class Version(unittest.TestCase):
    def test_tool_version_matches_the_manifest(self):
        self.assertEqual(TOOL_VERSION, json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())["version"])


if __name__ == "__main__":
    unittest.main()
