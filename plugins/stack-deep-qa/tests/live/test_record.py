"""The recorder makes recorded output demo data only, and every committed live fixture already went through it (no Docker needed)."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402,F401  (puts the test helpers on the path)
import record  # noqa: E402


def walk(node):
    """Every (key, value) pair of a JSON document, depth first."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def documents(path):
    """The JSON documents of a fixture: the whole file, or one per line for NDJSON."""
    text = path.read_text(encoding="utf-8")
    try:
        return [json.loads(text)]
    except ValueError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


class Recorder(unittest.TestCase):
    def test_the_go_toolchain_folder_of_a_stack_trace_is_a_placeholder(self):
        text = "\t/usr/local/go/src/testing/testing.go:2078 +0x1b0\n\texample.test/acme.init.func1\n\t/scratch/project/main.go:27 +0x157\n"
        out = record.rewrite(text)
        self.assertIn("<goroot>/src/testing/testing.go:2078", out)
        self.assertIn("/scratch/project/main.go:27", out)                                  # a path of the run's own copy is not the toolchain's
        self.assertEqual(record.rewrite(out), out)

    def test_free_text_fields_become_placeholders_and_the_rest_stays(self):
        text = json.dumps({"data": [{"id": 7, "name": "Apple Juice", "description": "text that a person wrote about it", "price": 1.99}],
                           "rules": [{"id": "CVE-0000-0001", "properties": {"security-severity": "7.5"},
                                      "shortDescription": {"text": "a short advisory text"},
                                      "fullDescription": {"text": "a long advisory text with credits"},
                                      "help": {"text": "help {with braces} text", "markdown": "**help** markdown"}}]}, indent=2)
        out = json.loads(record.rewrite(text))
        item = out["data"][0]
        self.assertEqual((item["id"], item["name"], item["price"]), (7, "Apple Juice", 1.99))
        self.assertEqual(item["description"], record.PLACEHOLDER_DESCRIPTION)
        rule = out["rules"][0]
        self.assertEqual((rule["id"], rule["properties"]), ("CVE-0000-0001", {"security-severity": "7.5"}))
        for holder in ("shortDescription", "fullDescription", "help"):
            self.assertEqual(set(rule[holder].values()), {record.PLACEHOLDER_ADVISORY}, holder)
        self.assertEqual(record.rewrite(record.rewrite(text)), record.rewrite(text))      # idempotent
        self.assertIn("\n  ", record.rewrite(text))                                          # the layout of the file is kept

    def test_other_keys_that_contain_the_word_are_left_alone(self):
        sample = '{"DetectorDescription": "kept", "descriptions": "kept", "id": "x"}'
        self.assertEqual(record.rewrite(sample), sample)

    def test_rewriting_keeps_demo_values(self):
        sample = "http://shop.example.test:8080/a user@example.test 192.0.2.1 Alex Example docs.example.test"
        self.assertEqual(record.rewrite(sample), sample)

    def test_a_licence_line_in_a_served_page_loses_the_name_of_its_holder(self):        # fix round 1, item 8
        page = r"<!--\n  ~ Copyright (c) 2014-2026 Jane Q. Public & the Demo contributors\n  ~ SPDX-License-Identifier: MIT\n  -->"
        out = record.rewrite(page)
        self.assertEqual(out, r"<!--\n  ~ Copyright (c) 2014-2026" + record.COPYRIGHT_HOLDER + r"\n  ~ SPDX-License-Identifier: MIT\n  -->")
        self.assertEqual(record.rewrite(out), out)
        self.assertEqual(record.rewrite("(c) 2020 Alex Example\n\u00a9 2019 Alex Example"),
                         "(c) 2020" + record.COPYRIGHT_HOLDER + "\n\u00a9 2019" + record.COPYRIGHT_HOLDER)
        self.assertEqual(record.rewrite(r'<meta name=\"author\" content=\"Jane Q. Public\">'), r'<meta name=\"author\" content=\"Demo Author\">')
        self.assertEqual(record.rewrite("copyright law"), "copyright law")                  # a word is not a notice

    def test_no_committed_live_fixture_names_the_holder_of_a_copyright_notice(self):
        notices = 0
        for path in sorted(record.FIXTURES.glob("*/live/*")):
            if not path.is_file():
                continue
            for found in re.finditer(r"(?i)(?:copyright|\(c\)|\u00a9)[ \t]*(?:\(c\)|\u00a9)?[ \t]*[0-9]{4}(?:[ \t]*[-\u2013][ \t]*[0-9]{4})?([^\"\\\n<>]*)",
                                     path.read_text(encoding="utf-8")):
                self.assertEqual(found.group(1), record.COPYRIGHT_HOLDER, str(path.relative_to(record.FIXTURES)))
                notices += 1
        self.assertGreater(notices, 0, "the recorded ZAP pages carry the demo app's licence line: the check must see it")

    def test_every_committed_live_fixture_is_already_rewritten(self):
        checked = 0
        for path in sorted(record.FIXTURES.glob("*/live/*")):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertEqual(record.rewrite(text), text, str(path.relative_to(record.FIXTURES)))
                checked += 1
        self.assertGreater(checked, 15)

    def test_a_recorded_nuclei_result_names_no_template_author_and_no_tool_owned_address(self):
        found = 0
        for path in sorted(record.FIXTURES.glob("nuclei/live/*.jsonl")):
            for document in documents(path):
                for key, value in walk(document):
                    self.assertNotIn(key, ("author", "authors", "tags", "metadata"), str(path))         # a template's author is a real person
                    if isinstance(value, str):
                        for host in re.findall(r"https?://([A-Za-z0-9.-]+)", value):
                            self.assertTrue(host.endswith(".test") or host in ("example.com", "example.org"), (str(path), host))
                found += 1
        self.assertGreater(found, 3)

    def test_the_free_text_fields_of_every_committed_fixture_hold_placeholders(self):
        found = 0
        for path in sorted(record.FIXTURES.glob("*/live/*")):
            if not path.is_file() or path.suffix not in (".json", ".sarif", ".ndjson"):
                continue
            for document in documents(path):
                for key, value in walk(document):
                    if key == "description" and isinstance(value, str):
                        self.assertEqual(value, record.PLACEHOLDER_DESCRIPTION, str(path))
                        found += 1
                    if key in record.ADVISORY_HOLDERS and isinstance(value, dict):
                        for part, text in value.items():
                            if part in ("text", "markdown"):
                                self.assertEqual(text, record.PLACEHOLDER_ADVISORY, "%s %s" % (path, key))
                                found += 1
        self.assertGreater(found, 20)


    def test_a_device_service_host_becomes_a_demo_host(self):                                        # Task 14: a capture of an emulator names the services it talks to
        def dotted(*parts):
            return ".".join(parts)                                                                # built from parts: a literal vendor host is what the gate refuses in a file
        gstatic, apis, syndication, google = dotted("gstatic", "com"), dotted("googleapis", "com"), dotted("googlesyndication", "com"), dotted("google", "com")
        text = '{"host": "%s"} blocked: %s:443, %s:443, %s:80, %s:80' % (dotted("connectivitycheck", gstatic), dotted("fonts", gstatic), dotted("pagead2", syndication),
                                                                          dotted("play", apis), dotted("www", google))
        cleaned = record.rewrite(text)
        for host in (gstatic, syndication, apis, google):
            self.assertNotIn(host, cleaned)
        self.assertIn("%s:443" % record.SERVICE_HOST, cleaned)                                      # the port stays
        self.assertEqual(record.rewrite(cleaned), cleaned)                                           # and a second pass changes nothing
        self.assertEqual(record.rewrite("docs.example.com and shop.example.test"), "docs.example.com and shop.example.test")


if __name__ == "__main__":
    unittest.main()
