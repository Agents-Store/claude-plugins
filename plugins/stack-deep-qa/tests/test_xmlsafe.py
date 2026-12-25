from __future__ import annotations

import time
import unittest

from helpers import *  # noqa: F401,F403  (puts the deep-qa scripts on sys.path)
import xmlsafe


class Declarations(unittest.TestCase):
    """Final fix wave C8: a declaration is refused where a parser would read one, and not where it is text."""

    def test_a_declaration_outside_a_comment_a_section_and_an_instruction_is_refused(self):
        for text in ('<!DOCTYPE a [<!ENTITY x "y">]><a/>', '<?xml version="1.0"?><!DOCTYPE a><a/>', '<!-- c --><!DOCTYPE a><a/>', '<a/><!ENTITY x "y">',
                     '<a><![CDATA[x]]></a><!DOCTYPE a>', '<a><!-- <![CDATA[ --><!DOCTYPE a></a>', '<!DocType a><a/>', '<! DOCTYPE a><a/>', '<?pi x?><!DOCTYPE a><a/>'):
            with self.assertRaises(xmlsafe.XmlRefused, msg=text):
                xmlsafe.parse(text, max_depth=20, max_elements=100)

    def test_a_declaration_inside_a_comment_a_section_or_an_instruction_is_text(self):
        for hiding in ('<![CDATA[ <!DOCTYPE a [<!ENTITY b "c">]> ]]>', '<!-- <!DOCTYPE a> -->', '<?pi <!DOCTYPE a> ?>'):
            root = xmlsafe.parse("<a>%s<b/></a>" % hiding, max_depth=20, max_elements=100)
            self.assertEqual(xmlsafe.local(root.tag), "a", hiding)

    def test_the_scan_is_linear_on_text_that_never_ends_what_it_opens(self):
        for shape in ("<!--" * 400_000, "<![CDATA[" * 400_000, "<?" * 400_000, "<" * 1_000_000, "<!" * 500_000):
            started = time.process_time()
            xmlsafe.has_declaration(shape)
            self.assertLess(time.process_time() - started, 10.0, shape[:12])


if __name__ == "__main__":
    unittest.main()
