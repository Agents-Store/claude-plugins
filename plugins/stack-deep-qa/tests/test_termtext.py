"""Plan 5 task 2: `termtext.py`, the one terminal sanitizer.

Every answer here is a known one: the sequences are written out and the text, the tokens and the counts that must come back are written out too. Nothing runs a
terminal. The heavy shapes (256 KiB and 1 MiB) run only with `DEEP_QA_SLOW=1`; the default run proves linear time by a ratio at two small sizes.
"""
from __future__ import annotations

import base64
import hashlib
import os
import stat
import unicodedata

from helpers import *  # noqa: F401,F403  (puts the guard and the deep-qa scripts on sys.path)
import termtext

ESC, BEL, ST = "\x1b", "\x07", "\x1b\\"
PAYLOAD = base64.b64encode(b"demo clipboard text").decode("ascii")


def counts(result):
    return {key: value for key, value in result.counts.items() if value}


class Sequences(unittest.TestCase):
    def test_count_keys_are_the_documented_ones_and_always_present(self):
        self.assertEqual(termtext.COUNT_KEYS, ("osc52_write", "osc52_query", "osc8", "osc8_foreign", "title_set", "title_query", "csi_query", "c1", "bell",
                                               "alt_screen", "other_escape", "cr", "hidden_format"))
        self.assertEqual(sorted(termtext.clean("plain").counts), sorted(termtext.COUNT_KEYS))

    def test_plain_text_is_returned_as_it_is_with_its_hash(self):
        result = termtext.clean("line one\n\tline two")
        self.assertEqual((result.text, counts(result)), ("line one\n\tline two", {}))
        self.assertEqual(result.raw_sha256, hashlib.sha256(b"line one\n\tline two").hexdigest())
        self.assertEqual(termtext.clean(b"line one\n\tline two").text, "line one\n\tline two")

    def test_c1_osc52_split_across_chunks_is_removed_and_counted(self):                        # Review Focus 1
        raw = b"\x9d52;c;" + PAYLOAD.encode("ascii") + b"\x07"
        whole = termtext.clean(b"a" + raw + b"b")
        self.assertEqual(whole.text, "a<C1 9D><OSC52 len=%d>b" % len(PAYLOAD))
        self.assertEqual(counts(whole), {"osc52_write": 1, "c1": 1})
        data = b"a" + raw + b"b"
        utf8 = data.replace(b"\x9d", b"\xc2\x9d")                                                    # the same C1 control written as UTF-8
        for form in (data, utf8):                                                                      # whole input, and the joined chunks (the API joins them before reading)
            for cut in range(len(form) + 1):
                result = termtext.clean([form[:cut], form[cut:]])
                self.assertEqual((result.text, counts(result)), (whole.text, counts(whole)), (form, cut))

    ACTIVE = frozenset(chr(c) for c in list(range(0x20)) + list(range(0x7f, 0xa0))) - frozenset("\n\t\r")

    def test_each_chunk_cleaned_on_its_own_leaves_no_terminal_active_byte_at_any_split_point(self):   # the real per-chunk property (a caller that wants the counts joins first)
        samples = (b"a\x9d52;c;" + PAYLOAD.encode("ascii") + b"\x07b", (b"a\x9d52;c;" + PAYLOAD.encode("ascii") + b"\x07b").replace(b"\x9d", b"\xc2\x9d"),
                   b"a\x1b[31;1mred\x1b[?1049h\x1b[6nb", b"a\x1b]52;c;" + PAYLOAD.encode("ascii") + b"\x1b\\b", b"a\x9b6n\x9d0;t\x9cb")
        for sample in samples:
            for cut in range(len(sample) + 1):
                for tokens in (True, False):
                    pieces = [termtext.clean(chunk, tokens=tokens).text for chunk in (sample[:cut], sample[cut:])]
                    for text in pieces:
                        self.assertFalse(self.ACTIVE & set(text), (sample, cut, tokens, text))
                        self.assertNotIn("\x1b", text)
                    self.assertFalse(self.ACTIVE & set("".join(pieces)))
            joined = termtext.clean(sample)
            self.assertGreaterEqual(sum(joined.counts[k] for k in ("osc52_write", "c1", "alt_screen", "csi_query", "other_escape")), 1)     # joined first: the counts are right

    def test_numbers_are_compared_as_numbers_so_leading_zeros_do_not_evade_the_counts(self):
        cases = (
            (ESC + "]052;c;" + PAYLOAD + BEL, {"osc52_write": 1}),
            (ESC + "]0052;c;?" + BEL, {"osc52_query": 1}),
            (ESC + "]08;;file:///x" + BEL + "t" + ESC + "]8;;" + BEL, {"osc8": 1, "osc8_foreign": 1}),
            (ESC + "]00;t" + BEL, {"title_set": 1}),
            (ESC + "]02;t" + ST, {"title_set": 1}),
            (ESC + "]00000052;c;x" + BEL, {"osc52_write": 1}),                                       # up to 16 digits are read; it is the value that is capped
            (ESC + "[06n", {"csi_query": 1}),
            (ESC + "[0005n", {"csi_query": 1}),
            (ESC + "[021t", {"title_query": 1}),
            (ESC + "[?01049h", {"alt_screen": 1}),
            (ESC + "[?0047;0001l", {"alt_screen": 1}),
            (ESC + "[?0006n", {"csi_query": 1}),
            (ESC + "[014t", {"csi_query": 1}),
            ("\x9b06n", {"csi_query": 1, "c1": 1}),
            ("\x9d052;c;" + PAYLOAD + BEL, {"osc52_write": 1, "c1": 1}),
        )
        for text, expected in cases:
            self.assertEqual(counts(termtext.clean(text)), expected, text)
            self.assertEqual(counts(termtext.clean(text, tokens=False)), expected, text)
        self.assertEqual(termtext.clean(ESC + "]052;c;" + PAYLOAD + BEL).text, "<OSC52 len=%d>" % len(PAYLOAD))
        self.assertEqual(termtext.clean(ESC + "]052;c;" + PAYLOAD + BEL).osc52_sha256, (hashlib.sha256(PAYLOAD.encode("ascii")).hexdigest()[:16],))

    def test_a_number_beyond_four_digits_stays_other_escape(self):
        for text in (ESC + "]10052;c;" + PAYLOAD + BEL, ESC + "[10006n", ESC + "[?10049h", ESC + "[" + "0" * 40 + "6n", ESC + "[?" + "9" * 5000 + "h"):
            result = termtext.clean(text)
            self.assertEqual(counts(result), {"other_escape": 1}, text[:20])
        self.assertEqual(counts(termtext.clean(ESC + "[0m" + ESC + "[00;01;31m")), {})                  # styles are still not counted

    def test_osc52_write_and_query_are_counted_apart(self):                                        # a Pd of `?` is a query; the payload is hashed, not kept
        write = termtext.clean("x" + ESC + "]52;c;" + PAYLOAD + BEL + "y")
        self.assertEqual((write.text, counts(write)), ("x<OSC52 len=%d>y" % len(PAYLOAD), {"osc52_write": 1}))
        self.assertEqual(write.osc52_sha256, (hashlib.sha256(PAYLOAD.encode("ascii")).hexdigest()[:16],))
        self.assertNotIn(PAYLOAD, write.text)
        query = termtext.clean(ESC + "]52;c;?" + ST)
        self.assertEqual((query.text, counts(query)), ("<OSC52 query>", {"osc52_query": 1}))
        self.assertEqual(query.osc52_sha256, ())

    def test_osc8_with_a_foreign_host_or_a_non_http_scheme_is_counted(self):
        def link(uri, shown):
            return termtext.clean(ESC + "]8;;" + uri + BEL + shown + ESC + "]8;;" + BEL)
        same = link("https://docs.example.test/a", "docs.example.test")
        self.assertEqual(counts(same), {"osc8": 1})
        self.assertEqual(same.text, "<OSC8 host=docs.example.test>docs.example.test<OSC8 end>")
        plain_label = link("https://docs.example.test/a", "click here")                             # a label that names no host differs from nothing
        self.assertEqual(counts(plain_label), {"osc8": 1})
        other = link("https://evil.example.test/", "https://docs.example.test/")                   # the text shows one host and the link opens another
        self.assertEqual(counts(other), {"osc8": 1, "osc8_foreign": 1})
        self.assertIn("<OSC8 host=evil.example.test>", other.text)
        scheme = link("file:///demo/path", "report")
        self.assertEqual(counts(scheme), {"osc8": 1, "osc8_foreign": 1})
        self.assertIn("<OSC8 scheme=file host=->", scheme.text)
        unclosed = termtext.clean(ESC + "]8;;https://evil.example.test/" + BEL + "see docs.example.test")      # the link is judged at the end of the text
        self.assertEqual(counts(unclosed), {"osc8": 1, "osc8_foreign": 1})
        two = termtext.clean(ESC + "]8;;https://a.example.test/" + BEL + "a.example.test" +
                             ESC + "]8;;https://b.example.test/" + BEL + "a.example.test" + ESC + "]8;;" + BEL)
        self.assertEqual(counts(two), {"osc8": 2, "osc8_foreign": 1})

    def test_title_query_csi_query_and_alt_screen_are_counted(self):
        title = termtext.clean(ESC + "]0;demo title" + BEL + ESC + "]2;other" + ST)
        self.assertEqual(counts(title), {"title_set": 2})
        self.assertEqual(title.text, "<OSC0 len=12><OSC2 len=7>")
        self.assertEqual(counts(termtext.clean(ESC + "[21t")), {"title_query": 1})
        for query in ("[5n", "[6n", "[c", "[>c", "[?6n", "[14t", "[18t"):
            self.assertEqual(counts(termtext.clean(ESC + query)), {"csi_query": 1}, query)
        self.assertEqual(counts(termtext.clean(ESC + "]11;?" + BEL)), {"csi_query": 1})
        self.assertEqual(counts(termtext.clean(ESC + "P$qm" + ST)), {"csi_query": 1})
        for screen in ("[?1049h", "[?1049l", "[?47h", "[?1047h"):
            self.assertEqual(counts(termtext.clean(ESC + screen)), {"alt_screen": 1}, screen)
        self.assertEqual(counts(termtext.clean(ESC + "[?25l")), {"other_escape": 1})                  # hide cursor: not an alternate screen
        self.assertEqual(counts(termtext.clean(ESC + "[2J" + ESC + "[1;1H")), {"other_escape": 2})   # clear and move are counted
        self.assertEqual(counts(termtext.clean(ESC + "[31m" + "red" + ESC + "[0m")), {})             # colours are removed and shown, not counted
        self.assertEqual(termtext.clean(ESC + "[31m" + "red" + ESC + "[0m").text, "<ESC>red<ESC>")

    def test_bell_cr_and_other_controls_are_shown_and_counted(self):
        result = termtext.clean("a" + BEL + "b\rc\r\nd\x08e\x00f\x7fg")
        self.assertEqual(result.text, "a<BEL>b\\rc\nd<C0 08>e<C0 00>f<C0 7F>g")
        self.assertEqual(counts(result), {"bell": 1, "cr": 1, "other_escape": 3})

    def test_dcs_sos_pm_apc_and_two_character_sequences_are_removed_to_their_terminator(self):
        for name, intro in (("DCS", "P"), ("SOS", "X"), ("PM", "^"), ("APC", "_")):
            result = termtext.clean("a" + ESC + intro + "payload" + ST + "b")
            self.assertEqual((result.text, counts(result)), ("a<%s len=7>b" % name, {"other_escape": 1}), name)
        self.assertEqual(termtext.clean("a" + ESC + "(B" + "b").text, "a<ESC>b")                      # a character set designation
        self.assertEqual(termtext.clean("a" + ESC + "=" + "b").text, "a<ESC>b")
        self.assertEqual(termtext.clean("a" + ESC).text, "a<ESC>")                                   # a lone ESC at the end

    def test_a_sequence_cut_short_ends_there(self):
        self.assertEqual(termtext.clean(ESC + "[12;" + "\nafter").text, "<ESC>\nafter")              # a CSI with no final byte: the line break is text
        self.assertEqual(termtext.clean(ESC + ESC + "[31mx").text, "<ESC><ESC>x")

    def test_an_unterminated_sequence_loses_its_introducer_only_and_the_text_behind_it_stays(self):                     # 1 MiB of text after ESC ] never loops or leaks
        tail = "visible evidence " * 4
        for opener in (ESC + "]", "\x9d", ESC + "P", ESC + "]52;c;"):
            result = termtext.clean(opener + "a" * 200000 + tail)
            self.assertNotIn(ESC, result.text)
            self.assertIn(tail, result.text, opener)                                                # the evidence behind the introducer is still shown
            self.assertIn("unterminated", result.text[:60])
        big = termtext.clean(ESC + "]" + "a" * ((1 << 20) - 2))
        self.assertFalse(big.truncated)
        self.assertEqual(big.text.count(ESC), 0)
        cut = termtext.clean(ESC + "]" + "a" * (1 << 21))
        self.assertTrue(cut.truncated)
        self.assertTrue(cut.text.endswith("<TRUNCATED %d>" % ((1 << 21) + 2 - termtext.DEFAULT_LIMIT)))
        self.assertEqual(cut.raw_sha256, hashlib.sha256((ESC + "]" + "a" * (1 << 21)).encode()).hexdigest())     # the hash is of all of it

    def test_invalid_utf8_and_raw_0x9b_bytes_are_handled(self):
        result = termtext.clean(b"a\xffb\x9b6n\xc3\x28z\x85")
        self.assertEqual(result.text, "a�b<C1 9B>�(z<C1 85>")
        self.assertEqual(counts(result), {"csi_query": 1, "c1": 2})
        self.assertEqual(termtext.clean(b"x\xc2\x9b6ny").text, "x<C1 9B>y")                          # UTF-8 for U+009B is the same CSI
        self.assertEqual(termtext.clean(b"\xe2\x82").text, "\ufffd<C1 82>")                       # a cut multi-byte character: a byte of it that is a C1 value counts as one (the strict reading)
        self.assertEqual(termtext.clean(bytearray(b"ok")).text, "ok")

    def test_each_removal_leaves_a_visible_token(self):                                            # a regex cannot be fooled by splitting
        for hostile in (ESC + "[31m", ESC + "]0;t" + BEL, ESC + "(B", ESC + "P1" + ST, "\x9b1m", "\x85", "\x08", BEL, "\u202e", "\U000e0041", "\u200b", "\ufe0f"):
            shown = termtext.clean("a" + hostile + "b").text
            self.assertRegex(shown, r"^a<[^>]+>b$", hostile)
        split = termtext.clean("pa" + ESC + "[0m" + "ss").text                                        # a word split by a sequence shows the split
        self.assertEqual(split, "pa<ESC>ss")
        for text in ("a" + ESC + "[0m" + "b", "a\u200bb"):
            self.assertEqual(termtext.visible(text), "ab")

    def test_no_escape_character_survives_in_either_mode(self):
        shapes = [ESC + "[" * 5 + "31;" * 40 + "m", ESC + "]" * 9 + BEL, ESC * 20 + "[", "\x9b" * 30, "\x9d" * 30 + "\x07", ESC + "P" + ESC + "_" + ESC + "X" + ESC + "^" + ST,
                  "".join(chr(c) for c in range(0x100))]
        for shape in shapes:
            for tokens in (True, False):
                shown = termtext.clean("<" + shape + ">", tokens=tokens).text
                for code in list(range(0x20)) + list(range(0x7f, 0xa0)):
                    if chr(code) in "\n\t" or (chr(code) == "\r" and not tokens):
                        continue
                    self.assertNotIn(chr(code), shown, (code, tokens))


