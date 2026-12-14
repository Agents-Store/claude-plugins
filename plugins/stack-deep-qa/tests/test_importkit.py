"""Plan 5 task 2: `importkit.py`, the base that every importer shares.

The demo secret is hidden with `secrets_scrub.hide` inside a project with no scope. The planted forms are written out one by one, so the test names what a masker on raw
bytes would have missed. Nothing here starts a process or opens a socket (the importers' relaxation in the guard depends on it).
"""
from __future__ import annotations

import contextlib
import html
import io
import json
import os
import re
import subprocess
import sys

from helpers import *  # noqa: F401,F403  (puts the guard and the deep-qa scripts on sys.path)
import api_results
import common
import dast_import
import findings
import importkit
import mobile_results
import pw_results
import report
import secrets_scrub
import state
import static_import
import termtext
from unittest import mock

SECRET = 'P&ss"w-demo-7<x>'
ESC, BEL = "\x1b", "\x07"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        hidden = secrets_scrub.hide(SECRET)
        hidden.__enter__()
        self.addCleanup(hidden.__exit__, None, None, None)


class Reading(unittest.TestCase):
    def test_read_plain_refuses_links_and_oversize(self):
        root = make_project(self, {"ok.txt": "hello", "big.txt": "x" * 100, "dir/inner.txt": "inner"})
        (root / "link.txt").symlink_to(root / "ok.txt")
        (root / "linkdir").symlink_to(root / "dir")
        self.assertEqual(importkit.read_plain(root / "ok.txt", 10), b"hello")
        for refused in (root / "link.txt", root / "big.txt", root / "missing.txt", root / "dir"):
            with self.assertRaises(importkit.Skip, msg=str(refused)):
                importkit.read_plain(refused, 10)
        self.assertEqual(importkit.read_plain(root / "big.txt", 10, truncate=True), b"x" * 10)         # `truncate` keeps the first bytes of a big file
        self.assertEqual(importkit.read_plain(root / "dir" / "inner.txt", 10, base=root), b"inner")
        with self.assertRaises(importkit.Skip):                                                         # a link on the way, below the base
            importkit.read_plain(root / "linkdir" / "inner.txt", 10, base=root)
        with self.assertRaises(importkit.Skip):                                                         # a file outside the base
            importkit.read_plain(root / "ok.txt", 10, base=root / "dir")

    def test_read_json_is_bounded_and_replaces_invalid_utf8(self):
        root = make_project(self, {"a.json": '{"k": [1, 2]}', "deep.json": "[" * 40 + "]" * 40, "bad.json": "{nope", "nan.json": "[NaN]"})
        (root / "latin.json").write_bytes(b'{"k": "caf\xe9"}')
        self.assertEqual(importkit.read_json(root / "a.json"), {"k": [1, 2]})
        self.assertEqual(importkit.read_json(root / "latin.json"), {"k": "caf�"})
        for name in ("deep.json", "bad.json", "nan.json", "missing.json"):
            with self.assertRaises(importkit.Skip, msg=name):
                importkit.read_json(root / name)


class Text(Base):
    def test_clip_cuts_escapes_masks_values_and_shapes_and_cuts_to_the_limit(self):
        self.assertEqual(importkit.clip("a\x1b[31m  b\n\tc\u200b"), "a b c")
        self.assertEqual(importkit.clip(None), "")
        self.assertEqual(importkit.clip("x" * 500, 40), "x" * 40)
        self.assertNotIn(SECRET, importkit.clip("login " + SECRET + " done"))
        self.assertNotIn(SECRET, importkit.clip("login P&ss" + ESC + "[0m" + '"w-demo-7<x>' + " done"))                 # an escape sequence splits the value
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", importkit.clip("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789"))
        self.assertNotIn(SECRET, importkit.clip("a " + SECRET, values=False) + "x")                                        # the shape pass alone still runs; the value pass is scrub's own

    def test_clip_scrubs_values_before_the_white_space_is_collapsed(self):
        with secrets_scrub.hide("two  spaces-demo"):
            self.assertNotIn("spaces-demo", importkit.clip("pw two  spaces-demo end"))

    def test_signature_is_the_first_line_with_numbers_and_ids_written_as_n(self):
        self.assertEqual(importkit.signature("\n\n  Error 500 at 0xdeadbeef after 3.5s\nsecond"), "Error N at N after Ns")
        self.assertEqual(importkit.signature(ESC + "[31m" + "id 123456789abcdef0 failed"), "id N failed")
        self.assertEqual(importkit.signature("   \n\n"), "empty")
        self.assertEqual(len(importkit.signature("x" * 1000)), importkit.SIGNATURE_CHARS)
        self.assertNotIn(SECRET, importkit.signature("password " + SECRET))

    def test_sha16_is_the_first_16_hex_digits_of_the_parts_joined_by_a_bar(self):
        import hashlib
        self.assertEqual(importkit.sha16("a", "b", "c"), hashlib.sha256(b"a|b|c").hexdigest()[:16])
        self.assertEqual(importkit.sha16("only"), hashlib.sha256(b"only").hexdigest()[:16])
        self.assertEqual(len(importkit.sha16()), 16)


