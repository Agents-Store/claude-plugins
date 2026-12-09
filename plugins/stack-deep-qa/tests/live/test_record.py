"""The recorder makes recorded output demo data only, and every committed live fixture already went through it (no Docker needed)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402,F401  (puts the test helpers on the path)
import record  # noqa: E402


class Recorder(unittest.TestCase):
    def test_a_real_person_in_a_product_text_becomes_a_demo_name(self):
        text = '<em>The official Companion Guide</em> by Björn Kimminich available at https://shop.example.test/guide'
        out = record.rewrite(text)
        self.assertNotIn("Kimminich", out)
        self.assertIn("by Alex Example available", out)
        for name in ("Liyuan Chen", "Uncle Dittmeyer"):
            self.assertEqual(record.rewrite("by reporter %s:" % name), "by reporter Alex Example:")

    def test_rewriting_is_idempotent_and_keeps_demo_values(self):
        sample = "http://shop.example.test:8080/a user@example.test 192.0.2.1 Alex Example docs.example.test"
        self.assertEqual(record.rewrite(sample), sample)

    def test_every_committed_live_fixture_is_already_rewritten(self):
        checked = 0
        for path in sorted(record.FIXTURES.glob("*/live/*")):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertEqual(record.rewrite(text), text, str(path.relative_to(record.FIXTURES)))
                checked += 1
        self.assertGreater(checked, 15)


if __name__ == "__main__":
    unittest.main()