class HiddenCharacters(unittest.TestCase):
    def test_u202e_and_tag_characters_are_counted_and_leave_a_visible_token(self):                # PF-6
        result = termtext.clean("pay\u202eexe\U000e0041\U000e0042 ok")
        self.assertEqual(result.text, "pay<U+202E>exe<U+E0041><U+E0042> ok")
        self.assertEqual(counts(result), {"hidden_format": 3})
        self.assertEqual(termtext.clean("pay\u202eexe\U000e0041", tokens=False).text, "payexe")
        self.assertEqual(counts(termtext.clean("pay\u202eexe\U000e0041", tokens=False)), {"hidden_format": 2})

    def test_zero_width_bidi_variation_selector_and_soft_hyphen_are_tokens(self):
        for char, token in (("\u200b", "<U+200B>"), ("\u200d", "<U+200D>"), ("\u2066", "<U+2066>"), ("\ufe0f", "<U+FE0F>"), ("\U000e0100", "<U+E0100>"),
                            ("\u00ad", "<U+00AD>"), ("\ufeff", "<U+FEFF>"), ("\u2060", "<U+2060>"), ("\ud800", "<U+D800>")):
            self.assertEqual(termtext.clean("a" + char + "b").text, "a" + token + "b", token)

    def test_every_format_character_of_this_python_is_covered(self):
        missing = [hex(code) for code in range(0x110000) if unicodedata.category(chr(code)) == "Cf" and not termtext.is_hidden(chr(code))]
        self.assertEqual(missing, [])
        for code in (0x41, 0x20, 0x09, 0x0a, 0xe9, 0x4e2d, 0x1f600):
            self.assertFalse(termtext.is_hidden(chr(code)))

    def test_ordinary_text_in_other_scripts_is_untouched(self):
        text = "café 中文 русский \U0001f600"
        self.assertEqual(termtext.clean(text).text, text)


