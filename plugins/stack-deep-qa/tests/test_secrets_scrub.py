"""Secrets of roles and targets hidden by value wherever text that a tool produced is written (plan 3 task 5).

Demo values only: nothing here is a real credential, and nothing reads the process environment of this machine."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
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
import ledger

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

    def test_a_role_username_is_not_hidden_by_value_and_its_secret_is_(self):                  # the masking lane: `values_of` delegates, so the guard's rule holds here
        scope = type("DemoScope", (), {"roles": ({"name": "operator", "username": "${DQ_DEMO_USER}", "secret": "${DQ_DEMO_SECRET}"},), "targets": ()})()
        environ = {"DQ_DEMO_USER": "operator-demo", "DQ_DEMO_SECRET": "s3cr3t-demo-value"}
        values = secrets_scrub.values_of(scope, environ)
        self.assertTrue(masking.value_forms("s3cr3t-demo-value") <= values)
        self.assertFalse(masking.value_forms("operator-demo") & values)
        self.assertEqual(masking.mask_values('{"role": "operator-demo", "x": "s3cr3t-demo-value"}', values), '{"role": "operator-demo", "x": "***"}')
        scope = type("DemoScope", (), {"roles": ({"name": "operator", "password": "${DQ_DEMO_USER}"},), "targets": ()})()
        self.assertTrue(masking.value_forms("operator-demo") <= secrets_scrub.values_of(scope, environ))        # a field named password keeps hiding it

    def test_the_json_escaped_form_of_a_value_is_collected_where_it_differs(self):
        odd = 'pa"ss\\word/x'
        scope = self.scope()
        values = masking.secret_values(scope, {**ENV, "DQ_DEMO_PASSWORD": odd})
        self.assertIn(odd, values)
        self.assertIn(json.dumps(odd)[1:-1], values)
        self.assertNotEqual(json.dumps(odd)[1:-1], odd)
        text = json.dumps({"detail": "you sent " + odd})
        self.assertNotIn("word", masking.mask_values(text, values).replace("***", ""))

    def test_hide_adds_one_value_to_every_writer_for_the_length_of_a_block(self):       # plan 4 task 12, fix round 2
        key = "0123456789abcdef" * 4
        root = project(self)
        out = root / "raw"
        out.mkdir()
        (out / "a.txt").write_text("key=%s\n" % key)
        with secrets_scrub.active(root):
            with secrets_scrub.hide(key):
                self.assertEqual(secrets_scrub.scrub("a %s b" % key), "a *** b")
                self.assertEqual(secrets_scrub.scrub_values("a %s b" % key), "a *** b")
                self.assertEqual(secrets_scrub.scrub_json({"k": [key], key: 1}), {"k": ["***"], "***": 1})
                self.assertTrue(secrets_scrub.holds_value("a %s" % key))
                self.assertEqual(secrets_scrub.scrub("a %s" % key, root), "a ***")                   # an explicit project, as `scrub_dir` asks
                with secrets_scrub.active(None):                                                   # a nested block, as the importers open
                    self.assertEqual(secrets_scrub.scrub(key), "***")
                with secrets_scrub.hide(DEMO_PASS):                                                # nested hides both
                    self.assertEqual(secrets_scrub.scrub("%s %s" % (key, DEMO_PASS)), "*** ***")
                self.assertEqual(secrets_scrub.scrub(DEMO_PASS), "***")                           # the role's own value stays hidden by the scope
                report = secrets_scrub.scrub_tree(out)
                self.assertEqual(report.scrubbed, ["a.txt"])
                self.assertNotIn(key, (out / "a.txt").read_text())
            self.assertEqual(secrets_scrub.scrub("a %s b" % key), "a %s b" % key)                   # and nothing is left when the block ends
            with self.assertRaises(RuntimeError):                                                   # on every exit
                with secrets_scrub.hide(key):
                    raise RuntimeError("x")
            self.assertEqual(secrets_scrub.scrub(key), key)
            with secrets_scrub.hide("short"):                                                       # under the minimum length it hides nothing
                self.assertEqual(secrets_scrub.scrub("short"), "short")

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

    def test_scrubbing_without_a_project_raises_instead_of_masking_by_shape_alone(self):
        for call in (lambda: secrets_scrub.scrub("Authorization: Bearer abc123xyz"),
                     lambda: secrets_scrub.scrub_values("text"), lambda: secrets_scrub.scrub_json({"a": "b"}),
                     lambda: secrets_scrub.holds_value("text"), lambda: secrets_scrub.scrub_tree(PLUGIN, None),
                     lambda: secrets_scrub.file_holds_value(PLUGIN / "README.md")):
            with self.assertRaises(secrets_scrub.NoProject):
                call()
        self.assertTrue(issubclass(secrets_scrub.NoProject, ValueError))              # the CLIs report it as a usage error
        with self.assertRaises(secrets_scrub.NoProject):
            with secrets_scrub.active(None):                                           # nothing to inherit
                pass

    def test_an_explicit_root_with_no_scope_masks_by_shape_alone(self):
        empty = make_project(self, {})
        self.assertNotIn("abc123xyz", secrets_scrub.scrub("Authorization: Bearer abc123xyz", empty))
        self.assertEqual(secrets_scrub.scrub("plain words", empty), "plain words")
        self.assertEqual(secrets_scrub.scrub_values("a %s b" % DEMO_PASS, empty), "a %s b" % DEMO_PASS)    # no roles, no values

    def test_active_none_keeps_the_values_of_the_enclosing_block(self):
        root = project(self)
        with secrets_scrub.active(root):
            with secrets_scrub.active(None):
                self.assertEqual(secrets_scrub.scrub_values("x %s y" % DEMO_PASS), "x *** y")
            self.assertEqual(secrets_scrub.scrub_values("x %s y" % DEMO_PASS), "x *** y")
        with self.assertRaises(secrets_scrub.NoProject):
            secrets_scrub.scrub_values("x")                                            # the block is closed again

    def test_a_writer_outside_a_block_and_outside_the_run_layout_refuses_to_scrub(self):
        """Every public writer of tool text: with no project to name it raises NoProject, it never falls back to shape-only."""
        loose = make_project(self, {})                              # not <root>/.deep-qa/runs/<id>
        run = loose / "run"
        (run / "api/cats").mkdir(parents=True)
        (run / "evidence/security/opengrep").mkdir(parents=True)
        (run / "evidence/security/opengrep/opengrep.sarif").write_text("{}")
        (loose / "raw").mkdir()
        (loose / "raw/opengrep.sarif").write_text(json.dumps({"runs": [{"results": [{"message": {"text": "x"}}]}]}))
        (run / "web/project/results").mkdir(parents=True)
        (run / "web/project/results/a-1.json").write_text("{}")
        raw = {"title": "t", "surface": "api", "kind": "bug", "severity": "high", "confidence": "high", "oracle": "http-5xx",
               "oracle_level": 1, "route": "GET /a", "signature": "s", "reproductions": {"passed": 2, "attempts": 2}}
        for name, call in (
                ("api_results.candidates", lambda: api_results.candidates("cats", run / "api/cats", run_dir=run)),
                ("pw_results.candidates", lambda: pw_results.candidates([run / "web/project/results/a-1.json"],
                                                                        run_dir=run, flow="a")),
                ("static_import.candidates", lambda: static_import.candidates(run)),
                ("findings.normalize", lambda: findings.normalize(raw)),
                ("findings.from_candidate", lambda: findings.from_candidate(raw, confidence="low", oracle_level=1,
                                                                            reproductions=1)),
                ("static_scan.scrub_dir", lambda: static_scan.scrub_dir("opengrep", loose / "raw", loose / "dest"))):
            with self.subTest(name):
                with self.assertRaises(secrets_scrub.NoProject):
                    call()

    def test_a_writer_on_a_loose_run_folder_inside_a_cli_block_still_scrubs(self):
        root = project(self)
        run = make_project(self, {}) / "run"                         # a run folder that is not in the standard layout
        (run / "api/cats").mkdir(parents=True)
        cats = json.loads((FIX / "cats/live/TestError.json").read_text())
        cats["response"]["jsonBody"] = {"error": "Invalid token: " + DEMO_TOKEN}
        (run / "api/cats/TestError.json").write_text(json.dumps(cats))
        with secrets_scrub.active(root):                              # what `main` of the CLI does
            out = api_results.candidates("cats", run / "api/cats", run_dir=run)
        self.assertTrue(out["candidates"])
        self.assertNotIn(DEMO_TOKEN, json.dumps(out))
        evidence = [p.read_text() for p in (run / "evidence").rglob("*.json")]
        self.assertTrue(evidence)
        self.assertTrue(all(DEMO_TOKEN not in text for text in evidence))
        self.assertTrue(any("***" in text for text in evidence))

    def test_scrub_json_masks_a_known_number_nested_in_a_list_inside_a_dict_and_keeps_other_numbers(self):
        code = "482913"
        with secrets_scrub.active(project(self)):
            with secrets_scrub.hide(code):
                out = secrets_scrub.scrub_json({"steps": [{"codes": [482913, 7, 1.5], "n": 12}], "ok": True, "none": None})
        self.assertEqual(out, {"steps": [{"codes": ["***", 7, 1.5], "n": 12}], "ok": True, "none": None})
        self.assertEqual(json.loads(json.dumps(out)), out)                                           # still JSON

    def test_deep_masking_is_one_function_in_the_guard(self):
        values = masking.value_forms(DEMO_PASS)
        node = {"a": ["x " + DEMO_PASS, {DEMO_PASS: 3}], "b": 1, "c": None}
        self.assertEqual(masking.mask_values_deep(node, values), {"a": ["x ***", {"***": 3}], "b": 1, "c": None})
        self.assertEqual(secrets_scrub.scrub_json(node, project(self)), masking.mask_values_deep(node, masking.secret_values(self.scope(), ENV)))
        self.assertIs(masking.mask_values_deep(node, ()), node)


class Everywhere(unittest.TestCase):
    """Review Focus 2: a value the target echoes back reaches no candidate, evidence file, ledger line or report."""

    def guard_main(self, *args):
        """The guard's own `main` on this project, its JSON output captured (a test run ends with a clean stdout)."""
        with contextlib.redirect_stdout(io.StringIO()):
            return qa_guard.main(["--root", str(self.root), *args])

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
        self.scrub_everywhere(self.echoed())

    def test_ownership_token_is_scrubbed_everywhere(self):                 # plan 4 task 1 (A4): the same paths, with the target's token echoed
        self.scrub_everywhere("The ownership file answered %s twice: %s" % (DEMO_OWNER, DEMO_OWNER))

    def scrub_everywhere(self, echoed):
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
        with secrets_scrub.active(self.root):
            stored = findings.from_candidate(api["candidates"][0], confidence="low", oracle_level=1, reproductions=2)
        findings.add(self.run_dir, {**stored, "actual": echoed})
        # the ledger: a note the agent wrote
        self.guard_main("ledger", "append", "--run", self.rid, "--event", "note", "--detail", json.dumps({"saw": echoed}))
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
        with secrets_scrub.active(self.root):
            raw = {**findings.normalize({"title": "t", "surface": "api", "kind": "bug", "severity": "high",
                                         "confidence": "high", "oracle": "http-5xx", "oracle_level": 1, "route": "GET /a",
                                         "signature": "s", "reproductions": {"passed": 2, "attempts": 2}})}
        raw["actual"] = "stored before the scrub: " + DEMO_TOKEN
        (self.run_dir / "findings.jsonl").write_text(json.dumps(raw) + "\n")
        report.build(self.root, self.rid)
        for name in ("report.md", "findings.sarif", "junit/deep-qa.xml"):
            self.assertNotIn(DEMO_TOKEN, (self.run_dir / name).read_text(), name)

    def test_the_ledger_hides_a_value_in_every_field_the_guard_writes(self):
        self.guard_main("ledger", "append", "--run", self.rid, "--event", "note",
                        "--detail", json.dumps({"deep": {"list": ["x " + DEMO_PASS]}}))
        text = (self.run_dir / "ledger.jsonl").read_text()
        self.assertNotIn(DEMO_PASS, text)
        self.assertIn("***", text)
        self.assertEqual(self.guard_main("ledger", "verify", "--run", self.rid), 0)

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


