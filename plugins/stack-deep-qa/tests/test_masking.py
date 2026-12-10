from __future__ import annotations

import time

from helpers import *  # noqa: F401,F403
from masking import mask_text, mask_text_keep_refs, mask_values, mask_values_deep, plain_text, value_forms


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


class KeepReferences(unittest.TestCase):                                       # Ruling F05
    def test_a_value_that_is_one_reference_stays_visible(self):
        for text in ('"password": "${VAR}"', "password=${VAR}", "password: ${VAR}", "password={{pw}}",
                     "api_key='${KEY}'", "Authorization: Bearer ${TOKEN}", "Authorization: Bearer {{token}}",
                     '"Authorization": "Token ${TOKEN}"', "-H 'Authorization: Bearer ${TOKEN}'", "--token ${TOKEN}",
                     "https://example.test/x?token=${TOKEN}&a=1", "https://${USER_NAME}:${PASSWORD}@db.example.test/x",
                     "cookie: ${COOKIE}"):
            self.assertEqual(mask_text_keep_refs(text), text, text)
            self.assertNotEqual(mask_text(text), text, text)                   # mask_text still masks every one

    def test_a_literal_next_to_a_reference_is_masked(self):
        self.assertEqual(mask_text_keep_refs('{"password": "${A}", "token": "literal-1"}'),
                         '{"password": "${A}", "token": "***"}')
        self.assertEqual(mask_text_keep_refs("password=${A} token=literal2"), "password=${A} token=***")
        self.assertEqual(mask_text_keep_refs("Bearer ${T} Bearer literal3"), "Bearer ${T} Bearer ***")
        self.assertEqual(mask_text_keep_refs("https://u:p@db.example.test"), "https://***@db.example.test")

    def test_a_reference_mixed_with_other_text_is_a_secret(self):
        for text in ("password=${A}tail", "password=prefix${A}", "password: {{pw}} literal4", "password: ${A} literal4",
                     "cookie: ${C}; session=literal5", "Authorization: Bearer ${T}x"):
            masked = mask_text_keep_refs(text)
            self.assertNotEqual(masked, text, text)
            self.assertNotIn("literal", masked)
            self.assertNotIn("tail", masked)

    def test_plain_text_is_untouched_and_the_result_is_a_fixed_point(self):
        self.assertEqual(mask_text_keep_refs("open the ${PAGE} and click"), "open the ${PAGE} and click")
        for text in ('{"password": "${A}", "token": "x1"}', "password=${A}tail", "a: ${B}\nsecret: {{c}} d", "token: ${"):
            once = mask_text_keep_refs(text)
            self.assertEqual(mask_text_keep_refs(once), once, text)

    def test_hostile_text_stays_linear(self):
        start = time.process_time()
        mask_text_keep_refs("password=" + "${" * 100000 + "\n" + "secret: " + "{{" * 100000)
        self.assertLess(time.process_time() - start, 5.0)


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


class ByValue(unittest.TestCase):                                              # plan 3 task 5
    VALUE = "Sh0p-demo-pass"                                                   # a demo value

    def test_every_spelling_of_a_value_is_hidden_and_a_short_value_never(self):
        import base64
        import urllib.parse
        forms = value_forms(self.VALUE)
        for spelling in (self.VALUE, urllib.parse.quote(self.VALUE, safe=""), base64.b64encode(self.VALUE.encode()).decode(),
                         base64.urlsafe_b64encode(self.VALUE.encode()).decode().rstrip("=")):
            self.assertIn(spelling, forms)
            self.assertEqual(mask_values("a %s b" % spelling, forms), "a *** b")
        self.assertEqual(value_forms("abc12"), frozenset())
        self.assertEqual(mask_values("abc12", {"abc12"}), "abc12")

    def test_mask_values_deep_walks_lists_dicts_and_keys_and_keeps_other_types(self):
        node = {"k": [self.VALUE, 1, None, True, {self.VALUE: "x " + self.VALUE}]}
        self.assertEqual(mask_values_deep(node, value_forms(self.VALUE)), {"k": ["***", 1, None, True, {"***": "x ***"}]})
        self.assertIs(mask_values_deep(node, ()), node)
        self.assertEqual(node["k"][0], self.VALUE)                              # the input is not changed