class VisibleAndLimits(unittest.TestCase):
    def test_visible_keeps_line_breaks_and_tabs_and_cuts_the_rest(self):
        self.assertEqual(termtext.visible("a\x1b[0mb\u200bc\u202ed\u00ade\ttab\nline\r\n"), "abcde\ttab\nline\r\n")
        self.assertEqual(termtext.visible(None), "None")
        self.assertEqual(termtext.visible(42), "42")
        self.assertEqual(termtext.visible("x\x1b]0;title\x07y"), "xy")

    def test_visible_equals_clean_without_tokens(self):
        text = "a\x1b[31mb\x07c\x9b6nd\u200be\r\nf\rg"
        self.assertEqual(termtext.visible(text), termtext.clean(text, tokens=False).text)

    def test_limit_cuts_the_input_and_says_so(self):
        result = termtext.clean("abcdefghij", limit=4)
        self.assertEqual((result.text, result.truncated), ("abcd<TRUNCATED 6>", True))
        self.assertEqual(termtext.clean(b"abcdefghij", limit=4).text, "abcd<TRUNCATED 6>")
        self.assertEqual(termtext.clean("abcdefghij", limit=4, tokens=False).text, "abcd")
        self.assertFalse(termtext.clean("abcd", limit=4).truncated)


class Linear(unittest.TestCase):
    SHAPES = {
        "nested escapes": lambda size: (ESC + "[" + ESC + "]") * (size // 4),
        "unterminated osc": lambda size: ESC + "]" + "a" * size,
        "c1 introducers": lambda size: "\x9d" * size,
        "long csi": lambda size: ESC + "[" + "1;" * (size // 2) + "m",
        "many links": lambda size: (ESC + "]8;;https://a.example.test/" + BEL + "t" * 30 + ESC + "]8;;" + BEL) * (size // 80),
        "one link, long text": lambda size: ESC + "]8;;https://a.example.test/" + BEL + "t" * size + ESC + "]8;;" + BEL,
        "hidden characters": lambda size: "\u200b" * size,
        "introducers before an escape": lambda size: "\x9d" * size + ESC + "x",
        "cancelled strings": lambda size: (ESC + "]a\x18") * (size // 4),
        "osc52 flood": lambda size: (ESC + "]52;c;" + "A" * 60 + BEL) * (size // 70),
    }

    def test_clean_is_linear(self):                                                               # ratio at two small sizes; the heavy shapes are below
        assert_linear(self, lambda size: {name: make(size) for name, make in self.SHAPES.items()}, lambda text: termtext.clean(text), 16 * 1024, 2.0)

    def test_visible_is_linear(self):
        assert_linear(self, lambda size: {name: make(size) for name, make in self.SHAPES.items()}, termtext.visible, 16 * 1024, 2.0)

    @slow_only
    def test_clean_reads_256_kib_and_1_mib_inside_the_bound(self):                                 # DEEP_QA_SLOW=1
        assert_linear(self, lambda size: {name: make(size) for name, make in self.SHAPES.items()}, lambda text: termtext.clean(text), 256 * 1024, 2.0)
        for name, make in self.SHAPES.items():
            self.assertLess(best_time(lambda: termtext.clean(make(1 << 20))), 4.0, name)


class Quarantine(unittest.TestCase):
    def test_the_raw_bytes_go_to_a_mode_0600_file_in_a_mode_0700_folder(self):
        root = make_project(self, {})
        target = termtext.quarantine(root / "quarantine" / "run", "tool out/../x.bin", b"\x1b]52;c;" + PAYLOAD.encode() + b"\x07")
        self.assertEqual(target.parent, root / "quarantine" / "run")
        self.assertEqual(target.name, "tool_out_.._x.bin")
        self.assertEqual(target.read_bytes(), b"\x1b]52;c;" + PAYLOAD.encode() + b"\x07")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(target.parent).st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), [target.name])         # no temporary file is left

    def test_a_link_at_the_name_is_replaced_never_followed(self):
        root = make_project(self, {"elsewhere.txt": "keep"})
        folder = root / "q"
        folder.mkdir()
        (folder / "raw.bin").symlink_to(root / "elsewhere.txt")
        termtext.quarantine(folder, "raw.bin", b"new")
        self.assertEqual((root / "elsewhere.txt").read_text(), "keep")
        self.assertFalse((folder / "raw.bin").is_symlink())
        self.assertEqual((folder / "raw.bin").read_bytes(), b"new")

    def test_a_name_with_no_safe_character_and_a_huge_capture(self):
        root = make_project(self, {})
        self.assertEqual(termtext.quarantine(root / "q", "...", b"x").name, "raw")
        with self.assertRaises(ValueError):
            termtext.quarantine(root / "q", "big", b"x" * (termtext.RAW_LIMIT + 1))


class QuarantineNumbered(unittest.TestCase):
    def test_a_number_is_reserved_and_an_earlier_file_is_never_written_over(self):                   # fix round 2: a per-process counter restarted at 1 and overwrote `1.raw`
        root = make_project(self, {"elsewhere.txt": "keep"})
        folder = root / "q"
        first = termtext.quarantine_next(folder, "%d.raw", b"first")
        second = termtext.quarantine_next(folder, "%d.raw", b"second")                               # the same start, as the next process would make it
        self.assertEqual((first[0], second[0]), (1, 2))
        self.assertEqual((folder / "1.raw").read_bytes(), b"first")
        self.assertEqual((folder / "2.raw").read_bytes(), b"second")
        (folder / "3.raw").symlink_to(root / "elsewhere.txt")                                         # a link at a name counts as taken: it is skipped, never followed
        third = termtext.quarantine_next(folder, "%d.raw", b"third", start=3)
        self.assertEqual(third[0], 4)
        self.assertEqual((root / "elsewhere.txt").read_text(), "keep")
        for path in (folder / "1.raw", folder / "2.raw", folder / "4.raw"):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["1.raw", "2.raw", "3.raw", "4.raw"])    # no temporary file is left
        self.assertEqual(termtext.quarantine_next(folder, "call-%d.stdout", b"x", start=7)[0], 7)

    def test_a_template_and_a_huge_capture_are_refused(self):
        root = make_project(self, {})
        for template in ("raw", "%d-%d", "100%", "%s-%d", ""):
            with self.assertRaises(ValueError, msg=template):
                termtext.quarantine_next(root / "q", template, b"x")
        with self.assertRaises(ValueError):
            termtext.quarantine_next(root / "q", "%d.raw", b"x" * (termtext.RAW_LIMIT + 1))


if __name__ == "__main__":
    unittest.main()
