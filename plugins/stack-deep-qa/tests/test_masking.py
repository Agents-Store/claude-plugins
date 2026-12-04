from __future__ import annotations

import time

from helpers import *  # noqa: F401,F403
from masking import mask_text, plain_text


class ObjectValues(unittest.TestCase):                                         # triage 238
    def test_multiline_object_value_is_masked_to_its_close(self):
        text = 'token: {\n  "a": "x1",\n  "b": ["y2"]\n}\nnext: visible'
        self.assertEqual(mask_text(text), "token: ***\nnext: visible")

    def test_quoted_brackets_do_not_close_the_value(self):
        self.assertEqual(mask_text('key = {"a": "}", "b": "x2"} tail'), "key = *** tail")
        self.assertEqual(mask_text("key = ['a]', \"b\\\"]\"] tail"), "key = *** tail")

    def test_after_a_colon_the_rest_of_the_line_is_masked_as_before(self):
        # `NAME: value` is a header shape: the masked text is masked again to the end of the line, which is what
        # keeps `mask_text` a fixed point, so text after a closed object on the same line goes with it
        out = mask_text('key: {"a": "}", "b": "x2"} tail')
        self.assertEqual(out, "key: ***")
        self.assertEqual(mask_text(out), out)

    def test_unbalanced_object_value_is_masked_to_the_end(self):
        self.assertEqual(mask_text('secret: {"a": "x1",\n "b": 2\nrest'), "secret: ***")

    def test_masking_stays_linear_and_idempotent(self):
        start = time.process_time()
        out = mask_text("secret: " + "{" * 200000)
        self.assertLess(time.process_time() - start, 5.0)
        self.assertEqual(out, "secret: ***")
        for text in ('auth: [1, {"x": "y"}] z', 'password = {"a": [1, 2]}\nok'):
            self.assertEqual(mask_text(mask_text(text)), mask_text(text))


class PlainText(unittest.TestCase):
    def test_controls_breaks_and_bidi_marks_become_visible_escapes(self):
        out = plain_text("a\x1b[2A\r\nb\u202ec\u2028d\u2029e\x7ff\u200bg\ud800h")
        self.assertEqual(out, "a\\x1b[2A\\x0d\\x0ab\\u202ec\\u2028d\\u2029e\\x7ff\\u200bg\\ud800h")
        self.assertTrue(out.isprintable() and out.isascii())

    def test_ordinary_text_is_untouched_and_long_text_is_cut_with_a_marker(self):
        self.assertEqual(plain_text("Acme Corp: caf\u00e9, *.example.test"), "Acme Corp: caf\u00e9, *.example.test")
        self.assertEqual(plain_text("x" * 200), "x" * 200)
        self.assertEqual(plain_text("x" * 201), "x" * 200 + "...[cut]")
        self.assertEqual(plain_text("abcdef", limit=3), "abc...[cut]")

    def test_other_types_are_printed_as_text(self):
        self.assertEqual(plain_text(None), "None")
        self.assertEqual(plain_text(7), "7")
