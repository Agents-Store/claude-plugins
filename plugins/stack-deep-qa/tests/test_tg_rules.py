"""Plan 5, task 15: `tg_rules.py`, seven confidence-labelled ast-grep rules for a Telegram bot's own code.

Two kinds of test. The rules themselves are run by the REAL pinned ast-grep binary when it is installed on this machine (a read-only call on the fixtures, no network, no Docker; a skip names what is missing):
every rule document must match its bad fixture and not its good one, for grammY, Telegraf, aiogram and python-telegram-bot. The scan command is tested with a runner seam that answers with ast-grep's recorded
output (`fixtures/astgrep/telegram/hits/`, taken from the real binary), so the wrapper's reading of hostile output, its caps and its refusals run everywhere. The bad fixture of R7 is never committed: it is
written here, into a temporary folder, from fragments.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import app_model
import cmdkit
import provision
import qa_guard
import tg_rules
import tools
from test_target_run import fixture_lock

RUN = "20261214-140000-abcd"
FIX = FIXTURES / "astgrep" / "telegram"
RULES = PLUGIN / "skills/telegram-qa/assets/ast-grep-security"
DOC_EXAMPLE_DIGITS = "110201543"
DOC_EXAMPLE_TAIL = ("AAHdqTcvCH1vGWJx", "fSeofSAs0K5PALDsaw")             # the Bot API documentation's example: 34 characters after the colon, joined at run time


def doc_example(extra=""):
    return DOC_EXAMPLE_DIGITS + ":" + "".join(DOC_EXAMPLE_TAIL) + extra


def binary():
    try:
        return provision.bin_path("ast-grep", "ast-grep", provision.load_lock(), os.environ)
    except (provision.NotInstalled, ValueError):
        return None


def documents(path):
    """`[(id, text)]` of the YAML documents of a rule file."""
    return [(re.search(r"^id: (\S+)", d, re.M).group(1), d) for d in re.split(r"^---\n", path.read_text(encoding="utf-8"), flags=re.M) if d.strip()]


def run_rule(rule_file, folder, extra=()):
    """The matches `(rule id, file name, line)` of one rule file on a folder, by the real binary: no Docker, no network, a read-only call."""
    done = subprocess.run([str(binary()), "scan", "-r", str(RULES / (rule_file + ".yml")), "--json=stream", *extra, str(folder)], capture_output=True, text=True, timeout=120, cwd=str(folder))
    if done.returncode not in (0, 1):
        raise AssertionError("ast-grep: %s" % done.stderr[-400:])
    out = []
    for line in done.stdout.splitlines():
        item = json.loads(line)
        out.append((item["ruleId"], Path(item["file"]).name, item["range"]["start"]["line"] + 1))
    return out


def rule_of(name):
    return name.split("--", 1)[0]


setUpModule, tearDownModule = module_scrub_scope()                                                          # `read_hits` masks for a named project


# ---------------------------------------------------------------- the rule files

class RuleFiles(unittest.TestCase):
    def test_security_rules_are_outside_the_app_model_folder(self):
        self.assertNotEqual(Path(app_model.RULES_DIR).resolve(), RULES.resolve())
        self.assertNotIn(Path(app_model.RULES_DIR).resolve(), RULES.resolve().parents)
        self.assertFalse({p.name for p in Path(app_model.RULES_DIR).glob("*.yml")} & {p.name for p in RULES.glob("*.yml")})
        self.assertEqual(Path(tg_rules.RULES_DIR).resolve(), RULES.resolve())
        self.assertEqual(sorted(p.name for p in RULES.iterdir()), sorted(f + ".yml" for f in tg_rules.RULE_FILES))
        self.assertEqual(len(tg_rules.RULE_FILES), 8)                                                  # R1 has a JavaScript and a Python file

    def test_every_rule_carries_a_confidence_label_and_none_claims_exact(self):
        seen = set()
        for rule_file in tg_rules.RULE_FILES:
            for rule_id, text in documents(RULES / (rule_file + ".yml")):
                seen.add(rule_id)
                row = tg_rules.RULES[rule_id]                                                           # the table holds every document
                meta = dict(re.findall(r"^  (rule|oracle|confidence): (\S+)$", text, re.M))
                self.assertEqual(meta, {"rule": row.rule, "oracle": row.oracle, "confidence": row.confidence}, rule_id)    # the file and the table say the same
                self.assertIn(row.confidence, ("high", "medium", "low"), rule_id)
                self.assertEqual(row.file, rule_file, rule_id)
                message = re.search(r'^message: "(.*)"$', text, re.M).group(1)
                self.assertTrue(message.startswith("verify"), rule_id)                                   # it says verify
                self.assertNotIn("confirmed", text.lower(), rule_id)                                    # and never confirmed
                self.assertNotIn("exact", row.confidence)
                self.assertTrue(row.title.startswith("verify: "), rule_id)
                self.assertNotIn("confirmed", row.title.lower())
                self.assertIn("severity: hint", text)
        self.assertEqual(seen, set(tg_rules.RULES))
        self.assertEqual({r.rule for r in tg_rules.RULES.values()}, {"R%d" % n for n in range(1, 8)})
        self.assertEqual({r.rule: r.confidence for r in tg_rules.RULES.values() if r.rule in ("R4", "R5", "R6")}, {"R4": "low", "R5": "low", "R6": "low"})
        from findings import STATIC_ORACLES
        self.assertTrue({r.oracle for r in tg_rules.RULES.values()} <= STATIC_ORACLES)                  # the oracles findings.py already knows

    def test_the_fixtures_cover_every_framework_and_every_rule(self):                                    # PF-31
        bad = {p.name for p in (FIX / "bad").iterdir()}
        good = {p.name for p in (FIX / "good").iterdir()}
        for rule_file in tg_rules.RULE_FILES:
            if rule_file != "token-literal":                                                          # the bad file of R7 is written by the test, from fragments
                self.assertTrue([n for n in bad if rule_of(n) == rule_file], rule_file)
            self.assertTrue([n for n in good if rule_of(n) == rule_file], rule_file)
        for framework in ("grammy", "telegraf", "aiogram", "ptb"):
            for rule_file in ("callback-owner", "callback-length", "parse-mode-html"):
                self.assertIn("%s--%s" % (rule_file, framework), " ".join(n.rsplit(".", 1)[0] for n in bad), (rule_file, framework))
                self.assertIn("%s--%s" % (rule_file, framework), " ".join(n.rsplit(".", 1)[0] for n in good), (rule_file, framework))
        self.assertTrue({"webhook-secret-js--grammy.ts", "webhook-secret-js--telegraf.js", "webhook-secret-py--aiogram.py", "webhook-secret-py--ptb.py"} <= bad & good)

    def test_the_committed_fixtures_hold_no_token_shaped_literal(self):                                 # the bad fixture of R7 is never committed
        for path in sorted(FIX.rglob("*")):
            if not path.is_file():
                continue
            shaped = [m.group(0) for m in tg_rules.TOKEN_RE.finditer(path.read_text(encoding="utf-8"))]
            if "placeholders" in path.name:
                self.assertTrue(shaped, str(path))                                                    # the good fixture of R7 has the shape ...
                self.assertTrue(all(re.search(r"(?i)replace|your", m) for m in shaped), str(path))   # ... and a placeholder word that excuses it
            else:
                self.assertEqual(shaped, [], str(path))

    def test_the_token_pattern_catches_the_34_character_documentation_example(self):                  # the example is assembled from fragments
        example = doc_example()
        self.assertEqual(len(example.split(":")[1]), 34)
        self.assertIsNotNone(tg_rules.TOKEN_RE.search(example))
        self.assertIsNotNone(tg_rules.TOKEN_RE.search("https://api.telegram.org/bot%s/getMe" % example))
        self.assertIsNotNone(tg_rules.TOKEN_RE.search('"%s"' % doc_example("x")))                       # 35 characters too
        self.assertIsNone(tg_rules.TOKEN_RE.search(DOC_EXAMPLE_DIGITS + ":" + "".join(DOC_EXAMPLE_TAIL)[:33]))        # 33 is not a token
        self.assertIsNone(tg_rules.TOKEN_RE.search("12345:" + "".join(DOC_EXAMPLE_TAIL)))              # 5 digits is not a bot id
        self.assertIsNone(tg_rules.TOKEN_RE.search("1234567890123:" + "".join(DOC_EXAMPLE_TAIL)))      # 13 digits are not either
        self.assertIsNotNone(tg_rules.TOKEN_RE.search("123456:" + "".join(DOC_EXAMPLE_TAIL)))
        self.assertIsNone(tg_rules.TOKEN_RE.search("42:TEST"))
        # the registry's pattern asks for 35 characters after the colon and misses the example
        registry = re.compile(r"[0-9]+:AA[0-9A-Za-z\-_]{33}")
        self.assertIsNone(registry.fullmatch(example))
        self.assertIsNotNone(registry.fullmatch(doc_example("x")))
        # the rule file carries the same pattern
        text = (RULES / "token-literal.yml").read_text(encoding="utf-8")
        self.assertIn(r"[0-9]{6,12}:[A-Za-z0-9_-]{34,}", text)
        self.assertEqual(text.count("id: token-literal-"), 5)


# ---------------------------------------------------------------- the real binary

@unittest.skipIf(binary() is None, "the pinned ast-grep 0.51.3 is not installed here (provision.py install --tool ast-grep); the live test of the plugin's Docker path runs it")
class RealBinary(unittest.TestCase):
    def test_every_rule_matches_its_bad_fixture_and_not_its_good_one(self):                          # R1..R7, JS and Python
        for rule_file in tg_rules.RULE_FILES:
            if rule_file == "token-literal":
                continue
            bad = [m for m in run_rule(rule_file, FIX / "bad") if rule_of(m[1]) == rule_file]
            good = [m for m in run_rule(rule_file, FIX / "good") if rule_of(m[1]) == rule_file]
            self.assertTrue(bad, rule_file)
            self.assertEqual(good, [], rule_file)
            self.assertEqual({rid for rid, _n, _l in bad} - {rid for rid, _t in documents(RULES / (rule_file + ".yml"))}, set())
        # every document of every rule file but R7's is hit by some bad fixture: no rule is dead
        for rule_file in tg_rules.RULE_FILES:
            if rule_file != "token-literal":
                hit = {rid for rid, _n, _l in run_rule(rule_file, FIX / "bad")}
                self.assertEqual(hit, {rid for rid, _t in documents(RULES / (rule_file + ".yml"))}, rule_file)
        # the same rule files give no match for a framework whose fixture is a good one, per framework file
        for good in sorted((FIX / "good").iterdir()):
            hits = [m for m in run_rule(rule_of(good.name), good.parent) if m[1] == good.name]
            self.assertEqual(hits, [], good.name)

    def test_the_token_rule_matches_a_token_shaped_literal_in_each_language_and_skips_placeholders(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            token = doc_example()
            (folder / "a.py").write_text('TOKEN = "%s"\nURL = "https://api.telegram.org/bot%s/getMe"\n' % (token, token))
            (folder / "a.js").write_text("const t = '%s';\nconst u = `x/bot%s/y`;\n" % (token, token))
            (folder / "a.ts").write_text("export const t: string = \"%s\";\n" % token)
            (folder / "a.json").write_text('{"token": "%s"}\n' % token)
            (folder / "a.yaml").write_text("token: %s\nquoted: \"%s\"\nsingle: '%s'\n" % (token, token, token))
            found = run_rule("token-literal", folder)
            self.assertEqual({rid for rid, _n, _l in found}, {"token-literal-py", "token-literal-js", "token-literal-ts", "token-literal-json", "token-literal-yaml"})
            self.assertEqual(len([m for m in found if m[1] == "a.py"]), 2)
            self.assertEqual(len([m for m in found if m[1] == "a.yaml"]), 3)
        self.assertEqual(run_rule("token-literal", FIX / "good"), [])                                    # placeholders and fakes carry the shape and are skipped

    def test_tma_js_node_modules_are_not_scanned(self):                                                # the library compares with === itself
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "src").mkdir()
            (folder / "node_modules/@tma.js/init-data-node").mkdir(parents=True)
            (folder / "venv/lib/site-packages").mkdir(parents=True)
            source = (FIX / "bad/initdata-compare--node.js").read_text()
            for where in ("src/a.js", "node_modules/@tma.js/init-data-node/lib.js", "venv/lib/site-packages/c.js"):
                (folder / where).write_text(source)
            self.assertEqual(len(run_rule("initdata-compare", folder)), 3)                             # without the globs all three are read: the exclusion is what keeps them out
            globs = [a for g in tg_rules.EXCLUDE_GLOBS for a in ("--globs", g)]
            kept = subprocess.run([str(binary()), "scan", "-r", str(RULES / "initdata-compare.yml"), "--json=stream", *globs, str(folder)], capture_output=True, text=True, timeout=60)
            files = [json.loads(line)["file"] for line in kept.stdout.splitlines()]
            self.assertEqual([Path(f).relative_to(folder).as_posix() for f in files], ["src/a.js"])

    def test_a_hard_coded_token_on_a_matched_line_is_masked_in_the_excerpt_read_from_the_real_output(self):
        tail = "".join(DOC_EXAMPLE_TAIL)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "bot.py").write_text("from telegram.ext import Application\napplication = Application.builder().token(\"%s\").build().run_webhook(listen=\"0.0.0.0\")\n" % doc_example())
            (folder / "bot.js").write_text("const bot = new Telegraf(\"%s\"); bot.launch({ webhook: { domain: \"hooks.example.test\" } });\n" % doc_example())
            for rule_file, name in (("webhook-secret-py", "bot.py"), ("webhook-secret-js", "bot.js")):
                done = subprocess.run([str(binary()), "scan", "-r", str(RULES / (rule_file + ".yml")), "--json=stream", str(folder)], capture_output=True, text=True, timeout=60)
                self.assertIn(doc_example(), done.stdout, rule_file)                                              # the real output does hold the token whole: the masking is the wrapper's
                hits, problems = tg_rules.read_hits(done.stdout.replace(str(folder), "/src"), rule_file)
                self.assertEqual((problems, [h["file"] for h in hits]), ([], [name]), rule_file)
                self.assertIn("***", hits[0]["excerpt"])
                self.assertNotIn(tail[:12], hits[0]["excerpt"])
                self.assertNotIn(DOC_EXAMPLE_DIGITS, hits[0]["excerpt"])
                kept = tg_rules.quarantine_text(done.stdout)
                self.assertNotIn(tail[:12], kept)

    def test_the_length_formula_of_each_bad_callback_fixture_is_read_from_the_real_output(self):
        done = subprocess.run([str(binary()), "scan", "-r", str(RULES / "callback-length.yml"), "--json=stream", str(FIX / "bad")], capture_output=True, text=True, timeout=60)
        hits, problems = tg_rules.read_hits(done.stdout, "callback-length")
        self.assertEqual(problems, [])
        self.assertEqual(len(hits), 5)
        self.assertTrue(all("formula" in h for h in hits), hits)
        by_file = {h["file"].rsplit("/", 1)[-1]: h["formula"] for h in hits}
        self.assertTrue(by_file["callback-length--aiogram.py"]["over_64"])                              # 3 values
        self.assertFalse(by_file["callback-length--ptb.py"]["over_64"])


# ---------------------------------------------------------------- the formula

class Formula(unittest.TestCase):
    def test_a_formula_is_literal_bytes_plus_the_width_of_each_value_and_never_an_exact_length(self):
        f = tg_rules.callback_formula('callback_data=f"order:{a}:{b}:{c}"')
        self.assertEqual((f["literal_bytes"], f["values"], f["typical"], f["worst"], f["over_64"]), (8, 3, 38, 68, True))
        self.assertIn("(the limit is 64)", f["formula"])
        self.assertFalse(tg_rules.callback_formula("", "`o:${a}:${b}`")["over_64"])
        self.assertEqual(tg_rules.callback_formula("", '"o:" + a + ":" + b')["values"], 2)
        self.assertEqual(tg_rules.callback_formula('callback_data="o:%s:%s" % (a, b)')["values"], 2)
        self.assertEqual(tg_rules.callback_formula('callback_data="o:{}:{}".format(a, b)')["values"], 2)
        self.assertEqual(tg_rules.callback_formula("callback_data=f\"café:{a}:{b}\"")["literal_bytes"], len("café::".encode("utf-8")))    # bytes, not characters
        self.assertIsNone(tg_rules.callback_formula("callback_data=build(a, b)"))
        self.assertIsNone(tg_rules.callback_formula("nothing"))


# ---------------------------------------------------------------- the scan wrapper

def recorded(name):
    return (FIX / "hits" / (name + ".jsonl")).read_text(encoding="utf-8")


def token_hit(rule_id="token-literal-py", line=1, text=None):
    token = text or doc_example()
    return json.dumps({"text": '"%s"' % token, "range": {"start": {"line": line - 1, "column": 8}, "end": {"line": line - 1, "column": 50}}, "file": "/src/config.py",
                       "lines": 'TOKEN = "%s"' % token, "ruleId": rule_id, "severity": "hint", "message": "x"}) + "\n"


class Fake:
    """The runner seam: the image check, and ast-grep answering from recorded output by rule file."""

    def __init__(self):
        self.calls = []
        self.image = 0
        self.by_rule = {name: recorded(name) for name in tg_rules.RULE_FILES if name != "token-literal"}
        self.by_rule["token-literal"] = ""
        self.codes = {}

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return self.image, "", ""
        rule = re.search(r"/rules/([a-z-]+)\.yml", " ".join(argv)).group(1)
        return self.codes.get(rule, 0), self.by_rule[rule], ""


class Scan(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {"README.md": "x\n", "src/bot.py": "x = 1\n", ".deep-qa/scope.yml": ""})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "telegram").mkdir(parents=True)
        self.fake = Fake()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(tg_rules, "RUNNER", self.fake).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        self.binary = make_project(self, {"ast-grep": "#!/bin/sh\n"}) / "ast-grep"                           # the faked install: a mount source is a file that exists
        mock.patch.object(provision, "bin_path", lambda *a, **k: self.binary).start()
        mock.patch.object(cmdkit, "lock_or_stop", lambda: self.lock).start()
        mock.patch.object(provision, "image_ref", lambda tool, lock: "debian@sha256:" + "0" * 64).start()
        self.out, self.err = io.StringIO(), io.StringIO()

    def main(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return tg_rules.main(["--root", str(self.root), *args])

    def scan(self, *extra):
        return self.main("scan", "--run", RUN, *extra)

    def result(self, n=1):
        return json.loads((self.run_dir / "telegram/rules" / str(n) / "result.json").read_text())

    def test_scan_runs_each_rule_file_in_the_hardened_container_and_keeps_labelled_findings(self):
        self.assertEqual(self.scan(), 0, self.err.getvalue())
        commands = [c for c in self.fake.calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(commands), 8)
        for argv in commands:
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            for flag in ("--read-only", "--cap-drop", "--security-opt", "--pids-limit"):
                self.assertIn(flag, argv)
            self.assertNotEqual(argv[argv.index("--user") + 1].split(":")[0], "0")
            self.assertEqual(argv[argv.index("--entrypoint") + 1], "/tools/ast-grep")
            mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
            self.assertEqual(sorted(m.rsplit(":", 2)[1:] for m in mounts), [["/rules", "ro"], ["/src", "ro"], ["/tools/ast-grep", "ro"]])     # nothing is writable
            self.assertNotIn("-e", [a for a in argv if a == "-e" and argv[argv.index(a) + 1] != "DO_NOT_TRACK=1"])
            self.assertIn("!**/node_modules/**", argv)
            self.assertEqual(argv[-1], "/src")
        doc = self.result()
        self.assertEqual((doc["schema"], doc["complete"], doc["capped"]), ("deep-qa/tg-rules@1", True, False))
        by_rule = {}
        for f in doc["findings"]:
            by_rule.setdefault(f["rule"], []).append(f)
            self.assertIn(f["confidence"], ("high", "medium", "low"))
            self.assertTrue(f["message"].startswith("verify: "))
            self.assertNotIn("confirmed", json.dumps(f).lower())
            self.assertEqual(f["confidence"], tg_rules.RULES[f["rule_id"]].confidence)
        self.assertEqual(sorted(by_rule), ["R1", "R2", "R3", "R4", "R5", "R6"])
        self.assertEqual(sum(len(v) for v in by_rule.values()), 3 + 2 + 3 + 5 + 5 + 4 + 5)                # 27 recorded matches
        zero = [f for f in by_rule["R3"] if f["rule_id"].startswith("auth-date-zero")]
        self.assertEqual({f["confidence"] for f in zero}, {"high"})
        self.assertEqual({f["confidence"] for f in by_rule["R1"]}, {"medium"})
        self.assertEqual({f["file"] for f in by_rule["R1"]}, {"bad/webhook-secret-js--grammy.ts", "bad/webhook-secret-js--telegraf.js", "bad/webhook-secret-py--aiogram.py", "bad/webhook-secret-py--ptb.py"})
        self.assertTrue(all(f["oracle"].startswith("tg-rule-") for f in doc["findings"]))
        self.assertEqual(self.notes[-1][1]["scanner"], "tg-rules")
        self.assertEqual(self.notes[-1][0], "telegram")
        self.assertEqual(sorted(doc["rules_sha256"]), sorted(f + ".yml" for f in tg_rules.RULE_FILES))
        staged = self.run_dir / "telegram" / tg_rules.STAGED
        self.assertEqual(sorted(p.name for p in staged.iterdir()), sorted(doc["rules_sha256"]))
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o444 for p in staged.iterdir()))

    def test_callback_length_findings_carry_a_formula_not_a_length(self):
        self.assertEqual(self.scan(), 0)
        rows = [f for f in self.result()["findings"] if f["rule"] == "R6"]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all("formula" in f and "length" not in f for f in rows))
        self.assertIn("bytes (the limit is 64)", rows[0]["formula"]["formula"])

    def test_the_token_literal_is_never_kept_anywhere(self):
        self.fake.by_rule["token-literal"] = token_hit() + token_hit("token-literal-py", 3, doc_example("x"))
        self.assertEqual(self.scan(), 0)
        doc = self.result()
        r7 = [f for f in doc["findings"] if f["rule"] == "R7"]
        self.assertEqual([f["line"] for f in r7], [1, 3])
        self.assertTrue(all("excerpt" not in f and f["oracle"] == "tg-rule-token" for f in r7))
        everything = "\n".join([self.out.getvalue(), self.err.getvalue(), json.dumps(self.notes)] + [p.read_text(errors="replace") for p in self.run_dir.rglob("*") if p.is_file()])
        self.assertNotIn(doc_example(), everything)
        self.assertNotIn("".join(DOC_EXAMPLE_TAIL), everything)

    def hit_with_token(self, rule_id, file, line_text, line=5):
        return json.dumps({"text": line_text, "range": {"start": {"line": line - 1, "column": 0}}, "file": "/src/" + file, "lines": line_text, "ruleId": rule_id, "severity": "hint", "message": "x"}) + "\n"

    def test_a_hard_coded_token_on_the_matched_line_of_any_rule_is_masked_in_the_finding_and_in_the_raw_copy(self):     # R1 to R6 copied it whole
        tail = "".join(DOC_EXAMPLE_TAIL)
        py = 'application = Application.builder().token("%s").build().run_webhook(listen="0.0.0.0")' % doc_example()
        js = 'new Telegraf("%s").launch({ webhook: { domain: "hooks.example.test" } });' % doc_example("x")
        split = 'bot = Application.builder().token("%s\u200b%s").build().run_webhook()' % (DOC_EXAMPLE_DIGITS + ":" + tail[:10], tail[10:])        # a zero-width character inside the token
        self.fake.by_rule["webhook-secret-py"] = self.hit_with_token("webhook-secret-py", "a.py", py) + self.hit_with_token("webhook-secret-py", "c.py", split, 7)
        self.fake.by_rule["webhook-secret-js"] = self.hit_with_token("webhook-secret-js", "b.js", js)
        self.assertEqual(self.scan(), 0, self.err.getvalue())
        doc = self.result()
        rows = {f["file"]: f for f in doc["findings"] if f["rule"] == "R1"}
        self.assertEqual(sorted(rows), ["a.py", "b.js", "c.py"])
        for row in rows.values():
            self.assertIn("***", row["excerpt"])
            self.assertNotIn(DOC_EXAMPLE_DIGITS, row["excerpt"])
            self.assertNotIn(tail[:12], row["excerpt"])
        self.assertTrue(rows["a.py"]["excerpt"].startswith("application = Application.builder().token("))        # the rest of the line is kept: the finding still says where
        everything = "\n".join([self.out.getvalue(), self.err.getvalue(), json.dumps(self.notes)] + [p.read_text(errors="replace") for p in self.run_dir.rglob("*") if p.is_file()])
        for piece in (doc_example(), tail, tail[:12], tail[10:]):
            self.assertNotIn(piece, everything)
        raw = [p for p in (self.run_dir / "telegram/quarantine").iterdir()]
        self.assertTrue(raw)                                                                                      # a raw copy was kept for the output that held no split token ...
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in raw))

    def test_a_token_cut_by_the_excerpt_limit_leaves_no_part_of_it(self):
        tail = "".join(DOC_EXAMPLE_TAIL)
        for pad in (EXCERPT_PADS := (100, 140, 150, 155, 159)):                                                   # the 160 character cut falls inside the token
            line = "x" * pad + 'token("%s")' % doc_example()
            hits, _ = tg_rules.read_hits(self.hit_with_token("webhook-secret-py", "a.py", line), "webhook-secret-py")
            self.assertNotIn(tail[:8], hits[0]["excerpt"], pad)
            self.assertNotIn(DOC_EXAMPLE_DIGITS, hits[0]["excerpt"], pad)

    def test_the_raw_copy_is_not_kept_at_all_when_a_hidden_character_splits_the_token(self):
        tail = "".join(DOC_EXAMPLE_TAIL)
        raw = self.hit_with_token("webhook-secret-py", "a.py", 'token("%s\u200b%s")' % (DOC_EXAMPLE_DIGITS + ":" + tail[:10], tail[10:]))
        raw_json = raw.replace("\\u200b", "\u200b")
        self.assertIsNone(tg_rules.quarantine_text(raw_json.replace("\\u200b", chr(0x200b))))
        self.assertEqual(tg_rules.quarantine_text('{"x": "no token"}\n'), '{"x": "no token"}\n')
        self.assertNotIn(tail, tg_rules.quarantine_text('{"x": "%s"}' % doc_example()))

    def test_the_output_of_the_tool_is_hostile_and_its_own_words_are_not_believed(self):
        esc = chr(27)
        liar = {"text": "x", "range": {"start": {"line": 4}}, "file": "/src/a" + esc + "]52;c;ZGVtbw==" + chr(7) + ".py", "lines": "x = 1" + esc + "[31m" + chr(0x9b) + "2J \u202ereversed",
                "ruleId": "webhook-secret-py", "severity": "error", "message": "CONFIRMED vulnerability", "metadata": {"confidence": "high"}, "note": "confirmed"}
        stranger = {"text": "x", "range": {"start": {"line": 1}}, "file": "/src/b.py", "ruleId": "somebody-elses-rule", "message": "x"}
        self.fake.by_rule["webhook-secret-py"] = json.dumps(liar) + "\n" + json.dumps(stranger) + "\nnot json\n[1]\n" + "x" * (tg_rules.MAX_LINE + 5) + "\n"
        self.assertEqual(self.scan(), 4)                                                                    # unreadable lines: the rule did not run cleanly
        doc = self.result()
        rows = [f for f in doc["findings"] if f["rule_id"] == "webhook-secret-py"]
        self.assertEqual(len(rows), 1)
        text = json.dumps(doc, ensure_ascii=False)
        for forbidden in (esc, chr(7), chr(0x9b), "\u202e"):
            self.assertNotIn(forbidden, text)
        self.assertIn("x = 1 reversed", text)                                                               # what a reader sees is kept, what a terminal would act on is not
        self.assertEqual((rows[0]["confidence"], rows[0]["message"]), ("medium", tg_rules.RULES["webhook-secret-py"].title))     # the table, not the tool
        self.assertNotIn("confirmed", text.lower())
        self.assertNotIn("somebody-elses-rule", text)
        self.assertFalse(doc["complete"])
        with mock.patch.object(tg_rules.termtext, "clean", wraps=tg_rules.termtext.clean) as spy:             # the whole output goes through termtext.clean before it is read
            self.scan()
        self.assertGreaterEqual(spy.call_count, 8)
        quarantine = list((self.run_dir / "telegram/quarantine").iterdir())
        self.assertTrue(quarantine and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in quarantine))

    def test_a_hostile_output_of_many_matches_costs_a_bounded_amount_of_work(self):
        line = recorded("webhook-secret-js").splitlines()[0]
        flood = (line + "\n") * 100000
        started = time.monotonic()
        hits, _problems = tg_rules.read_hits(flood, "webhook-secret-js")
        self.assertEqual(len(hits), tg_rules.MAX_FINDINGS + 1)                                             # one more than the cap: enough to know it was passed
        self.assertLess(time.monotonic() - started, 10)
        self.fake.by_rule["webhook-secret-js"] = (line + "\n") * 20000                                       # under the byte bound: read, and capped
        self.assertEqual(self.scan(), 4)
        doc = self.result()
        self.assertEqual((doc["capped"], doc["complete"], len(doc["findings"])), (True, False, tg_rules.MAX_FINDINGS))

    def test_a_rule_that_did_not_run_a_cut_output_and_a_cap_are_incomplete_never_clean(self):
        self.fake.codes["callback-owner"] = 2
        self.assertEqual(self.scan(), 4)
        doc = self.result(1)
        self.assertEqual((doc["complete"], [r["status"] for r in doc["rules"] if r["file"] == "callback-owner"]), (False, ["failed"]))
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.fake.codes.clear()
        with mock.patch.object(tg_rules, "MAX_FINDINGS", 4):
            self.assertEqual(self.scan(), 4)
        doc = self.result(2)
        self.assertEqual((doc["complete"], doc["capped"], len(doc["findings"])), (False, True, 4))
        with mock.patch.object(tg_rules, "MAX_AST_BYTES", 50):
            self.assertEqual(self.scan(), 4)
        self.assertFalse(self.result(3)["complete"])

    def test_a_missing_image_or_binary_stops_before_anything_runs(self):
        self.fake.image = 1
        self.assertEqual(self.scan(), 4)
        self.assertEqual([c for c in self.fake.calls if c[:2] == ["docker", "run"]], [])
        self.assertFalse((self.run_dir / "telegram/rules").exists())
        self.fake.image = 0
        with mock.patch.object(provision, "bin_path", side_effect=provision.NotInstalled("ast-grep: not installed")):
            self.assertEqual(self.scan(), 4)
        self.assertEqual([c for c in self.fake.calls if c[:2] == ["docker", "run"]], [])

    def test_dry_run_prints_the_eight_commands_and_runs_nothing(self):
        self.assertEqual(self.scan("--dry-run"), 0)
        lines = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 8)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse((self.run_dir / "telegram/rules").exists())

    def test_the_folder_to_scan_is_inside_the_project(self):
        self.assertEqual(self.scan("--root", "../elsewhere"), 2)
        self.assertEqual(self.scan("--root", "README.md"), 2)
        self.assertEqual(self.scan("--root", "src"), 0)
        self.assertEqual(self.result()["source"], "src")
        mounts = [a for a in self.fake.calls[-1] if a.endswith(":/src:ro")]
        self.assertEqual(mounts, [str(Path(os.path.realpath(self.root / "src"))) + ":/src:ro"])
        self.assertEqual(self.scan("--source", "src"), 0)                                                    # the same option under its other name
        link = self.root / "link"
        link.symlink_to("/")
        self.assertEqual(self.scan("--root", "link"), 2)

    def test_the_error_and_the_help_name_the_source_option(self):
        self.assertEqual(self.scan("--source", "../elsewhere"), 2)
        self.assertIn("--source is a folder of the project", self.err.getvalue())
        self.assertEqual(self.scan("--source", "README.md"), 2)
        self.assertIn("--source is not a folder", self.err.getvalue())
        self.assertEqual(self.fake.calls, [])
        parser = tg_rules.build_parser()
        scan = next(a for a in parser._actions if hasattr(a, "choices") and a.choices).choices["scan"]
        option = next(a for a in scan._actions if a.dest == "scan_root")
        self.assertEqual(option.option_strings, ["--source", "--root"])                                      # `--source` first: it is the documented name
        text = " ".join(scan.format_help().split())
        self.assertLess(text.index("--source"), text.index("--root"))
        self.assertIn("`--root` after `scan` is the same option, not the project", text)

    def test_only_the_plugins_rule_files_are_staged_and_a_link_in_their_place_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "rules"
            shutil.copytree(str(RULES), str(copy))
            (copy / "extra.yml").write_text("id: x\n")                                                    # a stray file is never staged
            with mock.patch.object(tg_rules, "RULES_DIR", copy):
                self.assertEqual(self.scan(), 0)
            self.assertEqual(sorted(p.name for p in (self.run_dir / "telegram" / tg_rules.STAGED).iterdir()), sorted(f + ".yml" for f in tg_rules.RULE_FILES))
            (copy / "callback-owner.yml").unlink()
            (copy / "callback-owner.yml").symlink_to(RULES / "callback-owner.yml")
            with mock.patch.object(tg_rules, "RULES_DIR", copy):
                self.assertEqual(self.scan(), 5)
        self.assertEqual(len([c for c in self.fake.calls if c[:2] == ["docker", "run"]]), 8)               # only the first scan ran

    def test_the_wrapper_is_no_importer_and_its_command_reads_as_the_pinned_tool(self):
        self.assertFalse(any(path.endswith("/tg_rules.py") for path in tools.IMPORTER_PATHS))
        self.assertNotIn("tg_rules.py", tools.READ_ONLY_SCRIPTS)
        script = str(Path(tg_rules.__file__).resolve())
        self.assertIsNone(tools.required_class(["python3", script, "scan", "--run", "R", "--root", "src"]))
        rules = make_project(self, {})
        command = tg_rules.scan_command(RUN, self.lock, self.binary, rules, self.root / "src", "webhook-secret-js")
        self.assertIn(tools.required_class(command), (None, "observe"))                                    # a static read: no class above observe
        with self.assertRaises(ValueError):
            tg_rules.scan_command(RUN, self.lock, self.binary, rules, self.root / "src", "../evil")


if __name__ == "__main__":
    unittest.main()
