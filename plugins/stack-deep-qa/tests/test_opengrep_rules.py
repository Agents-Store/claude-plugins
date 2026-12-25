from __future__ import annotations

import json
import os
import subprocess

from helpers import *  # noqa: F401,F403
import provision

RULES = sorted((SECQA.parent / "assets/opengrep").glob("*.json"))
SAMPLES = PLUGIN / "tests/fixtures/opengrep"

# The rule syntax of Opengrep 2.1.0, read at the tag: the keys of a rule and its severities are parsed in
# src/parsing/Parse_rule.ml (parse_severity, the "id", "languages", "message", "severity" and "metadata" keys), the
# pattern operators in src/parsing/Parse_rule_formula.ml (the cases "pattern", "patterns", "pattern-either",
# "pattern-not", "pattern-inside", "pattern-not-inside", "pattern-regex", "metavariable-regex"), the language names in
# src/rule/Lang.ml. Our rules use these and nothing else.
RULE_KEYS = {"id", "languages", "message", "severity", "metadata", "pattern", "patterns", "pattern-either"}
OPERATORS = {"pattern", "patterns", "pattern-either", "pattern-not", "pattern-inside", "pattern-not-inside",
             "pattern-regex", "metavariable-regex"}
METAVARIABLE_REGEX_KEYS = {"metavariable", "regex"}
SEVERITIES = {"ERROR", "WARNING", "INFO"}
LANGUAGES = {"python", "javascript", "typescript"}


def operators(node):
    """Every operator key that occurs in a formula, with the node that holds it."""
    if isinstance(node, list):
        for item in node:
            yield from operators(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            if key in ("patterns", "pattern-either"):
                yield from operators(value)


class Rules(unittest.TestCase):
    def test_every_rule_is_complete_and_has_samples(self):
        self.assertGreaterEqual(len(RULES), 12)
        for path in RULES:
            doc = json.loads(path.read_text())
            self.assertEqual(list(doc), ["rules"], path.stem)
            (rule,) = doc["rules"]
            self.assertEqual(rule["id"], path.stem)
            for key in ("languages", "message", "severity"):
                self.assertIn(key, rule, path.stem)
            self.assertRegex(rule["metadata"]["cwe"], r"^CWE-\d+$", path.stem)
            self.assertTrue(list((SAMPLES / path.stem).glob("bad.*")) and list((SAMPLES / path.stem).glob("good.*")))

    def test_every_rule_uses_only_documented_syntax(self):                    # ruling T12-d3
        for path in RULES:
            (rule,) = json.loads(path.read_text())["rules"]
            self.assertLessEqual(set(rule), RULE_KEYS, path.stem)
            self.assertIn(rule["severity"], SEVERITIES, path.stem)
            self.assertTrue(rule["languages"] and set(rule["languages"]) <= LANGUAGES, path.stem)
            formula = {k: v for k, v in rule.items() if k in ("pattern", "patterns", "pattern-either")}
            self.assertEqual(len(formula), 1, path.stem)                       # one formula at the top
            for key, value in operators(formula):
                self.assertIn(key, OPERATORS, path.stem)
                if key == "metavariable-regex":
                    self.assertEqual(set(value), METAVARIABLE_REGEX_KEYS, path.stem)
                elif key.startswith("pattern") and key not in ("patterns", "pattern-either"):
                    self.assertIsInstance(value, str, path.stem)

    def test_patterns_that_are_alternatives_name_a_pattern_each(self):
        for path in RULES:
            (rule,) = json.loads(path.read_text())["rules"]
            for key in ("patterns", "pattern-either"):
                if key in rule:
                    self.assertTrue(rule[key], path.stem)
                    self.assertTrue(all(isinstance(item, dict) and len(item) == 1 for item in rule[key]), path.stem)

    def test_the_twelve_rules_cover_what_the_plan_names(self):
        by_cwe = sorted(json.loads(p.read_text())["rules"][0]["metadata"]["cwe"] for p in RULES)
        self.assertEqual(by_cwe, sorted(["CWE-78", "CWE-89", "CWE-502", "CWE-502", "CWE-295", "CWE-489", "CWE-95",
                                         "CWE-78", "CWE-79", "CWE-347", "CWE-942", "CWE-601"]))

    def test_samples_show_a_vulnerable_shape_with_harmless_values(self):
        for path in RULES:
            for sample in (SAMPLES / path.stem).glob("*.*"):
                text = sample.read_text()
                for banned in ("rm -rf", "/etc/", "curl ", "wget ", "nc -e", "/bin/sh", "bash -i"):
                    self.assertNotIn(banned, text, sample)

    def test_bad_samples_do_not_hand_the_tool_a_constant(self):           # live, Opengrep 2.1.0: constant propagation
        # Opengrep propagates a constant: `const code = "1 + 1"; eval(code);` is `eval("1 + 1")` to `pattern-not`, so
        # a bad sample must take its value from a parameter or a request, never from a literal in the same file.
        sample = (SAMPLES / "dq-js-eval-non-literal").glob("bad.*")
        for path in sample:
            text = path.read_text()
            self.assertNotRegex(text, r"(?m)^\s*(?:const|let|var)\s+\w+\s*=\s*[\"'`]", path.name)

    def test_rules_match_bad_samples_and_not_good_ones(self):
        if os.environ.get("DEEP_QA_LIVE") != "1":                         # one switch for every live test
            self.skipTest("set DEEP_QA_LIVE=1 to run the rules on a real Opengrep binary")
        try:
            binary = provision.release_path("opengrep", provision.load_lock(), os.environ)
        except provision.NotInstalled:
            self.skipTest("opengrep is not installed")
        for path in RULES:
            for sample, want in ((next((SAMPLES / path.stem).glob("bad.*")), True),
                                 (next((SAMPLES / path.stem).glob("good.*")), False)):
                out = subprocess.run([str(binary), "scan", "--config", str(path), "--json", str(sample)],
                                     capture_output=True, text=True, timeout=300)
                self.assertEqual(bool(json.loads(out.stdout)["results"]), want, sample)


if __name__ == "__main__":
    unittest.main()