class Warnings(unittest.TestCase):
    """Plan 4 task 1 (A2): a scope that cannot hide its values says so once, by name and never by value."""

    def setUp(self):
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def values(self, root, environ):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            found = secrets_scrub.values_for(root, environ)
            again = secrets_scrub.values_for(root, environ)
        self.assertEqual(found, again)
        return found, stderr.getvalue()

    def test_values_for_warns_once_on_an_unreadable_scope(self):
        root = make_project(self, {".deep-qa/scope.yml": "version: 7\n"})
        found, text = self.values(root, {})
        self.assertEqual(found, frozenset())                                  # the empty set is still returned
        self.assertEqual(len(text.splitlines()), 1, text)                     # two calls, one line
        self.assertIn("cannot be parsed", text)
        root = make_project(self, {".deep-qa/scope.yml": "x" * (secrets_scrub.MAX_SCOPE_BYTES + 1)})
        found, text = self.values(root, {})
        self.assertEqual((found, len(text.splitlines())), (frozenset(), 1))
        self.assertIn("larger than", text)

    def test_an_unreadable_scope_file_is_a_warning_and_a_missing_one_is_not(self):
        root = make_project(self, {})
        self.assertEqual(self.values(root, {}), (frozenset(), ""))               # no scope: nothing to hide, nothing to say
        scope = root / ".deep-qa/scope.yml"
        scope.parent.mkdir()
        scope.mkdir()                                                          # a folder where the file should be: OSError, not "missing"
        found, text = self.values(root, {})
        self.assertEqual((found, len(text.splitlines())), (frozenset(), 1))
        self.assertIn("cannot be read", text)

    def test_an_unset_variable_of_a_role_is_named_once_and_the_set_ones_are_still_hidden(self):
        root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        found, text = self.values(root, {"DQ_DEMO_TOKEN": DEMO_TOKEN})
        self.assertIn(DEMO_TOKEN, found)
        self.assertEqual(len(text.splitlines()), 1, text)
        self.assertIn("${DQ_DEMO_PASSWORD}", text)
        self.assertNotIn("DQ_DEMO_TOKEN", text)
        self.assertNotIn(DEMO_TOKEN, text)
        found, text = self.values(make_project(self, {".deep-qa/scope.yml": SCOPE}), ENV)
        self.assertEqual(text, "")                                             # every variable set: silent


    def test_the_unset_note_has_a_switch_and_the_other_warnings_have_none(self):        # plan 6 task 11 (A3-T5): `remote.py` turns the note off
        root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        with secrets_scrub.unset_note(False):
            found, text = self.values(root, {"DQ_DEMO_TOKEN": DEMO_TOKEN})
        self.assertIn(DEMO_TOKEN, found)                                         # the values that are set are still hidden
        self.assertEqual(text, "")
        secrets_scrub.clear_cache()
        with mock.patch.dict(os.environ, {secrets_scrub.UNSET_NOTE_ENV: "0"}):
            self.assertEqual(self.values(root, {"DQ_DEMO_TOKEN": DEMO_TOKEN})[1], "")
        secrets_scrub.clear_cache()
        with mock.patch.dict(os.environ, {secrets_scrub.UNSET_NOTE_ENV: "1"}):
            self.assertIn("${DQ_DEMO_PASSWORD}", self.values(root, {"DQ_DEMO_TOKEN": DEMO_TOKEN})[1])
        secrets_scrub.clear_cache()
        with secrets_scrub.unset_note(False):
            broken = make_project(self, {".deep-qa/scope.yml": "version: 7\n"})
            self.assertIn("cannot be parsed", self.values(broken, {})[1])          # an unreadable scope is still said

    def test_the_unset_note_leaves_out_the_token_field_of_a_role_that_logs_in_at_run_time(self):       # the token of `api_cmd.py login` does not exist until the login stores it
        scope = "version: 1\nproject: demo-shop\ncapability_level: L0\nlease_budget_eur: 0\ntargets:\n  - id: local\n    kind: host\n    match: localhost\n    env: local\n    classes: [observe]\n    rate: {rps: 5, burst: 10}\nroles:\n  - name: shopper\n    username: ${DQ_DEMO_USER}\n    token: ${DQ_DEMO_TOKEN}\n"
        root = make_project(self, {".deep-qa/scope.yml": scope})
        found, text = self.values(root, {"DQ_DEMO_USER": "operator-demo"})
        self.assertEqual(text, "")                                                                      # the token field is unset on purpose: nothing to hide, nothing to say
        self.assertEqual(found, frozenset())                                                            # (a username is no value to hide either)
        secrets_scrub.clear_cache()
        found, text = self.values(root, {})
        self.assertIn("${DQ_DEMO_USER}", text)
        self.assertNotIn("DQ_DEMO_TOKEN", text)
        secrets_scrub.clear_cache()
        owned = scope.replace("    rate: {rps: 5, burst: 10}\n", "    rate: {rps: 5, burst: 10}\n    ownership:\n      method: well-known\n      token: ${DQ_DEMO_OWNER}\n")
        found, text = self.values(make_project(self, {".deep-qa/scope.yml": owned}), {"DQ_DEMO_USER": "operator-demo"})
        self.assertIn("${DQ_DEMO_OWNER}", text)                                                         # an ownership token that is unset is still named
        self.assertNotIn("DQ_DEMO_TOKEN", text)
        secrets_scrub.clear_cache()
        secret = scope.replace("    token: ${DQ_DEMO_TOKEN}\n", "    secret: ${DQ_DEMO_SECRET}\n")
        found, text = self.values(make_project(self, {".deep-qa/scope.yml": secret}), {"DQ_DEMO_USER": "operator-demo"})
        self.assertIn("${DQ_DEMO_SECRET}", text)                                                        # a field of any other name is still named


