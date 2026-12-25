from helpers import *  # noqa: F401,F403  (paths on sys.path)
import unittest
import scope_yaml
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

    def test_a_flow_map_is_written_on_one_line_and_reads_back(self):                     # plan 6, T8: `rate: {rps: 5, burst: 10}`
        import scope_yaml
        data = {"targets": [{"id": "x", "rate": scope_yaml.FlowMap(rps=5, burst=10), "classes": ["observe"]}]}
        text = dumps(data)
        self.assertIn("    rate: {rps: 5, burst: 10}\n", text)
        self.assertEqual(loads(text), {"targets": [{"id": "x", "rate": {"rps": 5, "burst": 10}, "classes": ["observe"]}]})
        self.assertEqual(dumps({"rate": scope_yaml.FlowMap()}), "rate: {}\n")

    def test_an_empty_top_level_round_trips(self):
        for data in ({}, []):
            with self.subTest(data=data):
                self.assertEqual(loads(dumps(data)), data)

class LaunchKeys(unittest.TestCase):                                              # plan 5, task 3: `run` is a flow list of words that need quoting
    def test_the_strict_yaml_dumper_round_trips_the_new_keys(self):
        doc = {"version": 1, "targets": [
            {"id": "m", "kind": "mcp", "match": "acme", "env": "local", "classes": ["observe"], "transport": "http", "service": "acme-api",
             "port": 8080, "path": "/v1/mcp", "run": ["acme", "serve", "--port", "8080", "-c", "yes", "true", "null", "[x]", "{y: 1}", "a, b", "a: b",
                                                      "# not a comment", "it's", 'say "hi"', "@scope/pkg", "-", "--", "~", "", " padded ", "tab\there"]},
            {"id": "c", "kind": "cli", "match": "acme", "env": "local", "classes": ["observe"], "binary": "dist/acme", "run": ["CHANGE-ME"]}]}
        text = scope_yaml.dumps(doc)
        self.assertEqual(loads(text), doc)
        self.assertIn("run: [CHANGE-ME]", text)
        self.assertIn('"8080"', text)                                              # a numeric word stays a string
        self.assertIn('"yes"', text)

    def test_random_run_words_round_trip(self):
        import random
        rng = random.Random(20261213)
        pool = list("ab1 -_.:,#[]{}'\"\\/@!&*|>%`~?=\t") + ["\u00e9", "\u202e", "\u2028", "\n", "\x00"]
        for n in range(3000):
            words = ["".join(rng.choice(pool) for _ in range(rng.randint(0, 8))) for _ in range(rng.randint(1, 5))]
            doc = {"targets": [{"run": words, "service": words[0]}]}
            self.assertEqual(loads(dumps(doc)), doc, words)

    def test_a_word_that_would_change_type_is_not_read_back_as_one(self):
        for word in ("8080", "1.5", "true", "false", "null", "~", "yes", "on"):
            back = loads(dumps({"run": [word]}))["run"][0]
            self.assertEqual((type(back), back), (str, word))
        self.assertEqual(loads("run: [acme, --port, 8080]\n"), {"run": ["acme", "--port", 8080]})     # written by hand, a bare number is a number: the scope refuses it


class TopLevelFlow(unittest.TestCase):
    def test_a_top_level_flow_collection_must_be_the_whole_document(self):
        self.assertEqual(loads("{}\n"), {})
        self.assertEqual(loads("[]\n"), [])
        with self.assertRaises(YamlSubsetError) as caught:
            loads("{}\na: 1\n")
        self.assertEqual(caught.exception.line, 2)