class Candidates(unittest.TestCase):
    def test_candidate_id_is_prefix_plus_sha16(self):                                              # MCP-, CLI-, TG- are accepted by findings.find_candidate; a fourth prefix is not
        for prefix, surface in (("MCP-", "mcp"), ("CLI-", "cli"), ("TG-", "telegram"), ("MOB-", "android")):
            made = importkit.candidate(surface, prefix, "tools/list", "description-lint", "signature one", title="t", severity="low")
            self.assertEqual(made["id"], prefix + importkit.sha16(surface, "tools/list", "description-lint", "signature one")[:8])
            self.assertEqual((made["surface"], made["route"], made["oracle"], made["signature"], made["title"]), (surface, "tools/list", "description-lint", "signature one", "t"))
            self.assertRegex(made["id"], findings.CANDIDATE_ID_RE.pattern)
        a = importkit.candidate("mcp", "MCP-", "s", "o", "x")
        self.assertNotEqual(a["id"], importkit.candidate("mcp", "MCP-", "s", "o", "y")["id"])
        self.assertNotEqual(a["id"], importkit.candidate("cli", "MCP-", "s", "o", "x")["id"])
        for bad in ("XYZ-", "MCP", "mcp-", "TG_", ""):
            with self.assertRaises(ValueError, msg=bad):
                importkit.candidate("mcp", bad, "s", "o", "x")

    def test_find_candidate_reads_the_three_new_prefixes_and_refuses_a_fourth(self):
        root = make_project(self, {})
        run = root / "run"
        for prefix, surface in (("MCP-", "mcp"), ("CLI-", "cli"), ("TG-", "telegram")):
            made = importkit.candidate(surface, prefix, "screen", "oracle-one", "sig-" + surface, title="t")
            (run / "candidates").mkdir(parents=True, exist_ok=True)
            importkit.write_candidates(run, surface, "one", {"candidates": [made]})
            self.assertEqual(findings.find_candidate(run, made["id"])["surface"], surface)
        for bad in ("XYZ-0a1b2c3d", "MCP-0A1B2C3D", "MCP-0a1b2c3", "TG-0a1b2c3d4", "MC-0a1b2c3d"):
            with self.assertRaises(ValueError, msg=bad):
                findings.find_candidate(run, bad)
        with self.assertRaises(ValueError) as raised:
            findings.find_candidate(run, "XYZ-0a1b2c3d")
        for name in ("API-", "SEC-", "DAST-", "WEB-", "MOB-", "MCP-", "CLI-", "TG-"):
            self.assertIn(name, str(raised.exception))
        self.assertEqual(findings.CANDIDATE_PREFIXES, ("API", "SEC", "WEB", "DAST", "MOB", "MCP", "CLI", "TG"))