class StructuredScrub(unittest.TestCase):
    """`scrub(..., structured=True)` and `scrub_document`: JSON stays JSON after a scrub (gaps 80 and 81 of the second pilot run)."""

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def test_a_known_value_is_masked_first_and_the_shape_pass_is_the_structured_one(self):
        text = json.dumps({"token_budget": 12000, "note": "pw is %s ok" % DEMO_PASS, "api_key": "k-demo-1234", "route": "GET /session:"}, indent=2)
        out = secrets_scrub.scrub(text, self.root, structured=True)
        self.assertNotIn(DEMO_PASS, out)
        self.assertEqual(json.loads(out), {"token_budget": 12000, "note": "pw is *** ok", "api_key": "***", "route": "GET /session:"})

    def test_scrub_document_walks_the_parsed_value(self):
        document = {"token_budget": 12000, "ok": True, "none": None, "routes": ["GET /session:", "GET /auth:"], "pw": DEMO_PASS, "msg": "x %s y" % DEMO_TOKEN,
                    "api_key": "demo-key-1234", "deep": {"secret": "s3cr3tvalue", "list": [1, 2, {"password": "pw123456"}]}}
        out = secrets_scrub.scrub_document(document, self.root)
        parsed = json.loads(out)
        self.assertEqual(parsed, {"token_budget": 12000, "ok": True, "none": None, "routes": ["GET /session:", "GET /auth:"], "pw": "***", "msg": "x *** y", "api_key": "***",
                                  "deep": {"secret": "***", "list": [1, 2, {"password": "***"}]}})
        self.assertEqual(out, json.dumps(parsed, indent=2))
        self.assertNotIn(DEMO_PASS, out)
        self.assertNotIn(DEMO_TOKEN, out)


