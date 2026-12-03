from helpers import *  # noqa: F401,F403  (paths on sys.path)
import unittest
from scope_yaml import loads, dumps, YamlSubsetError

class Loads(unittest.TestCase):
    def test_block_mappings_sequences_and_scalars(self):
        doc = loads("version: 1\nproject: acme-shop\ntargets:\n  - id: web-local\n    kind: host\n"
                    "    match: localhost\n    classes: [observe, mutate]\n    rate: {rps: 2, burst: 5}\n")
        self.assertEqual(doc, {"version": 1, "project": "acme-shop", "targets": [
            {"id": "web-local", "kind": "host", "match": "localhost", "classes": ["observe", "mutate"],
             "rate": {"rps": 2, "burst": 5}}]})

    def test_indentless_sequence_under_a_key(self):
        self.assertEqual(loads("classes:\n- observe\n- mutate\n"), {"classes": ["observe", "mutate"]})

    def test_scalar_types_follow_yaml_1_2_core(self):
        self.assertEqual(
            loads("a: true\nb: null\nc: ~\nd: 2.5\ne: -3\nf: yes\ng: on\nh: 'it''s'\ni: \"x\\ty\"\n"
                  "j: ${DEEP_QA_ADMIN_USER}\nk:\nl: \"@example_bot\"\n"),
            {"a": True, "b": None, "c": None, "d": 2.5, "e": -3, "f": "yes", "g": "on", "h": "it's",
             "i": "x\ty", "j": "${DEEP_QA_ADMIN_USER}", "k": None, "l": "@example_bot"})

    def test_comments_are_stripped_outside_quotes(self):
        self.assertEqual(loads("# head\nurl: https://web.example.test/#frag  # note\nq: 'a # b'\n"),
                         {"url": "https://web.example.test/#frag", "q": "a # b"})

    def test_unsupported_yaml_is_refused_with_its_line(self):        # Review Focus 2
        cases = {"a: &x 1\n": 1, "a: *x\n": 1, "a: !!str 1\n": 1, "a: |\n  text\n": 1, "a:\n\tb: 1\n": 2,
                 "a: 1\na: 2\n": 2, "a: [1, [2]]\n": 1, "a: plain\n  continued\n": 2,
                 "---\na: 1\n---\nb: 2\n": 3, "? a\n": 1, "a: @bot\n": 1}
        for text, line in cases.items():
            with self.subTest(text=text), self.assertRaises(YamlSubsetError) as caught:
                loads(text)
            self.assertEqual(caught.exception.line, line)

    def test_a_single_leading_document_marker_is_allowed(self):
        self.assertEqual(loads("---\na: 1\n"), {"a": 1})

class Dumps(unittest.TestCase):
    def test_round_trip(self):
        data = {"version": 1, "targets": [{"id": "x", "classes": ["observe"], "rate": {"rps": 2.0, "burst": 5}}],
                "note": "a: b # c", "empty": [], "none": None, "flag": False, "bot": "@example_bot"}
        self.assertEqual(loads(dumps(data)), data)

    def test_strings_that_would_change_type_are_quoted(self):
        text = dumps({"a": "true", "b": "1", "c": "on", "d": "", "e": "${X}", "f": "yes"})
        self.assertEqual(loads(text), {"a": "true", "b": "1", "c": "on", "d": "", "e": "${X}", "f": "yes"})
        self.assertIn('c: "on"', text)

    def test_an_empty_top_level_round_trips(self):
        for data in ({}, []):
            with self.subTest(data=data):
                self.assertEqual(loads(dumps(data)), data)

class TopLevelFlow(unittest.TestCase):
    def test_a_top_level_flow_collection_must_be_the_whole_document(self):
        self.assertEqual(loads("{}\n"), {})
        self.assertEqual(loads("[]\n"), [])
        with self.assertRaises(YamlSubsetError) as caught:
            loads("{}\na: 1\n")
        self.assertEqual(caught.exception.line, 2)