class Masking(Base):
    FORMS = (
        "P&amp;ss&quot;w-demo-7&lt;x&gt;",                       # the entities a markup writer uses
        "P&amp;ss\\&quot;w-demo-7&lt;x&gt;",                     # JSON inside markup (CARRY5 C1)
        "P&#38;ss&#34;w-demo-7&#60;x&#62;",                       # numeric entities
        "P&#x26;ss&#x22;w-demo-7&#x3c;x&#x3e;",                   # hexadecimal entities
        "P&amp;amp;ss&amp;quot;w-demo-7&amp;lt;x&amp;gt;",        # twice encoded
        "P&ss\"w\u200b-demo-7<x>",                                # split by a zero-width character
        "P&ss\"w\u202e-demo-7<x>\U000e0041",                      # split by a bidi override and a tag character
    )

    def test_a_masker_on_the_text_alone_misses_these_forms(self):                                 # the reason `mask_parsed` exists: each of these passes the plain value pass
        missed = [form for form in self.FORMS if secrets_scrub.scrub_values(form) == form]
        self.assertGreaterEqual(len(missed), 5)

    def test_mask_parsed_masks_json_inside_markup_forms(self):                                    # CARRY5 C1
        for form in self.FORMS:
            tree = {"text": "login " + form + " end", "list": [form, 3, None, True], "nested": {"k": form}}
            shown = json.dumps(importkit.mask_parsed(tree))
            self.assertNotIn("demo-7", shown, form)
            self.assertIn("***", shown, form)
            self.assertIn("login", shown)
            self.assertEqual(importkit.mask_parsed(tree)["list"][1:], [3, None, True])

    def test_a_hidden_character_that_only_the_decoding_makes_does_not_reach_the_output(self):         # PF-6: every string leaf is cleaned, also the decoded view that masked the secret
        with secrets_scrub.hide("P&ss-w0rd-Zq81"):
            raw = "x &#80;&#38;ss-w0rd-Zq81&#x202e;tail"
            self.assertEqual(termtext.clean(html.unescape(raw)).counts["hidden_format"], 1)           # the decoded text holds one bidi override
            shown = importkit.mask_parsed({"k": raw, "list": [raw + "&#x200b;&#xe0041;"]})
            self.assertEqual(shown["k"], "x ***<U+202E>tail")
            self.assertEqual(shown["list"][0], "x ***<U+202E>tail<U+200B><U+E0041>")
            for text in (shown["k"], shown["list"][0]):
                self.assertFalse([c for c in text if termtext.is_hidden(c)], text)                       # no Cf, tag, bidi, zero-width or variation selector character
                self.assertNotIn("Zq81", text)
            self.assertFalse([c for c in json.dumps(shown, ensure_ascii=False) if termtext.is_hidden(c)])

    @staticmethod
    def every_form(text):
        """The forms a layer between the target and a reader could show: the text, each of its entity decodings (named, and numeric read both as a browser and as an XML reader), and
        each of those as a reader sees it (escape sequences and hidden characters cut). Written out here, apart from the code under test."""
        numeric = re.compile(r"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));?")

        def exact(value):
            return numeric.sub(lambda m: chr(int(m.group(1), 16) if m.group(1) else int(m.group(2))), value)
        forms, queue = [], [text]
        for _ in range(5):
            queue = [decode(form) for form in queue for decode in (html.unescape, exact)]
            forms += queue
        for form in [text] + forms:
            yield form
            yield termtext.visible(form)

    def assert_no_secret_in_any_form(self, text, message=""):
        for form in self.every_form(text):
            self.assertNotIn("demo-7", form, message)
            self.assertNotIn(SECRET, form, message)

    def test_a_secret_that_stands_plain_and_entity_encoded_in_one_string_is_masked_in_both_places(self):    # Task 2 review: the first matching view used to return alone
        encoded = "P&amp;ss&quot;w-demo-7&lt;x&gt;"
        for text in ("a %s b %s c" % (SECRET, encoded), "a %s b %s c" % (encoded, SECRET), "%s|%s|%s" % (SECRET, encoded, "P&amp;amp;ss&amp;quot;w-demo-7&amp;lt;x&amp;gt;"),
                     "%s %s %s" % (encoded, "P&ss\"w\u200b-demo-7<x>", SECRET)):
            shown = importkit.mask_parsed({"k": text, "list": [text]})
            self.assert_no_secret_in_any_form(shown["k"], text)
            self.assert_no_secret_in_any_form(shown["list"][0], text)
            self.assertEqual(importkit.mask_parsed(shown), shown, text)                                     # a second pass changes nothing
            self.assertEqual(shown["k"].count("***"), text.count("demo-7"), text)                              # every place is masked, none twice

    def test_hidden_characters_that_only_the_decoding_makes_do_not_hide_an_encoded_secret(self):
        for hidden in ("&#8203;", "&#xe0041;", "&#x9b;", "&#27;[31m", "&#x202e;", "&#xFEFF;", "&amp;#8203;", "&amp;#x9b;", "&#27;]0;title&#7;", "&#155;6n"):
            for text in ("P&amp;ss&quot;w%s-demo-7&lt;x&gt;" % hidden, "P&ss\"w%s-demo-7<x>" % hidden, "x %s y P&amp;ss&quot;w-demo%s-7&lt;x&gt; z" % (SECRET, hidden)):
                shown = importkit.mask_parsed({"k": text, "n": [text, {"deep": text}]})
                self.assert_no_secret_in_any_form(json.dumps(shown, ensure_ascii=False), (hidden, text))
                self.assert_no_secret_in_any_form(shown["k"], (hidden, text))
                self.assertEqual(importkit.mask_parsed(shown), shown, (hidden, text))
                self.assertIn("***", shown["k"], (hidden, text))
                self.assertFalse([c for c in shown["k"] if termtext.is_hidden(c) or ord(c) < 32 and c not in "\n\r\t" or 0x7f <= ord(c) <= 0x9f], (hidden, text))      # nothing that a terminal acts on

    def test_unwrap_opens_the_inspectors_envelope_and_nothing_else(self):                                # Task 9 fix round 2: the one definition lives in the core
        self.assertEqual(importkit.ENVELOPE_KEYS, frozenset(("result", "jsonrpc", "id", "appInfo", "schemaFindings")))
        inner = {"tools": [{"name": "a"}]}
        for body in ({"result": inner}, {"result": inner, "jsonrpc": "2.0", "id": 3}, {"result": inner, "appInfo": {}}, {"result": inner, "schemaFindings": []}):
            self.assertEqual(importkit.unwrap(body), inner, body)
        for body in ({"result": inner, "nextCursor": "x"}, {"result": inner, "tools": []}, {"tools": []}, [1], "x", None, 5, {}):
            self.assertIs(importkit.unwrap(body), body)
        for result in (None, [], "x", 5, False):                                                       # what is inside is not judged here: the caller checks it is an object
            self.assertIs(importkit.unwrap({"result": result}), result)

    def test_mask_string_masks_a_loose_string_like_a_leaf_of_a_parsed_tree(self):                       # stderr and the excerpt of output that did not parse
        for text in (SECRET, "P&amp;ss&quot;w-demo-7&lt;x&gt;", "P&ss\"w\u200b-demo-7<x>", "a " + SECRET + " b P&amp;ss&quot;w-demo-7&lt;x&gt;", "P&ss\"w\x1b[0m-demo-7<x>"):
            shown = importkit.mask_string(text)
            self.assert_no_secret_in_any_form(shown, text)
            self.assertEqual(shown, importkit.mask_parsed(text), text)                                  # the same text as a tree leaf
            self.assertEqual(importkit.mask_string(shown), shown, text)
        self.assertEqual(importkit.mask_string("plain \x1b[31mred\x1b[0m"), importkit.mask_parsed("plain \x1b[31mred\x1b[0m"))

    def test_a_string_that_never_settles_is_dropped_not_shown(self):                                          # the bound: a secret that is still there after the last round does not leave
        with mock.patch.object(importkit, "MASK_ROUNDS", 0):
            text = "%s and P&amp;ss&quot;w-demo-7&lt;x&gt;" % SECRET
            shown = importkit.mask_parsed({"k": text})["k"]
            self.assertEqual(shown, "***")

    def test_mask_parsed_masks_keys_and_keeps_two_masked_keys_apart(self):
        tree = {SECRET: 1, "x" + SECRET: 2}
        shown = importkit.mask_parsed(tree)
        self.assertEqual(len(shown), 2)
        self.assertNotIn("demo-7", json.dumps(shown))

    def test_mask_parsed_leaves_a_visible_token_for_hidden_characters(self):                       # PF-6: sanitized after parsing; U+202E and U+E0041 are counted and shown
        raw = "pay\u202eexe\U000e0041 ok"
        self.assertEqual(termtext.clean(raw).counts["hidden_format"], 2)
        shown = importkit.mask_parsed({"title": raw})["title"]
        self.assertEqual(shown, "pay<U+202E>exe<U+E0041> ok")
        self.assertNotIn("\u202e", shown)
        self.assertNotIn("\U000e0041", shown)

    def test_mask_parsed_cleans_terminal_escapes_in_every_string(self):
        shown = importkit.mask_parsed(["a" + ESC + "]52;c;QUJD" + BEL + "b", ESC + "[2Jx", "\x9b6n"])
        self.assertEqual(shown, ["a<OSC52 len=4>b", "<ESC>x", "<C1 9B>"])

    def test_mask_parsed_refuses_a_tree_that_is_too_deep_or_too_big(self):
        deep = cur = []
        for _ in range(importkit.MAX_TREE_DEPTH + 2):
            nxt = []
            cur.append(nxt)
            cur = nxt
        with self.assertRaises(ValueError):
            importkit.mask_parsed(deep)
        with mock.patch.object(importkit, "MAX_TREE_NODES", 5):
            with self.assertRaises(ValueError):
                importkit.mask_parsed(list(range(10)))

    def test_mask_parsed_uses_the_project_of_the_scope_argument(self):
        other = make_project(self, {"README.md": "x"})
        self.assertEqual(importkit.mask_parsed({"a": "plain"}, other), {"a": "plain"})

    def test_mask_parsed_is_linear(self):
        def tree(size):
            return {"cases": {"long": ["word " * (size // 5)], "many": ["x&amp;y"] * (size // 8), "hidden": ["\u200b" * size]}}
        assert_linear(self, lambda size: {"tree": tree(size)}, importkit.mask_parsed, 16 * 1024, 2.0)


class Output(unittest.TestCase):
    def test_write_candidates_writes_under_the_run_candidates_folder(self):
        root = make_project(self, {})
        run = root / ".deep-qa" / "runs" / "r1"
        run.mkdir(parents=True)
        out = importkit.write_candidates(run, "mcp", "../a b", {"candidates": []})
        self.assertEqual(out, run / "candidates" / "mcp-_a_b.json")
        self.assertEqual(json.loads(out.read_text()), {"candidates": []})
        self.assertEqual(importkit.write_candidates(run, "mcp", "../a b", {"candidates": [1]}), out)       # rewritten in place
        self.assertEqual(json.loads(out.read_text()), {"candidates": [1]})
        for bad in ("../x", "MCP", "a b", ""):
            with self.assertRaises(ValueError, msg=bad):
                importkit.write_candidates(run, bad, "n", {})
        (run / "candidates" / "mcp-link.json").symlink_to(root / "elsewhere.json")
        with self.assertRaises(ValueError):                                                              # a link at the name is refused
            importkit.write_candidates(run, "mcp", "link", {})

    def test_finish_exits_5_when_no_result_was_read(self):
        for payload in ({"candidates": 0, "files": 0}, {"candidates": 0}, {}):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = importkit.finish(payload, hint="run the tool first")
            self.assertEqual(code, 5, payload)
            self.assertEqual(json.loads(out.getvalue()), payload)
            self.assertEqual(err.getvalue(), "no result of the run could be read: run the tool first; a run that left no report is not a pass\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(importkit.finish({"files": 2, "candidates": 1}), 0)
        self.assertEqual((json.loads(out.getvalue()), err.getvalue()), ({"files": 2, "candidates": 1}, ""))


class SharedHelpers(Base):
    """PF-33: the duplicated helpers are gone; the importers call `termtext` and `importkit`."""

    def test_the_importers_share_the_helpers(self):
        self.assertIs(mobile_results.visible, termtext.visible)
        self.assertIs(mobile_results._Skip, importkit.Skip)
        self.assertIs(mobile_results.signature, importkit.signature)
        for module in (api_results, static_import, dast_import):
            self.assertIs(module._sha16, importkit.sha16, module.__name__)
        for module in (mobile_results, api_results, pw_results, dast_import):
            self.assertEqual(module._clip("a\x1b[31m b\u200b\n c " + SECRET), "a b c ***", module.__name__)
        self.assertEqual(static_import._clip("a\x1b[31m b\u200b\n c", 50), "a b c")
        self.assertFalse(hasattr(report, "UNSAFE_RE"))
        self.assertFalse(hasattr(mobile_results, "_ANSI"))
        self.assertFalse(hasattr(api_results, "_ANSI"))
        self.assertFalse(hasattr(pw_results, "_ANSI"))

    def test_report_flat_cuts_escape_sequences_like_the_other_readers(self):
        self.assertEqual(report._flat("a\x1b[31mb\u202ec\x85d￾ e\r\n\tf"), "abcde f")
        self.assertEqual(report._flat("x\x1b]0;title\x07y"), "xy")


class NoProcessNoSocket(Base):
    """The importers are read-only: `importkit` and `termtext` start nothing and open nothing (a behavioural test, ruling PF-33)."""

    def test_the_helpers_never_spawn_or_connect_when_they_run(self):
        import socket
        boom = mock.Mock(side_effect=AssertionError("a process or a socket was used"))
        run = make_project(self, {"in.json": json.dumps({"a": ["P&amp;ss"]})})
        with mock.patch.object(subprocess, "run", boom), mock.patch.object(subprocess, "Popen", boom), mock.patch.object(os, "system", boom), \
                mock.patch.object(socket.socket, "connect", boom), mock.patch.object(socket, "getaddrinfo", boom):
            tree = importkit.read_json(run / "in.json")
            importkit.mask_parsed(tree)
            termtext.clean(b"\x9d52;c;QUJD\x07")
            importkit.clip("x")
            importkit.signature("x 1")
            termtext.quarantine(run / "q", "n", b"raw")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                importkit.finish({"files": 1})
        self.assertEqual(boom.call_count, 0)


if __name__ == "__main__":
    unittest.main()
