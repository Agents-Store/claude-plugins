from __future__ import annotations

import time

from helpers import *  # noqa: F401,F403
from masking import mask_text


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