class EscapedSpaces(unittest.TestCase):                                       # final fix wave B1 (final M1, ledger L400)
    def test_a_secret_value_with_a_backslash_escaped_space_is_masked_whole(self):
        for raw, tail in ((r"curl -u user:pa\ ssSECRET u", "ssSECRET"), (r"tool --password my\ pass\ SECRET u", "SECRET"),
                          (r"curl --cookie a\ b=SECRET123 u", "SECRET123"), (r"curl -b a\ b=SECRET123 u", "SECRET123"),
                          (r"curl -sb a\ b=SECRET123 u", "SECRET123"), (r"curl -sba\ b=SECRET123 u", "SECRET123"),
                          (r"curl -vfba\ b=SECRET123 u", "SECRET123"), (r"curl -ba\ b=SECRET123 u", "SECRET123"),
                          (r"tool --token a\ b\ c\ SECRET u", "SECRET"), (r"tool --api-key=a\ b\ SECRET u", "SECRET"),
                          (r"curl -uuser:pa\ ssSECRET u", "ssSECRET"), (r"tool --secret a\ b\ c\ d\ e\ SECRET9 u", "SECRET9"),
                          (r"tool PASSWORD=my\ pass\ SECRET u", "SECRET"), (r"tool api_key=a\ b\ SECRET u", "SECRET"),
                          ("curl -b 'a b=SECRET123' u", "SECRET123"), ('curl -sb "a b=SECRET123" u', "SECRET123"),
                          ("curl --cookie 'a b=SECRET123' u", "SECRET123"), (r"curl -u 'user:pa ss\ SECRET' u", "SECRET"),
                          (r"curl -H 'Cookie: a\ b=SECRET123' u", "SECRET123")):
            masked = mask_text(raw)
            self.assertNotIn(tail, masked, raw)
            self.assertEqual(mask_text(masked), masked, raw)                                   # a fixed point
            self.assertTrue(masked.endswith(" u"), (raw, masked))                              # and the next word is still there
            self.assertNotIn(tail, mask_text_keep_refs(raw), raw)

    def test_an_escaped_backslash_ends_the_word_as_a_shell_reads_it(self):
        self.assertEqual(mask_text(r"curl -u user:pa\\ next"), r"curl -u *** next")

    def test_the_lookalikes_stay_as_they_are(self):
        for raw in ("ffuf -bs 5", "ls -4lb x", "tool -bs:1 x", "tool -b/x y", "tool -b2 5", "ls -lb x", r"echo a\ b=1", "tool -sb x"):
            self.assertEqual(mask_text(raw), raw, raw)

    def test_the_escape_patterns_are_linear(self):
        import time
        for text in ("curl -u " + "\\ " * 200000, "curl -b " + "a\\ b=" * 100000, "tool --password " + "\\" * 400000, "curl -sb" + "a\\ " * 150000,
                     "curl " + "-b\\ " * 100000, "tool --token " + "x\\ " * 150000 + "'", "x=" + "\\ " * 200000):
            start = time.process_time()
            mask_text(text)
            self.assertLess(time.process_time() - start, 10.0, text[:20])