class ScrubDirEnviron(unittest.TestCase):
    def test_scrub_dir_keeps_the_callers_environ(self):                      # plan 4 task 1 (A4)
        root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)
        self.assertNotIn("DQ_DEMO_PASSWORD", os.environ)
        raw = root / "raw"
        raw.mkdir()
        sarif = {"runs": [{"tool": {"driver": {"name": "demo"}}, "results": [{
            "ruleId": "demo-rule", "message": {"text": "found " + DEMO_PASS},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": "src/a.py"}, "region": {"startLine": 3}}}]}]}]}
        (raw / "opengrep.sarif").write_text(json.dumps(sarif))
        dest = root / "clean"
        kept, _skipped = static_scan.scrub_dir("opengrep", raw, dest, root, ENV)
        self.assertEqual(kept, 1)
        text = (dest / "opengrep.sarif").read_text()
        self.assertNotIn(DEMO_PASS, text)
        self.assertIn("***", text)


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

    def _launch(self, runner):
        run = api_cmd._Run(self.root, mock.Mock(run=self.rid, dry_run=False), "cats", self.run_dir / "api/cats/1", {}, 10.0)
        run.folder.mkdir(parents=True)
        out = mock.Mock()
        with mock.patch.object(api_cmd, "RUNNER", runner), mock.patch("sys.stdout", out), \
                mock.patch("sys.stderr", mock.Mock()) as err:
            code = api_cmd._launch(run, [], [], lambda mounts: ["guard"])
        printed = "".join(call.args[0] for call in out.write.call_args_list)
        return code, json.loads(printed), run, "".join(call.args[0] for call in err.write.call_args_list)

    def test_a_removal_inside_an_api_run_is_listed_noted_and_the_file_is_gone(self):      # fix round 1, item 4
        def runner(argv, **_kw):
            run_folder = self.run_dir / "api/cats/1"
            (run_folder / "big.log").write_text("y" * 150 + DEMO_TOKEN)                  # over the patched limit
            (run_folder / "shot.bin").write_bytes(b"\xff\xfe" + DEMO_TOKEN.encode())       # binary: cannot be rewritten
            (run_folder / "TestError.json").write_text('{"b": "%s"}' % DEMO_TOKEN)
            return 0, "", ""
        with mock.patch.object(secrets_scrub, "MAX_SCRUB_BYTES", 100):
            code, printed, run, _err = self._launch(runner)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in run.folder.iterdir()), ["TestError.json", "run.log"])
        self.assertEqual(sorted(item["file"] for item in printed["removed"]), ["big.log", "shot.bin"])
        self.assertEqual(printed["scrubbed"], 1)
        notes = [e for e in ledger.read(self.run_dir / "ledger.jsonl") if e["event"] == "note" and e["detail"].get("scrub")]
        self.assertEqual(len(notes), 1)
        self.assertEqual(sorted(item["file"] for item in notes[0]["detail"]["removed"]), ["big.log", "shot.bin"])
        self.assertEqual(notes[0]["surface"], "api")
        self.assertNotIn(DEMO_TOKEN, (self.run_dir / "ledger.jsonl").read_text())

    def test_a_file_that_can_be_neither_rewritten_nor_removed_makes_the_run_exit_5(self):
        def runner(argv, **_kw):
            (self.run_dir / "api/cats/1/TestError.json").write_text('{"b": "%s"}' % DEMO_TOKEN)
            return 0, "", ""
        with mock.patch.object(secrets_scrub, "_write_atomic", side_effect=OSError("read-only")), \
                mock.patch.object(secrets_scrub, "remove", return_value=("failed", "could not be rewritten")):
            code, printed, _run, err = self._launch(runner)
        self.assertEqual(code, 5)
        self.assertEqual(printed["failed"], ["TestError.json"])
        self.assertIn("could not be cleaned", err)
        notes = [e for e in ledger.read(self.run_dir / "ledger.jsonl") if e["event"] == "note" and e["detail"].get("scrub")]
        self.assertEqual(notes[0]["detail"]["failed"], ["TestError.json"])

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

    def test_only_a_credential_parameter_becomes_the_token_reference(self):          # fix round 1, item 6
        for name in ("token", "access_token", "id_token", "refresh_token", "api_key", "apikey", "auth", "jwt", "API_KEY", "Token"):
            cand = self.candidate("?%s=some-demo-value&page=2" % name)
            self.assertEqual(cand["location"]["uri"],
                             "http://shop.example.test:8080/api/Products?%s={{token}}&page=2" % name, name)
        for name in ("sort_key", "author", "keyword", "session_sort"):
            cand = self.candidate("?%s=price&page=2" % name)
            self.assertEqual(cand["location"]["uri"], "http://shop.example.test:8080/api/Products?%s=***&page=2" % name, name)
            self.assertNotIn("{{token}}", cand["location"]["uri"])
            with self.assertRaises(ValueError):                                   # a masked value is never sent, nor a token in its place
                api_results.replay(dict(cand, oracle="ignored-auth"), run_dir=self.run_dir)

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

    def test_two_calls_for_one_flow_share_one_total(self):                          # fix round 1, item 1
        for name in ("a.png", "b.png", "c.png"):
            (self.shots / name).write_bytes(b"x" * 60)
        with mock.patch.object(pw_results, "MAX_EVIDENCE_BYTES", 130):
            first = self.candidates(["a.png", "b.png"])
            self.assertEqual((first["skipped"], self.copied()), (0, ["a.png", "b.png"]))
            again = self.candidates(["a.png", "b.png"])                              # the same report: the same files, replaced
            self.assertEqual((again["skipped"], self.copied()), (0, ["a.png", "b.png"]))
            doc = json.loads((self.run_dir / "web/project/results/a-1.json").read_text())
            result = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]
            result["errors"][0]["message"] += "\nReceived: hidden"                  # a new signature is a new folder
            result["attachments"] = [{"name": "c.png", "contentType": "image/png", "path": str(self.shots / "c.png")}]
            (self.run_dir / "web/project/results/a-1.json").write_text(json.dumps(doc))
            later = pw_results.candidates([self.run_dir / "web/project/results/a-1.json"], run_dir=self.run_dir, flow="checkout")
        self.assertEqual(later["skipped"], 1)                                        # 120 kept + 60 would be 180
        self.assertEqual(self.copied(), ["a.png", "b.png"])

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


class TelegramTestSecrets(unittest.TestCase):
    """Plan 5, task 17 (CARRY5 C8): `values_for` also holds the Telegram test secrets that no role names: the `api_hash` and the bot token from the environment, and, from the registry that
    `tg_accounts.py` keeps, the content of the session and token files and the test phone numbers. Every value is built here, at run time."""

    HASH = "hash" + "value" + "-" + "qrstu" + "123"
    TOKEN_VALUE = "424242" + ":" + "demo" * 9
    SESSION = "sess" + "ion" + "-" + "string" + "-" + "abcdefghijklmnop"
    PHONE = "99966" + "2" + "4711"

    def setUp(self):
        self.root = make_project(self, {})
        self.addCleanup(secrets_scrub.clear_cache)
        secrets_scrub.clear_cache()
        self.registry = secrets_scrub.tg_registry_path(self.root)
        self.registry.parent.mkdir(parents=True)
        self.private = Path(tempfile.mkdtemp(prefix="deep-qa-tg-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.private), ignore_errors=True))
        self.session = self.private / "a.session"
        self.session.write_text(self.SESSION)

    def write_registry(self, phones=(), files=()):
        self.registry.write_text(json.dumps({"schema": "deep-qa/tg-secrets@1", "runs": {RUN: {"phones": list(phones), "files": [str(f) for f in files]}}}))

    def test_the_environment_values_and_their_forms_are_hidden_without_any_scope(self):
        env = {"TG_TEST_API_HASH": self.HASH, "TG_TEST_BOT_TOKEN": self.TOKEN_VALUE, "TG_TEST_API_ID": "1234567"}
        values = secrets_scrub.values_for(self.root, env)
        self.assertIn(self.HASH, values)
        self.assertIn(self.TOKEN_VALUE, values)
        self.assertIn(urllib.parse.quote(self.TOKEN_VALUE, safe=""), values)                        # the forms a target could echo
        self.assertNotIn("1234567", values)                                                          # the numeric id is no secret of this list
        with secrets_scrub.active(self.root, env):
            self.assertEqual(secrets_scrub.scrub("hash %s and token %s" % (self.HASH, self.TOKEN_VALUE)), "hash *** and token ***")
        self.assertEqual(secrets_scrub.values_for(self.root, {}), frozenset())                       # nothing set, nothing registered, no scope: nothing

    def test_the_registered_session_token_file_and_phone_numbers_are_hidden_and_follow_the_files(self):
        token_file = self.private / "bot.token"
        token_file.write_text(self.TOKEN_VALUE)
        self.write_registry(phones=[self.PHONE], files=[self.session, token_file])
        values = secrets_scrub.values_for(self.root, {})
        for value in (self.SESSION, self.TOKEN_VALUE, self.PHONE):
            self.assertIn(value, values)
        with secrets_scrub.active(self.root, {}):
            text = secrets_scrub.scrub("a %s b %s c %s d" % (self.SESSION, self.PHONE, base64.b64encode(self.SESSION.encode()).decode()))
        self.assertEqual(text, "a *** b *** c *** d")
        self.session.write_text("another" + "-" + "session" + "-" + "value")                          # the file changed: the cache is read again
        values = secrets_scrub.values_for(self.root, {})
        self.assertNotIn(self.SESSION, values)
        self.assertIn("another-session-value", values)
        self.session.unlink()                                                                         # a file that is gone hides nothing and breaks nothing
        self.assertNotIn("another-session-value", secrets_scrub.values_for(self.root, {}))
        self.write_registry(phones=[self.PHONE])
        self.assertIn(self.PHONE, secrets_scrub.values_for(self.root, {}))

    def test_a_bad_registry_adds_nothing_and_a_link_is_not_followed(self):
        for text in ("{not json", json.dumps({"schema": "other", "runs": {RUN: {"phones": [self.PHONE]}}}), json.dumps(["x"]), json.dumps({"schema": "deep-qa/tg-secrets@1", "runs": {RUN: "x"}}),
                     json.dumps({"schema": "deep-qa/tg-secrets@1", "runs": {RUN: {"phones": [1, None], "files": ["relative.txt", 5]}}})):
            self.registry.write_text(text)
            self.assertEqual(secrets_scrub.values_for(self.root, {}), frozenset(), text[:30])
        outside = self.private / "outside.txt"
        outside.write_text(self.SESSION)
        link = self.private / "link.session"
        os.symlink(str(outside), str(link))
        self.write_registry(files=[link])
        self.assertNotIn(self.SESSION, secrets_scrub.values_for(self.root, {}))                      # O_NOFOLLOW: a file that is a link is not read
        self.registry.write_text("x" * (secrets_scrub.TG_REGISTRY_BYTES + 1))
        self.assertEqual(secrets_scrub.values_for(self.root, {}), frozenset())

    def test_the_scope_values_and_the_telegram_values_are_both_there(self):
        (self.root / ".deep-qa").mkdir(exist_ok=True)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        self.write_registry(phones=[self.PHONE])
        values = secrets_scrub.values_for(self.root, dict(ENV, TG_TEST_API_HASH=self.HASH))
        for value in (DEMO_PASS, DEMO_TOKEN, DEMO_OWNER, self.HASH, self.PHONE):
            self.assertIn(value, values)
        self.assertEqual(secrets_scrub.scope_values(self.root, ENV) | secrets_scrub.tg_values(self.root, {"TG_TEST_API_HASH": self.HASH}), values)

    def test_a_value_that_is_a_secret_name_is_hidden_in_a_finding_too(self):
        env = {"TG_TEST_API_HASH": self.HASH}
        with mock.patch.dict(os.environ, env):
            secrets_scrub.clear_cache()
            with secrets_scrub.active(self.root):
                item = findings.normalize({"title": "t %s" % self.HASH, "surface": "telegram", "kind": "bug", "severity": "low", "confidence": "low", "oracle": "handler-exception", "route": "chat:x",
                                           "signature": "s %s" % self.HASH, "oracle_level": 1, "reproductions": {"passed": 1, "attempts": 1}})
        self.assertNotIn(self.HASH, json.dumps(item))


class ProductionShaped(unittest.TestCase):
    """`production_shaped`: the one test of `remote.py secrets` and `pilot_env.py`. Every input is built from fragments at run time, so no file of the tests holds a whole credential shape."""

    def values(self):
        return {
            "live Stripe key": "".join(("sk_", "live_", "A1b2C3d4E5f6G7h8I9j0K1l2")),
            "live Stripe key (restricted)": "".join(("rk_", "live_", "A1b2C3d4E5f6G7h8I9j0K1l2")),
            "Telegram bot token": "".join(("123456789", ":", "AAH", "x1y2z3" * 6)),
            "Telegram bot token (old prefix)": "".join(("98765432", ":", "BBg", "q9w8e7" * 6)),
            "GitHub token": "".join(("ghp", "_", "a1B2c3D4e5" * 4)),
            "AWS access key id": "".join(("AKIA", "ABCDEFGHIJKLMNOP")),
            "Slack token": "".join(("xoxb", "-", "1234567890-abcdefghij")),
            "Anthropic key": "".join(("sk-ant-", "api03-", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4")),
            "JWT": ".".join(("eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0", "dozjgNryP4J3jVmNHl0w5N")),
            "private key": "".join(("-----BEGIN ", "RSA ", "PRIVATE KEY-----")),
        }

    def test_every_live_credential_shape_is_production_shaped_and_named(self):
        for label, value in self.values().items():
            self.assertTrue(secrets_scrub.production_shaped(value), label)
            self.assertEqual(secrets_scrub.production_shape(value), label.split(" (")[0], label)
            self.assertTrue(secrets_scrub.production_shaped("prefix " + value + " suffix"), label)             # inside a longer value too
            self.assertNotIn(value, secrets_scrub.production_shape(value))                                    # the label never holds the value

    def test_test_mode_keys_placeholders_and_plain_values_are_not(self):
        for value in ("".join(("sk_", "test_", "A1b2C3d4E5f6G7h8I9j0K1l2")), "".join(("sk_", "live_", "x" * 24)), "".join(("sk_", "live_", "...")),
                      "a plain password", "", "12345:short", "https://shop.example.test/api", "20261218-101500-abcd", "0" * 64, 5, None):
            self.assertFalse(secrets_scrub.production_shaped(value), repr(value))

    def test_a_pgp_private_key_block_is_a_private_key_and_the_other_pgp_armor_is_not(self):                       # rr-codify C2
        begin = "-----BEGIN "
        for armor in ("PGP PRIVATE KEY BLOCK", "RSA PRIVATE KEY", "PRIVATE KEY", "OPENSSH PRIVATE KEY"):
            value = "".join((begin, armor, "-----"))
            self.assertEqual(secrets_scrub.production_shape(value), "private key", armor)
            self.assertEqual(secrets_scrub.production_shape("x\n" + value + "\nabc\n"), "private key", armor)
        for armor in ("PGP PUBLIC KEY BLOCK", "PGP MESSAGE", "PGP SIGNATURE", "CERTIFICATE", "PUBLIC KEY"):
            value = "".join((begin, armor, "-----"))
            self.assertIsNone(secrets_scrub.production_shape(value), armor)
            self.assertFalse(secrets_scrub.production_shaped(value), armor)


class RunStore(unittest.TestCase):
    """The token a login stored for a role (plan 6, B5) is a secret value like any other: hidden by value, in every form, in whatever a tool wrote."""
    STORED = "stored-bearer-value-7731"
    LATER = "stored-bearer-value-9942"                    # the same length as STORED

    def setUp(self):
        self.root = project(self)
        os.environ.pop("DQ_DEMO_TOKEN", None)              # the role's variable is not set: the run holds its token
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.folder = self.run_dir / "api/hurl/1"
        self.folder.mkdir(parents=True)

    def store(self, token):
        import common
        common.write_role_token(self.run_dir, "DQ_DEMO_TOKEN", token)

    def test_scrub_hides_the_stored_token_by_value_in_a_written_file(self):
        self.store(self.STORED)
        for n, text in enumerate((self.STORED, forms_of(self.STORED).pop(), "x %s y" % urllib.parse.quote(self.STORED, safe=""))):
            (self.folder / ("out%d.txt" % n)).write_text("seen: %s\n" % text)
        report = secrets_scrub.scrub_tree(self.folder, self.root)
        self.assertEqual(sorted(report.scrubbed), ["out0.txt", "out1.txt", "out2.txt"], report.to_json())
        for path in self.folder.iterdir():
            self.assertNotIn(self.STORED, path.read_text())
            self.assertIn("***", path.read_text())
        with secrets_scrub.active(self.root):
            self.assertEqual(secrets_scrub.scrub("a %s b" % self.STORED), "a *** b")
        for form in forms_of(self.STORED):
            self.assertIn(form, secrets_scrub.values_for(self.root))

    def test_a_replaced_store_is_read_again_even_when_the_size_and_the_time_are_the_same(self):
        self.store(self.STORED)
        self.assertIn(self.STORED, secrets_scrub.values_for(self.root))
        before = os.stat(str(self.run_dir / "secrets/role-tokens.env"))
        self.store(self.LATER)
        os.utime(str(self.run_dir / "secrets/role-tokens.env"), ns=(before.st_atime_ns, before.st_mtime_ns))     # same size, same time
        values = secrets_scrub.values_for(self.root)
        self.assertIn(self.LATER, values)
        self.assertNotIn(self.STORED, values)

    def test_a_missing_damaged_or_linked_store_adds_nothing_and_says_nothing(self):
        self.assertEqual(secrets_scrub.run_store_values(self.root), frozenset())
        folder = self.run_dir / "secrets"
        folder.mkdir(mode=0o700)
        (folder / "role-tokens.env").write_text("no equals sign\n=\nlower=case-name-value-1234\nDQ_X=\x00bad\n")
        self.assertEqual(secrets_scrub.run_store_values(self.root), frozenset())
        (folder / "role-tokens.env").unlink()
        outside = self.root / "outside.env"
        outside.write_text("DQ_DEMO_TOKEN=%s\n" % self.STORED)
        os.symlink(str(outside), str(folder / "role-tokens.env"))
        self.assertEqual(secrets_scrub.run_store_values(self.root), frozenset())                               # a link is not followed

    def test_the_scope_warning_about_an_unset_token_is_not_said_for_a_variable_the_run_stored(self):
        self.store(self.STORED)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            secrets_scrub.values_for(self.root)
        self.assertNotIn("DQ_DEMO_TOKEN", err.getvalue())


if __name__ == "__main__":
    unittest.main()