class AttachedCookieFlag(unittest.TestCase):                                  # task 14 review item 5
    def test_an_attached_cookie_value_is_masked_in_free_text(self):
        for raw, want in (("curl -bsid=abcdef123456 http://x.example.test/", "curl -b*** http://x.example.test/"),
                          ('curl -b"sid=abcdef123456; a=b" http://x.example.test/', "curl -b*** http://x.example.test/"),
                          ("curl -b'sid=abcdef123456' http://x.example.test/", "curl -b*** http://x.example.test/"),
                          ("curl -bname.x-y=v http://x.example.test/", "curl -b*** http://x.example.test/"),
                          ("curl -b sid=abcdef123456 http://x.example.test/", "curl -b *** http://x.example.test/"),
                          ("curl -b=sid http://x.example.test/", "curl -b=*** http://x.example.test/"),
                          ("a; curl -bsid=abc123456", "a; curl -b***")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)               # a fixed point
            self.assertNotIn("abcdef123456", mask_text(raw))

    def test_another_tools_b_flags_stay_untouched(self):
        for raw in ("ffuf -bs 5 -mc all", "tool -b2 x", "tool -batch x", "tool -bs", "tool -b", "tool -b2", "ls -bh /tmp",
                    "tool -bs 5 -batch", "x-b=1", "word-bsid=1", "a-b'c'"):
            self.assertEqual(mask_text(raw), raw, raw)
        self.assertEqual(mask_text("ffuf -bs 5 -mc all"), "ffuf -bs 5 -mc all")
        self.assertEqual(mask_text("ffuf -bs 5 -b sid=abcdef123456"), "ffuf -bs 5 -b ***")

    def test_grouped_short_flags_ending_in_b_take_a_cookie_shaped_value(self):    # fix round 2, O1
        for raw, want in (("curl -sb sid=abcdef123456 http://x.example.test/", "curl -sb *** http://x.example.test/"),
                          ("curl -sbsid=abcdef123456 http://x.example.test/", "curl -sb*** http://x.example.test/"),
                          ('curl -sb"sid=abcdef123456" http://x.example.test/', "curl -sb*** http://x.example.test/"),
                          ("curl -Lbsid=abcdef123456 http://x.example.test/", "curl -Lb*** http://x.example.test/"),
                          ("curl -sSLb sid=abcdef123456", "curl -sSLb ***"), ("curl -sb 'sid=abcdef123456 x'", "curl -sb ***"),
                          ("curl -vsb=sid", "curl -vsb=***")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)
            self.assertNotIn("abcdef123456", mask_text(raw))
        for raw in ("ffuf -bs 5", "ffuf -bs 5 -mc all", "ls -lb x", "tool -sb x", "tool -sb", "tool -ab 5", "tool -sbs 5", "tool -sbx",
                    "x-sb=1", "ls -lb /tmp"):
            self.assertEqual(mask_text(raw), raw, raw)

    def test_cookie_flag_clusters_with_digits_hash_or_any_length(self):             # fix round 3, O1
        for raw, want in (("curl -4sb sid=S1234567 http://x.example.test/", "curl -4sb *** http://x.example.test/"),
                          ("curl -sS4b sid=S1234567", "curl -sS4b ***"), ("curl -6sbsid=S1234567 http://x.example.test/", "curl -6sb*** http://x.example.test/"),
                          ("curl -#sb sid=S1234567", "curl -#sb ***"), ("curl -#sb'sid=S1234567'", "curl -#sb***"),
                          ("curl -LSsvkfsb sid=S1234567", "curl -LSsvkfsb ***"), ("curl -fsSLkvib sid=S1234567", "curl -fsSLkvib ***"),
                          ("curl -sb sid%5B0%5D=S1234567 http://x.example.test/", "curl -sb *** http://x.example.test/"),
                          ("curl -sb a/b:c=S1234567", "curl -sb ***"), ("curl -sbsid%5B0%5D=S1234567", "curl -sb***"),
                          ("curl -sb a:b/c.d-e_f=S1234567 -v", "curl -sb *** -v"), ("curl -4sb=sid", "curl -4sb=***")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)
            self.assertNotIn("S1234567", mask_text(raw))
        for raw in ("ffuf -bs 5", "ffuf -bs 5 -mc all", "ls -4lb x", "tool -#b x", "tool -LSsvkfsb x", "curl -4sb cookies.txt", "tool -sbs 5"):
            self.assertEqual(mask_text(raw), raw, raw)

    def test_cookie_names_with_punctuation_after_a_grouped_flag(self):                # fix round 4, O1
        for raw, want in (("curl -sb a+b=S1234567 http://x.example.test/", "curl -sb *** http://x.example.test/"),
                          ("curl -vfba+b=S1234567 http://x.example.test/", "curl -vfb*** http://x.example.test/"),
                          ("curl -sb sid[0]=S1234567", "curl -sb ***"), ("curl -sba+b=S1234567", "curl -sb***"),
                          ("curl -sb x!y=S1234567", "curl -sb ***"), ("curl -sb a~b=S1234567", "curl -sb ***"),
                          ("curl -sb a*b=S1234567", "curl -sb ***"), ("curl -sb a^b=S1234567", "curl -sb ***"),
                          ("curl -sb a|b=S1234567", "curl -sb ***"), ("curl -sb a&b=S1234567", "curl -sb ***"),
                          ("curl -sb a$b=S1234567", "curl -sb ***"), ("curl -4sb sid]=S1234567", "curl -4sb ***"),
                          ("curl -sbsid[0]=S1234567", "curl -sb***"), ("curl -sbx!y=S1234567", "curl -sb***"),
                          ("curl -Lba~b=S1234567", "curl -Lb***")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)
            self.assertNotIn("S1234567", mask_text(raw))
        for raw in ("ffuf -bs 5", "ls -4lb x", "tool -sb a+b", "tool -sb x[0]", "tool -sb! x"):         # no cookie shape: left alone
            self.assertEqual(mask_text(raw), raw, raw)

    def test_a_bare_glued_b_masks_a_name_with_percent_slash_or_colon(self):          # fix round 4, O1
        for raw, want in (("curl -bsid%5B0%5D=S1234567 http://x.example.test/", "curl -b*** http://x.example.test/"),
                          ("curl -ba/b:c=S1234567", "curl -b***"), ("curl -bs:1=S1234567", "curl -b***"),
                          ("curl -b/x=S1234567", "curl -b***"), ("curl -bs%3A1=S1234567 -v", "curl -b*** -v"),
                          ("curl -ba+b=S1234567", "curl -b***"), ("curl -bsid[0]=S1234567", "curl -b***"),
                          ("curl -bsid=S1234567", "curl -b***"), ('curl -b"sid=S1234567"', "curl -b***"), ("curl -b'sid=S1234567'", "curl -b***")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)
            self.assertNotIn("S1234567", mask_text(raw))
        for raw in ("ffuf -bs 5", "ls -4lb x", "ffuf -bs 5 -mc all", "tool -bs:1 x", "tool -b/x y", "tool -b", "tool -bs", "x-b/x=1", "tool -b2 5"):
            self.assertEqual(mask_text(raw), raw, raw)

    PUNCT = "#;<>?@,(){}'\"\\`+!~*^|&$[]%/:.-_"                                          # every kind of character a cookie name may hold

    def test_a_cookie_name_may_hold_any_character_but_whitespace(self):                # fix round 5, ruling 3: a closed class, not a list
        for char in self.PUNCT:
            for raw, want in (("curl -sb a%sb=S1234567 http://x.example.test/" % char, "curl -sb *** http://x.example.test/"),
                              ("curl -vfba%sb=S1234567 http://x.example.test/" % char, "curl -vfb*** http://x.example.test/"),
                              ("curl -bs%sd=S1234567 -v" % char, "curl -b*** -v"), ("curl -4sbs%sd=S1234567" % char, "curl -4sb***"),
                              ("curl -sb %sx=S1234567" % char, "curl -sb ***")):
                if char != "#":                                  # `#` is a letter of the flag cluster (`-#sb`): the value after `=` is hidden, the name stays
                    self.assertEqual(mask_text(raw), want, (char, raw))
                self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), (char, raw))
                self.assertNotIn("S1234567", mask_text(raw))
        for raw, want in (("curl -sb a#b=S1234567", "curl -sb ***"), ("curl -vfba@b=S1234567", "curl -vfb***"), ("curl -bsid{x}=S1234567", "curl -b***"),
                          ("curl -sb a,b=S1234567 x", "curl -sb *** x"), ("curl -sb (a)=S1234567", "curl -sb ***"), ("curl -sb a`b`=S1234567", "curl -sb ***")):
            self.assertEqual(mask_text(raw), want, raw)
        for raw in ("ffuf -bs 5", "ls -4lb x", "tool -bs:1 x", "tool -b/x y", "tool -b", "tool -b2 5", "tool -sb a+b", "tool -sb a b=1", "tool -b# x",
                    "tool -sb ;x", "tool -bs,x y"):
            self.assertEqual(mask_text(raw), raw, raw)

    def test_the_cookie_name_runs_are_masked_in_linear_time(self):                   # fix round 4: the name set grew, the cost must not
        import time
        for text in ("-b;" * (1 << 16), "-b'" * (1 << 16), '-b"' * (1 << 16), "-sb " + "a'" * (1 << 16), "-sb " + "'a" * (1 << 16), "-b#" * (1 << 16) + "=",
                     "-b/" * (1 << 16), "-b/-b/" * (1 << 15) + "=", ("-b" + "a" * 63 + "/") * (1 << 11), "-sb" + "[" * (1 << 17), "-sb " + "a+" * (1 << 16),
                     "-bsid" + "%5B" * (1 << 15), "-b+" * (1 << 16) + "x=1", ("-b!" + "=") * (1 << 15), "-" + "b" * (1 << 17) + "/=", " -b/" * (1 << 15)):
            start = time.process_time()
            mask_text(text)
            self.assertLess(time.process_time() - start, 10.0, text[:12])

    def test_a_long_flag_run_is_masked_in_linear_time(self):
        import time
        for text in ("-" + "b" * (1 << 17), "-" + "sb" * (1 << 16) + " x=1", "-sb " + "sid=a " * (1 << 14), " -sb" * (1 << 15), "-" + "4" * (1 << 17) + "b x=1",
                     "-a" * (1 << 16) + "b=1", "-" + "b-" * (1 << 16), ("-sbx" + "=") * (1 << 15), "-sb" + '"' * (1 << 16)):
            start = time.process_time()
            mask_text(text)
            self.assertLess(time.process_time() - start, 10.0, text[:12])

