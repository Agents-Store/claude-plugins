from __future__ import annotations

import random
import re
import time
import typing
from typing import List, Optional

from helpers import *  # noqa: F401,F403
import json

import masking
import secrets_scrub
from masking import mask_json, mask_text, mask_text_keep_refs, mask_text_structured, mask_values, mask_values_deep, plain_text, value_forms


def pem(what, kind=""):
    """A PEM private-key marker (`what` is BEGIN or END), spelled out of pieces so that no line of this file is a key marker to a scanner."""
    return "".join(("-----", what, " ", kind, "PRIVATE KEY-----"))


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

    def test_the_xml_and_html_spellings_of_a_value_are_hidden_too(self):               # a JUnit file, a uiautomator dump or a MobSF report escapes what it holds
        for value, spellings in (('P&ss"w', ('P&amp;ss&quot;w', 'P&amp;ss"w', "P&amp;ss&#34;w", 'P&ss&quot;w')),
                                 ("<a>b'c", ("&lt;a&gt;b&#39;c", "&lt;a&gt;b&apos;c", "&lt;a&gt;b&#x27;c", "&lt;a&gt;b'c", "<a>b&#39;c", "&lt;a>b'c")),
                                 ("Pässwörd-ü&1", ("Pässwörd-ü&amp;1",))):
            forms = value_forms(value)
            self.assertIn(value, forms)
            for spelling in spellings:
                self.assertIn(spelling, forms, spelling)
                self.assertEqual(mask_values('<node a="%s" b="x"/>' % spelling, forms), '<node a="***" b="x"/>', spelling)
        self.assertEqual(mask_values('<node t="P&amp;ss&quot;w"/>', value_forms('P&ss"w')), '<node t="***"/>')
        self.assertNotIn("Sh0p&amp;", "".join(value_forms("Sh0p-demo-pass")))               # a value with no special character gains no form

    def test_the_markup_forms_stay_bounded_and_the_masker_stays_linear(self):
        import time
        value = "a&<>\"'bcdef" * 200                                                          # every special character, many times: still one spelling per kind
        forms = value_forms(value)
        self.assertLess(len(forms), 400)
        text = ("x" * 100 + value) * 50 + "&amp;" * 100000
        start = time.process_time()
        mask_values(text, forms)
        self.assertLess(time.process_time() - start, 5.0)

    def test_mask_values_deep_walks_lists_dicts_and_keys_and_keeps_other_types(self):
        node = {"k": [self.VALUE, 1, None, True, {self.VALUE: "x " + self.VALUE}]}
        self.assertEqual(mask_values_deep(node, value_forms(self.VALUE)), {"k": ["***", 1, None, True, {"***": "x ***"}]})
        self.assertIs(mask_values_deep(node, ()), node)
        self.assertEqual(node["k"][0], self.VALUE)                              # the input is not changed

    def test_mask_values_deep_masks_a_bare_number_that_is_a_known_value_at_any_depth(self):       # plan 3 gap, closed in plan 6: mask_json already did, this walk did not
        forms = value_forms("482913")
        node = {"a": [{"otp": 482913, "n": 15, "f": 1.5, "t": True}, [482913, 7]], "482913": 482913, "ok": None}
        out = mask_values_deep(node, forms)
        self.assertEqual(out, {"a": [{"otp": "***", "n": 15, "f": 1.5, "t": True}, ["***", 7]], "***": "***", "ok": None})
        self.assertEqual(mask_values_deep(out, forms), out)                                         # a fixed point
        self.assertEqual(node["a"][0]["otp"], 482913)                                               # the input is not changed
        self.assertEqual(mask_values_deep({"x": 1.5, "y": 1}, value_forms("1234.5")), {"x": 1.5, "y": 1})
        self.assertEqual(mask_values_deep({"x": 1234.5, "y": 1}, value_forms("1234.5")), {"x": "***", "y": 1})
        self.assertEqual(mask_values_deep({"x": True, "y": 1}, value_forms("True")), {"x": True, "y": 1})      # a bool is never a known value
        self.assertEqual(mask_values_deep({"x": 12345}, value_forms("482913")), {"x": 12345})


    ROLE_SCOPE = type("DemoScope", (), {"roles": ({"name": "operator", "username": "${DQ_DEMO_USER}", "secret": "${DQ_DEMO_SECRET}"},), "targets": ()})()
    ROLE_ENV = {"DQ_DEMO_USER": "operator-demo", "DQ_DEMO_SECRET": "s3cr3t-demo-value"}

    def test_a_role_username_is_not_hidden_by_value_and_its_secret_is_(self):                         # the INTERFACE row of the masking lane (ruling: a username is skipped unless it is shaped like a credential)
        values = masking.secret_values(self.ROLE_SCOPE, self.ROLE_ENV)
        self.assertTrue(value_forms("s3cr3t-demo-value") <= values)
        self.assertFalse(value_forms("operator-demo") & values)
        self.assertEqual(mask_values('{"role": "operator-demo", "x": "s3cr3t-demo-value"}', values), '{"role": "operator-demo", "x": "***"}')
        self.assertEqual(mask_values("operator console", values), "operator console")
        every = {"name": "x", "user": "${A_USER}", "login": "${A_LOGIN}", "email": "${A_MAIL}", "account": "${A_ACCOUNT}", "Username": "${A_UPPER}", "password": "${A_PASSWORD}", "token": "${A_TOKEN}", "cookie": "${A_COOKIE}", "pin": "${A_PIN}"}
        scope = type("DemoScope", (), {"roles": (every,), "targets": ()})()
        environ = {"A_USER": "demo-user-one", "A_LOGIN": "demo-login-one", "A_MAIL": "jane.demo@example.test", "A_ACCOUNT": "demo-account-1", "A_UPPER": "demo-upper-one", "A_PASSWORD": "demo-password-1",
                   "A_TOKEN": "demo-token-1234", "A_COOKIE": "demo-cookie-1234", "A_PIN": "482913"}
        found = masking.secret_values(scope, environ)
        for name in ("A_USER", "A_LOGIN", "A_MAIL", "A_ACCOUNT", "A_UPPER"):
            self.assertFalse(value_forms(environ[name]) & found, name)                                # an identifier field is not hidden by value
        for name in ("A_PASSWORD", "A_TOKEN", "A_COOKIE", "A_PIN"):
            self.assertTrue(value_forms(environ[name]) <= found, name)                                # any other field of a role is

    def test_an_identifier_field_that_looks_like_a_credential_is_still_hidden(self):                  # an API key used as the user name of a Basic header
        key = "ak_live_0123456789abcdefghij"
        hexed = "0123456789abcdef0123456789abcdef"
        for value in (key, hexed, "Bearer abcdef12345", "token=abcdef12345", "a" * 20, "x" * 19 + "+"):
            scope = type("DemoScope", (), {"roles": ({"name": "r", "username": "${DQ_DEMO_USER}"},), "targets": ()})()
            self.assertTrue(value_forms(value) <= masking.secret_values(scope, {"DQ_DEMO_USER": value}), value)
        for value in ("operator-demo", "jane.demo@example.test", "a" * 19, "Jane Demo Account"):
            scope = type("DemoScope", (), {"roles": ({"name": "r", "username": "${DQ_DEMO_USER}"},), "targets": ()})()
            self.assertEqual(masking.secret_values(scope, {"DQ_DEMO_USER": value}), frozenset(), value)

    def test_an_ownership_token_is_hidden_by_value_as_before(self):
        target = type("DemoTarget", (), {"ownership": type("DemoOwnership", (), {"token": "${DQ_DEMO_OWNER}"})()})()
        scope = type("DemoScope", (), {"roles": (), "targets": (target,)})()
        self.assertTrue(value_forms("owner-demo-0001") <= masking.secret_values(scope, {"DQ_DEMO_OWNER": "owner-demo-0001"}))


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


class MaskingTails(unittest.TestCase):                                        # plan 4, task 2, D1 (plan 3 ledger 464, review focus 3)
    """Three shapes left their tail visible: a double-quoted value that holds `\\"`, a value continued over a backslash-newline, and URL user-info with an
    escaped space. Device logs and `adb shell` command lines carry passwords in all three."""

    def check(self, raw, secrets, kept=()):
        masked = mask_text(raw)
        for secret in secrets:
            self.assertNotIn(secret, masked, raw)
            self.assertNotIn(secret, mask_text_keep_refs(raw), raw)
        for word in kept:
            self.assertIn(word, masked, raw)
        self.assertEqual(mask_text(masked), masked, raw)                                       # a fixed point
        return masked

    def test_double_quoted_value_with_escaped_quote_is_masked_to_the_end(self):
        for raw, secrets, kept in (
                ('curl --password "ab\\"cd efghSECRET" http://x.example.test/', ("efghSECRET", "cd e"), ("http://x.example.test/",)),
                ('curl --password="ab\\"cd efghSECRET" -v', ("efghSECRET",), ("-v",)),
                ('tool --token "a\\"b\\"c SECRET9" next', ("SECRET9", "c SEC"), ("next",)),
                ('curl --api-key "x\\"y z\\" SECRET9" u', ("SECRET9",), (" u",)),
                ('curl -u "us\\"er:pa ssSECRET" u', ("ssSECRET",), (" u",)),
                ('tool PASSWORD="my \\"quoted\\" SECRET9" u', ("SECRET9", "quoted"), (" u",)),
                ('curl --cookie "a\\"b=SECRET123; c=d" u', ("SECRET123",), (" u",)),
                ('tool --secret "a\\\\" next', (), ("next",))):                  # an escaped backslash ends the string as the shell reads it
            self.check(raw, secrets, kept)
        self.assertEqual(mask_text('curl --password "ab\\"cd efghSECRET" http://x.example.test/'), "curl --password *** http://x.example.test/")

    def test_backslash_newline_continues_a_secret_value(self):
        for raw, secrets, kept in (
                ("curl --token abcdefSECRET\\\nghijklTAIL next", ("ghijklTAIL",), ("next",)),
                ("curl --token abcdefSECRET\\\r\nghijklTAIL next", ("ghijklTAIL",), ("next",)),
                ("TOKEN=abcdefSECRET\\\nghijklTAIL next", ("ghijklTAIL",), ("next",)),
                ("tool --password a\\\nb\\\nc\\\nTAIL9 next", ("TAIL9",), ("next",)),
                ("curl -u user:pa\\\nssTAIL9 next", ("ssTAIL9",), ("next",)),
                ('curl --password "ab\\\ncdTAIL9" next', ("cdTAIL9",), ("next",)),
                ('PASSWORD="ab\\\ncdTAIL9" next', ("cdTAIL9",), ("next",)),
                ("Authorization: Bearer abcdef\\\nTAIL9\nnext: visible", ("TAIL9",), ("next: visible",)),
                ("token: abcdefSECRET\\\nghijklTAIL\nnext: visible", ("ghijklTAIL",), ("next: visible",))):
            self.check(raw, secrets, kept)
        self.assertEqual(mask_text("curl --token abcdefSECRET\\\nghijklTAIL next"), "curl --token *** next")

    def test_a_backslash_before_a_line_that_is_not_a_continuation_stays_a_line_end(self):
        self.assertEqual(mask_text("token: abc\\\\\nnext: visible"), "token: ***\nnext: visible")       # an escaped backslash, then a real line end
        self.assertEqual(mask_text("TOKEN=abcdef\nnext x"), "TOKEN=***\nnext x")

    def test_url_userinfo_with_an_escaped_space_is_masked(self):
        for raw, secrets, kept in (
                ("curl https://user:pa\\ ssSECRET@host.example.test/p", ("ssSECRET", "user:pa"), ("@host.example.test/p",)),
                ("curl https://us\\@er:passSECRET@host.example.test/p", ("passSECRET", "er:pass"), ("@host.example.test/p",)),
                ("psql postgresql://u:p\\ w\\ ssSECRET@db.example.test/x", ("ssSECRET",), ("@db.example.test/x",)),
                ("curl https://user:pa\\\nssSECRET@host.example.test/p", ("ssSECRET",), ("@host.example.test/p",)),
                ("git clone ssh://git:to\\ ken9@host.example.test/r.git", ("ken9",), ("@host.example.test/r.git",)),
                ("wss://a\\ b:cSECRET9@h.example.test", ("SECRET9",), ("@h.example.test",))):
            masked = self.check(raw, secrets, kept)
            self.assertIn("://***@", masked)
        self.assertEqual(mask_text("curl https://user:pa\\ ssSECRET@host.example.test/p"), "curl https://***@host.example.test/p")

    def test_a_password_that_ends_in_a_backslash_is_still_masked(self):               # fix round 1, item 2: the old reading ended user-info at the first `@`
        for raw, want in (("curl https://user:SECRETxyz9\\@host.example.test/p", "curl https://***@host.example.test/p"),
                          ("https://a\\@b.test/c", "https://***@b.test/c"), ("git clone ssh://git:tok9SECRET\\@h.example.test/r.git", "git clone ssh://***@h.example.test/r.git"),
                          ("curl https://us\\@er:passSECRET@host.example.test/p", "curl https://***@host.example.test/p")):
            self.assertEqual(mask_text(raw), want, raw)
            self.assertEqual(mask_text(mask_text(raw)), mask_text(raw), raw)
            self.assertNotIn("SECRET", mask_text_keep_refs(raw), raw)

    def test_backslash_crlf_continues_user_info(self):                                  # fix round 1, item 6
        for raw in ("curl https://user:ab\\\r\nSECRET@host.example.test/p", "curl https://user:ab\\\nSECRET@host.example.test/p",
                    "curl https://user:a\\\r\nb\\\r\nSECRET@host.example.test/p"):
            masked = mask_text(raw)
            self.assertNotIn("SECRET", masked, raw)
            self.assertEqual(masked, "curl https://***@host.example.test/p", raw)

    def test_the_ordinary_shapes_stay_as_they_were(self):
        for raw in ("curl https://host.example.test/a@b", "curl https://host.example.test/p?x=1 --user-agent x", "see https://example.test\\ now",
                    "tool --password", "echo hello world", "ssh://host.example.test/r.git"):
            self.assertEqual(mask_text(raw), raw, raw)
        self.assertEqual(mask_text("https://u:p@h.example.test"), "https://***@h.example.test")
        self.assertEqual(mask_text("curl --password 'a b' next"), "curl --password *** next")
        self.assertEqual(mask_text('curl --password "a b" next'), "curl --password *** next")

    def test_the_user_info_fallback_is_linear(self):                                    # fix round 1: two alternatives, each one scan
        for text in ("https://u" + "\\@" * 200000, "https://u" + "\\@x" * 100000 + "/", "https://" + "a\\\r\n" * 100000, "https://" + "\\" * 300000,
                     ("https://a" + "\\") * 100000, "https://" + "\\@" * 100000 + "/p", "x://" * 100000):
            start = time.process_time()
            mask_text(text)
            self.assertLess(time.process_time() - start, 10.0, text[:24])

    def test_the_new_readers_are_linear(self):
        for text in ("curl --password " + '"' + '\\"' * 200000, "curl --password " + '"a\\"' * 100000, "tool --token " + "\\\n" * 200000,
                     "tool --token " + "a\\\n" * 150000 + "'", "x=" + '"\\"' * 200000, "https://" + "\\ " * 200000, "https://u" + "\\@" * 200000,
                     ("https://a" + "\\ ") * 50000, "https://" * 50000 + "\\ " * 50000, "token: " + "\\\n" * 200000, "token: " + "a\\\r\n" * 100000,
                     "--password " + '"' * 200000, "--password " + '"a ' * 100000, "https://" + "\\/" * 200000):
            start = time.process_time()
            mask_text(text)
            self.assertLess(time.process_time() - start, 10.0, text[:24])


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



class StructuredMode(unittest.TestCase):
    """`mask_text_structured`: the mode the output of `remote.py exec` is cleaned with. The default `mask_text` stays as it was (it hides a number, an object and the rest of a line);
    the structured mode never breaks the shape of a JSON document: only the inside of a string is masked."""
    DOC = FIXTURES / "remote/openapi-demo.json"

    def test_numbers_booleans_and_null_after_a_sensitive_key_are_kept_in_exec_output_only(self):
        numbers = ('"token_budget": 12000,', '  "token_budget": 12000', '"token_budget": -1.5e3,', '{"token_budget": 8000000, "x": y}', '{"x": 1, "max_tokens": -3, "y": z}')      # JSON syntax: a double-quoted key, a colon, a bare number
        for line in numbers:
            self.assertEqual(mask_text_structured(line), line, line)
            self.assertNotEqual(mask_text(line), line, line)                  # the default mode is unchanged: it masks the same line
        for line, want in (("export TOKEN=12345678901234", "export TOKEN=***"), ("TOKEN_BUDGET=8000000", "TOKEN_BUDGET=***"), ("token_budget: 12000", "token_budget: ***"),
                           ("token_budget = 12000", "token_budget = ***"), ("max_tokens=-3", "max_tokens=***"), ("pin: 123456\nsecret: 99999999", "pin: 123456\nsecret: ***"),
                           ("session_ttl: 3600,", "session_ttl: ***")):
            self.assertEqual(mask_text_structured(line), want, line)           # in text, a number after a secret-named name is a value, as it always was
        for line in ('"cookie_secure": true,', '"password_hint": null', '"secret_flag": false'):
            self.assertEqual(mask_text_structured(line), line, line)
        self.assertEqual(mask_text('"token_budget": 12000,'), '"token_budget": ***,')               # the pinned default
        self.assertEqual(mask_text_structured('"token_budget": "12000",'), '"token_budget": "***",')       # a quoted number is a string: masked
        self.assertEqual(mask_text_structured("token_budget: 12000abc"), "token_budget: ***")

    def test_a_masked_json_string_stays_a_quoted_string(self):
        for raw, want in (('  "api_key": "demo-key-value-1234",', '  "api_key": "***",'),
                          ('{"password": "a\\"b", "n": 1}', '{"password": "***", "n": 1}'),
                          ('{"token": "", "x": "y"}', '{"token": "***", "x": "y"}'),
                          ('{"a": {"secret": "s3cr3tvalue"}, "b": ["x", "y"]}', '{"a": {"secret": "***"}, "b": ["x", "y"]}')):
            self.assertEqual(mask_text_structured(raw), want, raw)
            if want.startswith("{"):
                json.loads(want)

    def test_every_string_inside_a_secret_named_array_or_object_is_masked_across_lines(self):
        text = '{\n  "bearerAuth": {\n    "type": "http",\n    "password": "hunter2hunter2"\n  },\n  "cookies": [\n    {"sessionid": "abc"}\n  ],\n  "auth": []\n}\n'
        out = mask_text_structured(text)
        self.assertEqual(json.loads(out), {"bearerAuth": {"type": "***", "password": "***"}, "cookies": [{"sessionid": "***"}], "auth": []})
        self.assertNotIn("hunter2", out)
        self.assertEqual(mask_text('"bearerAuth": {"type": "http"}'), '"bearerAuth": ***')
        for text in ("auth: []", "auth: {}"):                                                               # an empty one holds nothing
            self.assertEqual(mask_text_structured(text), text.replace("[]", "***").replace("{}", "***"))
        self.assertEqual(mask_text_structured("api_keys: [sk-demo-aaaa, sk-demo-bbbb] tail"), "api_keys: ***")             # a list on the line itself is a value

    def test_a_number_after_a_single_quoted_key_is_a_value(self):                                        # re-review of T5, I-C
        for line, want in (("{'token': 12345678901234, 'x': 1}", "{'token': ***, 'x': 1}"), ("'password': 998877", "'password': ***"), ("{'max_tokens': -3, 'x': y}", "{'max_tokens': ***, 'x': y}"),
                           ("{'token_budget': 8000000}", "{'token_budget': ***}")):
            self.assertEqual(mask_text_structured(line), want, line)
            self.assertEqual(mask_text_structured(line), mask_text(line), line)                            # the same as the default mode
        self.assertEqual(mask_text_structured('"token_budget": 8000000,'), '"token_budget": 8000000,')

    def test_a_small_count_after_a_plural_stem_name_is_kept(self):                                    # the INTERFACE row of the masking lane: at most 4 digits, after `keys`, `tokens`, `sessions` or `cookies`
        for line in ("MAX_ACTIVE_KEYS = 5", "max_tokens: 4096", "sessions=12", "n_cookies: 0", "max_sessions: 9999", "MAX_KEYS=5,", "  max_tokens:   4096  ", "\tkeys: 7"):
            self.assertEqual(mask_text(line), line, line)
            self.assertEqual(mask_text_structured(line), line, line)
        for line, want in (("TOKEN_BUDGET=8000000", "TOKEN_BUDGET=***"), ("keys: 1234567", "keys: ***"), ("max_tokens=-3", "max_tokens=***"), ("api_key: 12345", "api_key: ***"),
                           ("max_tokens: 16384", "max_tokens: ***"), ("secrets=3", "secrets=***"), ("passwords: 4", "passwords: ***"), ("max_keys: 12abc", "max_keys: ***"), ("max_keys: 1.5", "max_keys: ***"),
                           ("token=5", "token=***"), ("max_tokens: 5 6", "max_tokens: ***"), ("MAX_KEYS = 0x10", "MAX_KEYS = ***"), ("keys: +5", "keys: ***")):
            self.assertEqual(mask_text(line), want, line)
            self.assertEqual(mask_text_structured(line), want, line)
            self.assertEqual(mask_text_structured(want), want, line)                                   # a fixed point
        text = "MAX_ACTIVE_KEYS = 5\nTOKEN_BUDGET=8000000\nsessions=12\nsecrets=3"
        self.assertEqual(mask_text_structured(text), "MAX_ACTIVE_KEYS = 5\nTOKEN_BUDGET=***\nsessions=12\nsecrets=***")
        state, shown = [], []
        for line in text.split("\n"):
            shown.append(mask_text_structured(line + "\n", state))
        self.assertEqual("".join(shown), "MAX_ACTIVE_KEYS = 5\nTOKEN_BUDGET=***\nsessions=12\nsecrets=***\n")

    def test_a_quote_left_open_after_a_secret_name_is_not_carried_over_a_blank_line(self):          # the documented limit of the base masker (references/remote.md): a decision to change it, not a side effect
        for text in ('token: "abc\\\n\nsecond"', 'token: "abc\nsecond"'):                              # a backslash that continues the value over a blank line, and the plain open quote
            for how, out in (("text", mask_text(text)), ("structured", mask_text_structured(text))):
                self.assertTrue(out.startswith('token: "***'), (how, out))
                self.assertTrue(out.endswith('second"'), (how, out))                                  # what follows the line with the open quote prints as it is
            state, shown = [], []
            for line in text.split("\n"):
                shown.append(mask_text_structured(line + "\n", state))
            self.assertTrue("".join(shown).endswith('second"\n'), shown)                              # one line at a time, as `remote.py exec` feeds it
        self.assertEqual(mask_text('token: "abc\nsecond"'), 'token: "***\nsecond"')                  # a multi-line quoted secret that is no PEM block is not hidden whole

    PROBES = {
        "tokens": ('tokens: [\n  "k1k1k1k1",\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        "api_keys": ('api_keys: [\n  "k1k1k1k1"\n]', ("k1k1",)),
        "secret =": ('secret = {\n "user": "bobbob",\n "pw": "hunter2hunter2"\n}', ("bobbob", "hunter2")),
        "label": ("session cookies: " + json.dumps([{"name": "sidsid", "value": "s3cr3tvalue"}], indent=2), ("sidsid", "s3cr3tvalue")),
        "jsonc": ('"api_keys": [ // secrets\n  "k1k1k1k1",\n  "k2k2k2k2"\n],', ("k1k1", "k2k2")),
        "arrow": ('"api_keys": [ <- list\n  "k1k1k1k1"\n]', ("k1k1",)),
        "known number": ('"token_list": [***,\n  "k1k1k1k1"\n]', ("k1k1",)),                                 # `[482913,` after the value pass: a text line
        "comment line inside": ('api_keys: [\n  "k1k1k1k1",\n  // a note about it, do not print it\n  "k2k2k2k2"\n]', ("k1k1", "k2k2", "note")),
    }

    def test_a_text_line_that_opens_a_secret_named_bracket_hides_the_lines_that_follow_it(self):         # re-review of T5, C-A
        for name, (opener, secrets) in self.PROBES.items():
            document = opener + "\nafter: plain line\n" + json.dumps({"x": "plain"})
            out = mask_text_structured(document)
            for leaked in secrets:
                self.assertNotIn(leaked, out, name)
            self.assertTrue(out.endswith('\nafter: plain line\n{"x": "plain"}'), (name, out))              # outside the bracket, a line still prints
            lines, state, shown = document.split("\n"), [], []                                           # one line at a time with one state, as `remote.py exec` does
            for line in lines:
                shown.append(mask_text_structured(line, state))
            piecewise = "\n".join(shown)
            for leaked in secrets:
                self.assertNotIn(leaked, piecewise, name)
            self.assertTrue(piecewise.endswith('\nafter: plain line\n{"x": "plain"}'), (name, piecewise))
            self.assertEqual(state, [], name)                                                            # every bracket was closed
            self.assertEqual(mask_text_structured(out), out, name)                                       # a fixed point

    def test_a_text_line_inside_a_secret_bracket_prints_no_word_and_a_quote_that_does_not_close_stays_inside(self):
        def line_by_line(text):                                                                           # what `remote.py exec` does: one line at a time, one state
            state = []
            return "\n".join(mask_text_structured(line, state) for line in text.split("\n")), state
        out, state = line_by_line('api_keys: [\n  sk-demo-aaaa1111, "unclosed ]\n  sk-demo-bbbb2222\n]\nplain')
        self.assertNotIn("sk-demo", out)
        self.assertEqual((out, state), ('api_keys: ***\n  ***\n  ***\n***\n***', [True, 3]))          # the quote is carried to the next lines (as `mask_text` does): nothing after it is printed
        out, state = line_by_line('secret = {\n  a = [1, 2]  # note ]\n  b = c\n}\nplain')
        self.assertEqual((out, state), ('secret = ***\n  ***[]\n  ***\n}\nplain', []))
        out, state = line_by_line('api_keys: [\n  "x"\n  more')                                          # never closed: everything after it stays hidden
        self.assertEqual((out, state), ('api_keys: ***\n  "***"\n  ***', [True]))

    OPENERS = {                                                                                          # re-review of T5 round 2: an opener behind a comment, a quote or an apostrophe
        "hex colour": ("secret = {\n  color: #fff, list: [\n    \"k1k1k1k1\"\n  ]\n  \"pw\": \"hunter2hunter2\"\n}", ("k1k1", "hunter2")),
        "url": ("secret = {\n  url: http://x, list: [\n    \"k1k1k1k1\"\n  ]\n  \"pw\": \"hunter2hunter2\"\n}", ("k1k1", "hunter2")),
        "apostrophe": ("secret = {\n  it's: [\n    \"k1k1k1k1\"\n  ]\n  \"pw\": \"hunter2hunter2\"\n}", ("k1k1", "hunter2")),
        "apostrophe in a list": ('api_keys: [\n  it\'s here [\n  "k1k1k1k1"\n  ]\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        "apostrophe then quote": ('api_keys: [\n  it\'s here [ and \'more\'\n  "k1k1k1k1"\n  ]\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        "block comment": ('secret = {\n  /* keep */ list: [\n    "k1k1k1k1"\n  ]\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        "comment then opener": ('secret = {\n  a = 1 // note\n  list: { # and [\n    "k1k1k1k1"\n  }\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        "quoted brackets": ('api_keys: [\n  note "[x]" here\n  "k1k1k1k1"\n]', ("k1k1",)),
        "quoted brackets, closer inside": ('api_keys: [\n  note "[x]" and "]" here\n  "k1k1k1k1"\n  ]\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        "double quote in prose": ('api_keys: [\n  say "hi [ there\n  "k1k1k1k1"\n  ]\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
    }

    PRINTS_AFTER = ("hex colour", "url", "block comment", "quoted brackets, closer inside")                                                # a line after the entry prints only when no quote or counted-out closer is left over

    @staticmethod
    def piecewise(text, ending="\n"):
        """What `remote.py exec` does: each line with its newline through one `state`, and the newline put back when the scrub took it with an unclosed bracket."""
        state, out = [], []
        for line in text.split(ending):
            piece = mask_text_structured(line + ending, state)
            out.append(piece if piece.endswith("\n") else piece + "\n")
        return "".join(out), state

    def test_an_opener_behind_a_comment_a_colour_a_url_or_an_apostrophe_still_opens_a_level(self):
        for name, (document, secrets) in self.OPENERS.items():
            out, state = self.piecewise(document + "\nafter: plain line\n" + json.dumps({"x": "plain"}))
            for leaked in secrets:
                self.assertNotIn(leaked, out, name)
            if name in self.PRINTS_AFTER:
                self.assertTrue(out.endswith('\nafter: plain line\n{"x": "plain"}\n'), (name, out))
                self.assertEqual(state, [], name)
            else:                                                                                        # an opener in a quote or a comment counts, its closer does not, an open quote is carried: more is hidden, never less
                self.assertNotIn("plain line", out, name)

    def test_a_closer_counts_only_outside_a_quote_and_before_a_comment_marker(self):
        out, state = self.piecewise('api_keys: [\n  a "]" b\n  "k1k1k1k1"\n]\nplain')                 # the `]` in the quote closes nothing: "k1k1k1k1" is still inside
        self.assertNotIn("k1k1", out)
        self.assertEqual(state, [])
        out, state = self.piecewise('api_keys: [\n  a "[" b\n  "k1k1k1k1"\n]\nplain')                 # an opener in a quote counts, so the one `]` closes only one of two levels
        self.assertEqual((state, "plain" in out.replace("plain\n", "", 1)), ([True], False))
        out, state = self.piecewise('api_keys: [\n  http://x ]\n  "k1k1k1k1"\n]\n')                      # a `//` ends what is counted on that line: the `]` after it stays open
        self.assertNotIn("k1k1", out)
        out, state = self.piecewise('secret = {\n  a = [1, 2]\n  "k1k1k1k1"\n}\nplain')               # a bracket pair on one line opens and closes one level
        self.assertEqual((state, "k1k1" in out), ([], False))
        self.assertTrue(out.endswith("}\nplain\n"))

    OPENER_QUOTES = ("api_keys: [ it's", "secret = { don't", '"api_keys": [ // we don\'t log', 'secret = { "', "tokens: [ // don't")        # re-review of T5 round 3: a quote left open on the opener line
    CLOSER_LINES = ("  x ]", "]", "  y }", "}")
    SECRET_LINES = ('  "k2k2k2k2"', "  pw: hunter2hunter2", '  "pw": "hunter2hunter2"')
    MARKERS = ("k2k2k2k2", "hunter2hunter2")

    def carried_documents(self):
        yield "review probe 1", ["api_keys: [ it's", "  foo ]", '  "k2k2k2k2"', "]"]
        yield "review probe 2", ["secret = { don't", "  a: [", "  b ]", "  c ]", "  pw: hunter2hunter2", "}"]
        for opener in self.OPENER_QUOTES:                                                                # each opener is followed by an unbalanced closer line and then a secret line
            for closer in self.CLOSER_LINES:
                for secret in self.SECRET_LINES:
                    yield "%s | %s | %s" % (opener, closer, secret), [opener, closer, secret, "]", "}", "after: plain line"]

    def test_an_open_quote_on_the_opener_line_is_carried(self):
        for name, lines in self.carried_documents():
            text = "\n".join(lines)
            by_line_state = []
            shown_by = {"whole text": mask_text_structured(text), "line + newline": self.piecewise(text)[0],
                        "line": "\n".join(mask_text_structured(line, by_line_state) for line in lines)}      # one state, the line with and without its newline
            for how, shown in shown_by.items():
                for marker in self.MARKERS:
                    self.assertNotIn(marker, shown, (name, how, shown))
            self.assertEqual(mask_text_structured(shown_by["whole text"]), shown_by["whole text"], name)       # a fixed point

    def test_the_opener_line_pushes_its_open_quote_on_top_of_its_brackets(self):
        for opener, want in (("api_keys: [ it's", [True, 2]), ('secret = { "', [True, 3]), ("tokens: [ // don't", [True, 2]), ("secret = { [ it's", [True, True, 2]),
                             ('"api_keys": [ // we don\'t log', [True, 2])):
            for text in (opener, opener + "\n"):
                state = []
                mask_text_structured(text, state)
                self.assertEqual(state, want, text)
        for text, want in (("secret = {", [True]), ("api_keys: [ 'a' ] and 'b'\n", []), ("it's a note\nplain\n", [])):          # no quote left open, or no secret-named bracket: nothing is carried
            state = []
            mask_text_structured(text, state)
            self.assertEqual(state, want, text)

    def test_a_hidden_line_prints_one_mask_not_two(self):
        out, state = self.piecewise("api_keys: [ it's\n  foo\n  bar baz\n  qux")
        self.assertEqual((out, state), ("api_keys: ***\n  ***\n  ***\n  ***\n", [True, 2]))
        for stack in ([True, 2], [True, 3], [True, True, 2]):                                                 # a carried quote on top: the empty piece after the newline prints nothing
            state = list(stack)
            self.assertEqual(mask_text_structured("  a b\n", state), "  ***\n", stack)
            self.assertEqual(state, stack)
            self.assertEqual(mask_text_structured("\n", list(stack)), "***\n", stack)                          # a blank line inside the quote is one hidden line
        out, state = self.piecewise('api_keys: [\n  "x"\n  it\'s here\n  more\n  stuff\n]\nplain')
        self.assertEqual(out, 'api_keys: ***\n  "***"\n  ***\n  ***\n  ***\n***\n***\n')                         # one output line for each of the seven input lines; the quote stays open to the end

    def test_a_continued_closing_line_hides_the_next_line(self):
        for name, lines, want in (
            ("closing line", ["api_keys: [", '  "a"', "]\\", "  pw: hunter2hunter2", "plain"], "plain"),
            ("closing line with a comment", ["api_keys: [", "  foo", "  x ] // done \\", "  pw: hunter2hunter2", "plain"], "plain"),
            ("a chain", ["api_keys: [", "  foo", "]\\", "  a \\", "  pw: hunter2hunter2", "plain"], "plain"),
            ("opener and closer on one line", ["api_keys: [ x ]\\", "  pw: hunter2hunter2", "plain"], "plain"),
            ("opener and closer on one line, then a chain", ["api_keys: { x: 1 } \\", "  a \\", "  pw: hunter2hunter2", "plain"], "plain"),
            ("a nested entry", ["secret = {", "  inner: [", "    foo", "  ]\\", "  pw: hunter2hunter2", "}", "plain"], "plain"),
            ("a hidden line inside the entry", ["api_keys: [", "  foo \\", "  pw: hunter2hunter2", "]", "plain"], "plain"),
            ("an even run is no continuation", ["api_keys: [", "  foo", "]\\\\", "  visible: yes", "plain"], "  visible: yes\nplain"),
            ("a blank line ends the chain", ["api_keys: [", "  foo", "]\\", "", "plain"], "plain"),
        ):
            for ending in ("\n", "\r\n"):
                shown, state = self.piecewise(ending.join(lines), ending)
                self.assertNotIn("hunter2hunter2", shown, (name, ending, shown))
                self.assertTrue(shown.replace("\r", "").endswith("\n" + want + "\n"), (name, ending, shown))
                self.assertEqual(state, [], (name, ending))
            whole = mask_text_structured("\n".join(lines))
            self.assertNotIn("hunter2hunter2", whole, name)
            self.assertTrue(whole.endswith("\n" + want), (name, whole))

    CONTINUED_OPENERS = (                                                                                  # fix round 1 of T5b: the continued line opens an entry of its own
        ("token=\\", '"api_keys": [', '  "k2k2k2k2"', "]"),
        ("TOKEN=\\", "'secret': {", '  "pw": "hunter2hunter2"', "}"),
        ("api_keys: [", '  "a"', "]\\", "secret = {", "  pw: hunter2hunter2", "}"),
        ("api_keys: [", "]\\", "api_keys: [", '  "k2k2k2k2"', "]"),
        ("api_keys: [", "]\\", "'tokens': [", '  "k2k2k2k2"', "]"),
        ("api_keys: [", "]\\", '"secret": {', '  "pw": "k2k2k2k2"', "}"),
        ("api_keys: [", "]\\", '"k": "v", "api_keys": [', '  "k2k2k2k2"', "]"),
        ("api_keys: [", "] // c \\", '"api_keys": [', '  "k2k2k2k2"', "]"),
        ("api_keys: [", "x ]\\", '"api_keys": [', '  "k2k2k2k2"', "]"),
        ("api_keys: [ x ]\\", "tokens: [", "  k2k2k2k2", "]"),
    )

    @staticmethod
    def per_call(lines, per, ending="\n"):
        """Several lines per call with one shared `state`: how a pipe may cut the output."""
        state, out = [], []
        for start in range(0, len(lines), per):
            chunk = ending.join(lines[start:start + per]) + ending
            out.append(mask_text_structured(chunk, state))
        return "".join(out)

    def test_a_continued_line_outside_a_bracket_counts_its_own_openers(self):
        for lines in self.CONTINUED_OPENERS:
            for ending in ("\n", "\r\n"):
                text = ending.join(lines)
                for how, shown in (("whole", mask_text_structured(text)), ("1", self.per_call(lines, 1, ending)),
                                   ("2", self.per_call(lines, 2, ending)), ("3", self.per_call(lines, 3, ending))):
                    for leaked in ("k2k2k2k2", "hunter2hunter2"):
                        self.assertNotIn(leaked, shown, (lines, ending, how, shown))
            shown, state = self.piecewise("\n".join(lines) + "\nafter: plain line\n{\"x\": \"plain\"}")       # a continued line that opens a bracket outside an entry hides what follows (fix round 2)
            for leaked in ("k2k2k2k2", "hunter2hunter2"):
                self.assertNotIn(leaked, shown, lines)

    CONTINUED_QUOTES = (                                                                                   # the differential of fix round 1: a quote left open on a continued line outside an entry
        ["'tokens': [ x", "after: plain", "}\\", "  it's here", '"secret": {', "  it's here", '], {"a": "k8k8k8k8"}', "[1, 2]", "[1, 2] k8k8k8k8"],
        ["TOKEN=\\", 'secret = [ "', 'secret = [ " here', "plain", "  x \\", "} y", "x ] z", "} k8k8k8k8", 'secret = [ "'],
        ["token=\\", "  it's here", "password: (", "}\\", "tokens: [ it's", "token: abc\\", "} k8k8k8k8", "#fff k8k8k8k8"],
    )

    def test_a_quote_left_open_on_a_continued_line_outside_an_entry_hides_the_rest(self):                   # the base may or may not read it as inside an entry: the safe side is to hide what follows
        for lines in self.CONTINUED_QUOTES:
            for ending in ("\n", "\r\n"):
                for how, shown in (("whole", mask_text_structured(ending.join(lines))), ("1", self.per_call(lines, 1, ending)),
                                   ("2", self.per_call(lines, 2, ending)), ("3", self.per_call(lines, 3, ending))):
                    self.assertNotIn("k8k8k8k8", shown, (lines, ending, how, shown))

    ROUND2 = {                                                                                             # fix round 2 of T5b: every document is hidden by `mask_text` at 56fbd048
        "continued quote inside a non-secret brace": (["{", "token: abc\\", "  it's", "secret: [ ' ]", "hunter2hunter2"], "hunter2hunter2"),
        "continued quote inside a non-secret bracket": (["[", "token: abc\\", "  it's", "secret: [ ' ]", "hunter2hunter2"], "hunter2hunter2"),
        "continued quote inside a non-secret object with a pair": (["{", '  "a": 1,', "token: abc\\", "  it's", "secret: [ ' ]", "hunter2hunter2"], "hunter2hunter2"),
        "continued line that is no opener but holds a brace": (["TOKEN=\\", "{", '] "', 'secret = { "', "]]", "hunter2hunter2"], "hunter2hunter2"),
        "closing line that leaves a quote open": (["api_keys: [ Zq0x646Y", "] 'Zq1x871Y", "api_keys: [ it's ]Zq2x517Y", "name: Zq6x444Y"], "Zq6x444Y"),
        "closing line with a quote after a nested record": (["secret = {", '  { "pw": "Zq3x159Y" }', ']  "Zq4x921Y', 'secret = [ " ]Zq7x711Y', "  pw: Zq8x508Y"], "Zq8x508Y"),
        "a header whose backslash stays in the output": (["Authorization: Bearer abc123abc123\\", "#fff hunter2hunter2"], "hunter2hunter2"),
        "a continued line after the opener holds the closer": (['secret = {\\', '] "Zq1z', "  // it's Zq2z", 'secret = [ " ]Zq3z', '} "Zq4z"', "  'Zq5z"], "Zq5z"),
        "a continued line after the opener holds a quote": (['token: [\\', "] 'Zq1z", '  {', "tokens: [ it's", 'x ]', ']', 'plain Zq6z', '], Zq7z', '  -d Zq8z \\'], "Zq8z"),
        "a credential line inside the entry before a continued closer": (['secret: [ # c', 'Authorization: Bearer Zq2z\\', ']]', '  "a": ["Zq4z"]', "x ] ' Zq5z", "token: 'Zq6z", '} Zq7z'], "Zq4z"),
        "a continued line with an even run of backslashes": (['Authorization: Bearer Zq0z\\', ']\\\\', '} Zq2z', '', '}\\', ' Zq5z'], "Zq2z"),
        "a credential line after the opener, then a continued closer": (['token: [\\', 'Authorization: Bearer Zq1z\\', '} Zq2z', '  "a": [', '} Zq4z', ']\\\\'], "Zq4z"),
        "a JSON string that opens an entry as text": (['"password: {token: ( "', ')plainZq0zAuthorization: Bearer: '], "Zq0z"),
        "a JSON string that opens an entry, then plain lines": (['"secret: [ "', 'Zq0z', 'after: plain'], "Zq0z"),
        "a JSON record whose string opens an entry": (['{"note": "api_keys: [ a"}', 'Zq0z', '{"x": 1}'], "Zq0z"),
        "a header with a space before the backslash": (["authorization: Bearer abc123abc123 \\", "#fff hunter2hunter2", "plain"], "hunter2hunter2"),
    }

    def every_feed(self, lines, ending="\n"):
        """The document whole (with and without the last line break) and 1, 2 and 3 lines per call, with one state."""
        fed = {"whole": mask_text_structured(ending.join(lines)), "whole+": mask_text_structured(ending.join(lines) + ending)}
        for per in (1, 2, 3):
            fed[str(per)] = self.per_call(lines, per, ending)
        return fed

    def test_a_state_that_may_differ_from_the_base_hides_the_rest_of_the_output(self):
        for name, (lines, marker) in self.ROUND2.items():
            for ending in ("\n", "\r\n"):
                fed = self.every_feed(lines, ending)
                for how, shown in fed.items():
                    self.assertNotIn(marker, shown, (name, ending, how, shown))

    def test_the_output_does_not_depend_on_how_the_text_is_cut_into_pieces(self):
        for name, (lines, _marker) in self.ROUND2.items():
            for ending in ("\n", "\r\n"):
                fed = self.every_feed(lines, ending)
                for how in ("1", "2", "3"):
                    self.assertEqual(fed[how], fed["whole+"], (name, ending, how))
        import random
        rnd = random.Random(20261222)
        pool = ["api_keys: [", "secret = {", "token=\\", "token: abc\\", "{", "[", '  "x"', "  pw: hunter2", "  it's", "]", "}", "]\\", "] 'q", '} "q', "plain", "", "#fff x", "Authorization: Bearer abc123abc123\\",
                "'tokens': [ it's", 'secret = [ "', '{"a": 1}', '{"a": ["b"]}', "x = [ 1 ]", "  ]\\"]
        for _ in range(400):
            lines = [rnd.choice(pool) for _ in range(rnd.randint(2, 8))]
            for ending in ("\n", "\r\n"):
                fed = self.every_feed(lines, ending)
                for how in ("1", "2", "3"):
                    self.assertEqual(fed[how], fed["whole+"], (lines, ending, how))

    # Round 3. A credential that the first passes of `mask_text` hide (`Bearer`, `Basic`, a secret flag, userinfo, a secret query value) can swallow the closer that is next to it, and then the base keeps the entry open to the end of the text.
    # Every marker `Zq<n>z` in these documents that `mask_text` at 56fbd048 hides must stay hidden in every feed; the tests check that the base does hide it (the rule is the base's, not a list of outputs).
    SWALLOWED_CLOSERS = (
        ["secret: [", "Bearer x]", "Zq0z"], ["api_keys: [", "  Basic dXNlcjpwYXNz]", "Zq0z"], ["secret: [", "  curl --token abcdef]", "Zq0z"], ["secret: [", "  --password=abcdef]]", "Zq0z"],
        ["secret: [", "  --cookie sid=abcdef]", "Zq0z"], ["secret: [", "  -u user:pass]", "Zq0z"], ["secret: {", "  Bearer abc}", "Zq0z"], ["secret: [", "--api-key abc]", "Zq0z"],
        ["token = {", "  -b sid=abc}", "Zq0z"], ["secret: [", "  ?token=abc]", "Zq0z"], ["secret: [", "  1,", "  Bearer abc]", "Zq0z"],
        ["secret: [", '  ["Bearer x"]', "Zq0z"], ["secret: [", '  ["--token abc"]', "Zq0z"], ["secret: [", "  Bearer x'", "  ]", "Zq0z"], ["secret: [[", "  Bearer x]]", "Zq0z"],
        ["secret: [", "  Bearer x]", "  Zq0z", "x Zq1z"], ["secret: [", "  Bearer x]", "Zq0z ]", "} Zq1z"])
    # What the base closes (or leaves alone): the same rule, and these must not start to leak either.
    CLOSED_BY_THE_BASE = (["secret: [", "pw: abc]", "Zq0z"], ["secret: [", "token=abc]", "Zq0z"], ["secret: [", "  -p abcdef]", "Zq0z"], ["secret: [", "--api-key abc ]", "Zq0z"], ["secret: [", "Bearer x ]", "Zq0z"], ["secret: [", "  https://u:p@host]", "Zq0z"])
    # A line that ends in a scheme word: `mask_text` reads the credential from the first token of the next line that is not blank (`\s+` crosses line breaks).
    TRAILING_SCHEME = (
        ["x: Bearer ", "Zq0z z"], ["Basic", "", "Zq0z"], ["Authorization: Bearer", "Zq0z"], ["see the Bearer", "  ", "\t", "Zq0z and more"], ["secret: [", "Bearer ", "Zq0z", "Zq1z"],
        ["secret: [", "  ]", "Basic ", "Zq0z]", "Zq1z"], ["x: Bearer", "Zq0z]", "Zq1z"], ["Bearer", "Zq0z}", "plain Zq1z"], ["api_keys: [", "  1,", "  Basic", "Zq0z]", "Zq1z"],
        ["Bearer \\", "Zq0z Bearer", "Zq1z"], ["BEARER\t", "Zq0z"], ["a: [", "b Basic", "Zq0z ]", "c: {", "Zq1z", "Zq2z"], ["secret: [", "  x Bearer", "Zq0z ]", "Zq1z"])

    def assert_the_base_hides_stay_hidden(self, lines):
        markers = [m for m in re.findall(r"Zq\d+z", "\n".join(lines))]
        hidden = [m for m in markers if m not in mask_text("\n".join(lines) + "\n")]
        for ending in ("\n", "\r\n"):
            for how, shown in self.every_feed(lines, ending).items():
                for marker in hidden:
                    self.assertNotIn(marker, shown, (lines, ending, how, marker, shown))
        return hidden

    def test_a_credential_that_swallows_the_closer_keeps_the_entry_open(self):                                    # round 3, finding 1
        for lines in self.SWALLOWED_CLOSERS:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)                            # the base does hide the marker: it is the rule
        for lines in self.CLOSED_BY_THE_BASE:
            self.assert_the_base_hides_stay_hidden(lines)

    EVEN_RUN_AFTER_A_CREDENTIAL = (['password: [', 'Bearer \\\\', 'pw]', 'Zq0z'], ['password: [', '  Basic \\\\', 'x]', 'Zq0z', 'Zq1z'])

    def test_an_even_run_of_backslashes_after_a_credential_continues_it(self):                                       # found by the fuzz with credential shapes in its tokens
        for lines in self.EVEN_RUN_AFTER_A_CREDENTIAL:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)

    ESCAPED_APOSTROPHE = (["Bearer x\\'tokens':Zq0z"], [" Bearer \\'tokens': [Zq0z"], ["secret = Bearer x\\'password': Zq0z"], ["Basic ab\\'secret' = Zq0z", "Zq1z"], ['Basic dXNlcg==\\"secret": [ ', "Zq0z"], ['Bearer x\\"token": {', "Zq0z", "Zq1z"], ['a Bearer x\\"api_keys = [', "  Zq0z"])

    def test_a_credential_in_a_text_line_does_not_take_an_escaped_quote_and_the_name_after_it(self):                        # found by the fuzz with credential shapes in its tokens
        for lines in self.ESCAPED_APOSTROPHE:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)

    # A continued line whose credential closes on the next line: the base hides what stands before it on the line too (a quote that a flag value opens, userinfo that the next line ends with `@`).
    CROSS_LINE_CREDENTIALS = (['-b s=a"tok = x Zq0z \\', 'b" y'], ['--token a"b Zq0z \\', 'c" y'], ['http://user:Zq0z\\', '@host'], ['x --password=a"b Zq0z \\', 'c"'], ['ok', '--cookie s="a Zq0z \\', 'b"', 'Zq1z'])
    # An entry that closes in the middle of a JSON-looking line and a secret-named pair that opens another after the closer: `mask_text` reads the rest of the line as text.
    OPENED_AFTER_THE_CLOSER = (['api_keys: [', '], "secret": {', 'Zq0z'], ['api_keys: [', '], "x_token": [', 'Zq0z'], ['api_keys: {', '}, "a": {"secret": [', 'Zq0z'], ['api_keys: [', '], "n": 1, "password": {"a": 1', 'Zq0z', 'Zq1z'])

    def test_a_credential_that_ends_on_the_next_line_hides_what_stands_before_it(self):                            # found by the fuzz with credential shapes in its tokens
        for lines in self.CROSS_LINE_CREDENTIALS:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)

    def test_a_pair_that_opens_an_entry_after_the_closer_of_another_hides_the_rest(self):                         # found by the fuzz with credential shapes in its tokens
        for lines in self.OPENED_AFTER_THE_CLOSER:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)
        self.assertEqual(self.per_call(["api_keys: [", "  \"a\",", "], \"name\": [1]", "plain"], 1), "api_keys: ***\n  \"***\",\n], \"***\": [1]\nplain\n")      # no secret-named pair after the closer: nothing more is hidden

    def test_a_line_that_ends_in_a_scheme_word_hides_the_first_token_of_the_next_line(self):                       # round 3, finding 3
        for lines in self.TRAILING_SCHEME:
            self.assertIn("Zq0z", self.assert_the_base_hides_stay_hidden(lines), lines)
        self.assertEqual(mask_text_structured("Bearer"), "Bearer")                                                   # nothing follows: nothing to hide
        self.assertEqual(mask_text_structured("Bearer\nplain\n"), "Bearer\n***\n")
        self.assertEqual(self.per_call(["a Bearer ", "", "tok", "ok"], 1), "a Bearer \n\n***\nok\n")                 # a blank line does not end the wait; the line after the hidden one is read as usual

    AUTHORIZATION_LINES = (                                                                                # `mask_text` hides an Authorization value to the end of the line, whichever separator follows the name
        "Authorization: Bearer abcdef1234 = k9k9k9k9", "Authorization: Bearer = k9k9k9k9", "Authorization = Bearer abcdef1234 k9k9k9k9", "Authorization=Bearer abcdef1234, k9k9k9k9",
        "Proxy-Authorization: Bearer abcdef1234 = k9k9k9k9", "Proxy-Authorization = Basic abcdef1234 k9k9k9k9", "Proxy-Authorization=Bearer = k9k9k9k9", "authorization:Bearer abcdef1234 ; k9k9k9k9",
        "-H 'Authorization: Bearer abcdef1234 k9k9k9k9' http://x", '-H "Authorization: Bearer abcdef1234 k9k9k9k9" -d y', "Authorization : Bearer abcdef1234 k9k9k9k9",
        "AUTHORIZATION: Basic abcdef1234 k9k9k9k9", "Authorization: Bearer *** k9k9k9k9", "Proxy-Authorization = Basic *** k9k9k9k9", "Authorization: *** k9k9k9k9")

    def test_an_authorization_value_is_hidden_to_the_end_of_the_line(self):                                    # fix round 2 addendum of T5b
        for line in self.AUTHORIZATION_LINES:
            for lines in ([line], ["before", line, "after"], [line, "after"]):
                for ending in ("\n", "\r\n"):
                    for how, shown in self.every_feed(lines, ending).items():
                        self.assertNotIn("k9k9k9k9", shown, (line, lines, ending, how, shown))
        self.assertEqual(mask_text_structured("Authorization: Bearer abcdef1234"), "Authorization: Bearer ***")       # a lone credential keeps its scheme word
        self.assertEqual(mask_text_structured("Authorization: Bearer *** \nplain"), "Authorization: Bearer *** \nplain")

    def test_a_json_line_that_closes_the_entry_keeps_no_string_after_the_closer(self):                   # the text masker hides the rest of the closing line
        out, state = self.piecewise('api_keys: [\n  "a"\n], {"x": "k3k3k3k3", "n": 5}\n{"y": "plain"}')
        self.assertEqual((out, state), ('api_keys: ***\n  "***"\n], {"***": "***", "***": 5}\n{"y": "plain"}\n', []))        # keys too, a number stays
        out, state = self.piecewise('{\n  "api_keys": [\n    "a"\n  ], "b": "k3k3k3k3"\n}')
        self.assertEqual(json.loads(out), {"api_keys": ["***"], "***": "***"})                              # a closer on a later line than its opener: still valid JSON
        self.assertEqual(mask_text_structured('{"api_keys": ["a"], "b": "plain"}'), '{"api_keys": ["***"], "b": "plain"}')        # a bracket that the line itself opens and closes: what follows stays

    def test_text_without_a_secret_entry_prints_as_before(self):                                          # no secret-named bracket: a quote or a backslash hides nothing
        for text in ("items: [\n  it's \\\n  next\n]\nplain", "echo hello \\\n  world", "a: 1\\\\\nb: 2", "name: x\\\nlabel: y", "say \"hi\nthere's\n[\n]", '{"a": ["b"]}\n  ],\nplain \\'):
            shown, state = self.piecewise(text)
            self.assertEqual(shown, text + "\n", text)
            self.assertEqual(mask_text_structured(text), text, text)
        self.assertEqual(self.piecewise("token: [\n  a\n]\nafter\nmore")[0], "token: ***\n  ***\n]\nafter\nmore\n")      # the same document with a secret-named opener: the lines after the entry print

    def test_a_pretty_printed_document_hides_lists_and_records_under_a_secret_key(self):                       # review of T5, Critical 2
        document = {"api_keys": ["sk-demo-aaaa1111", "sk-demo-bbbb2222"], "auth": {"token_list": ["tok-demo-1111", "tok-demo-2222"], "data": {"deep": ["deep-demo-3333"]}},
                    "cookies": [{"name": "sid", "value": "s3cr3tvalue", "httpOnly": True, "maxAge": 300}], "route": "GET /api/session:", "token_budget": 12000,
                    "x-checks": {"object_level_authorization": "passed"}, "items": ["plain", {"label": "kept"}]}
        for indent in (2, 4, None):
            out = mask_text_structured(json.dumps(document, indent=indent))
            for leaked in ("sk-demo", "tok-demo", "deep-demo", "s3cr3tvalue", '"sid"'):
                self.assertNotIn(leaked, out, (indent, leaked))
            self.assertEqual(json.loads(out), {"api_keys": ["***", "***"], "auth": {"token_list": ["***", "***"], "data": {"deep": ["***"]}},
                                               "cookies": [{"name": "***", "value": "***", "httpOnly": True, "maxAge": 300}], "route": "GET /api/session:", "token_budget": 12000,
                                               "x-checks": {"object_level_authorization": "passed"}, "items": ["plain", {"label": "kept"}]}, indent)
        self.assertEqual(mask_text_structured(json.dumps(document, indent=2) + "\nplain line\n" + json.dumps({"after": "text"})),
                         mask_text_structured(json.dumps(document, indent=2)) + "\nplain line\n" + json.dumps({"after": "text"}))         # the brackets are closed: what follows is not inside

    def test_a_route_that_ends_in_a_colon_keeps_the_json_valid(self):
        for raw in ('{"route": "GET /api/session:", "n": 1}', '{"route": "GET /session:", "next": "x"}', '{"route": "GET /api/auth:", "n": 2}', '{"summary": "token: ", "b": 1}', '{"a": "key=", "b": 1}',
                    '{"path": "/v1/things/{id}:cancel", "n": 1}'):
            self.assertEqual(len(json.loads(mask_text_structured(raw))), len(json.loads(raw)), raw)
        for raw in ('  "route": "GET /api/session:",', '  "route": "GET /api/auth:"', '  "summary": "token: ",'):
            self.assertEqual(mask_text_structured(raw), raw, raw)
        self.assertEqual(json.loads(mask_text_structured('{"path": "/v1/session:cancel", "n": 1}'))["path"], "/v1/session:***")      # a value after the colon is still a value, inside its string
        self.assertEqual(mask_text_structured('  "route": "GET /api/session:",'), '  "route": "GET /api/session:",')
        self.assertEqual(mask_text_structured('{"route": "GET /session:", "next": "x"}'), '{"route": "GET /session:", "next": "x"}')

    def test_prose_bearer_loses_only_the_credential(self):
        self.assertEqual(mask_text_structured("Send the header Authorization: Bearer demo-bearer-value-abc123 and retry."),
                         "Send the header Authorization: ***")                                # an Authorization value runs to the end of the line, as in `mask_text`
        self.assertEqual(mask_text_structured('  "description": "Use Authorization: Bearer demo-bearer-value-abc123 on every call.",'),
                         '  "description": "Use Authorization: ***",')
        self.assertEqual(mask_text_structured("Authorization: Basic dXNlcjpwYXNzd29yZA=="), "Authorization: Basic ***")
        self.assertEqual(mask_text_structured("curl -H 'Authorization: Bearer demo-bearer-value-abc123' https://notes.example.test/notes/7"),
                         "curl -H 'Authorization: Bearer ***' https://notes.example.test/notes/7")
        self.assertEqual(mask_text_structured('Authorization: Digest username="u", response="r"'), "Authorization: ***")
        self.assertEqual(mask_text("Send the header Authorization: Bearer demo-bearer-value-abc123 and retry."), "Send the header Authorization: ***")      # the default is unchanged

    def test_a_name_that_holds_a_secret_stem_is_never_a_check(self):                                      # review of T5, Important 2
        for line, want in (("db_password: pass", "db_password: ***"), ("api_key: failed", "api_key: ***"), ("auth_token: passed", "auth_token: ***"), ("session_secret: ok", "session_secret: ***"),
                           ("db-passw: new", "db-passw: ***"), ("access_key: done", "access_key: ***"), ("auth_key: unknown", "auth_key: ***"),
                           ('{"db_password": "pass", "n": 1}', '{"db_password": "***", "n": 1}'), ("object_level_authorization: passed", "object_level_authorization: passed")):
            self.assertEqual(mask_text_structured(line), want, line)
        for doc in ({"db_password": "pass", "api_key": "failed", "auth_token": "passed", "object_level_authorization": "passed", "broken-authentication": "failed"},):
            self.assertEqual(mask_json(doc), {"db_password": "***", "api_key": "***", "auth_token": "***", "object_level_authorization": "passed", "broken-authentication": "failed"})
            self.assertEqual(json.loads(mask_text_structured(json.dumps(doc, indent=2))), mask_json(doc))

    def test_a_check_name_with_a_status_after_a_colon_is_not_masked(self):
        for line in ("object_level_authorization: passed", "broken-authentication:failed", "session_fixation: skipped", "auth_bypass: blocked", "  - cookie_flags:pending", '"object_level_authorization": "passed",'):
            self.assertEqual(mask_text_structured(line), line, line)
            self.assertNotEqual(mask_text(line), line, line)
        for line, want in (("password: failed", "password: ***"), ("api_secret_key: hunter2hunter2", "api_secret_key: ***"), ("session_fixation: abc123def456", "session_fixation: ***"),
                           ("session_fixation: passed-but-not-bare", "session_fixation: ***"), ("session_fixation=passed", "session_fixation=***")):
            self.assertEqual(mask_text_structured(line), want, line)

    def test_known_secret_values_are_still_masked_in_structured_mode(self):
        value = "demo-pin-481516"
        for text in ('{"note": "the pin is %s ok", "pin": 7}' % value, 'pin: %s' % value, '"x": %s,' % value, "Bearer %s" % value):
            masked = mask_text_structured(mask_values(text, value_forms(value)))                    # the value pass stays first
            self.assertNotIn(value, masked, text)
        self.assertEqual(json.loads(mask_text_structured(mask_values('{"note": "the pin is %s ok", "pin": 7}' % value, value_forms(value)))), {"note": "the pin is *** ok", "pin": 7})

    def test_the_demo_document_stays_valid_json_and_keeps_what_is_not_secret(self):
        masked = json.loads(mask_text_structured(self.DOC.read_text()))
        self.assertEqual(masked["components"]["securitySchemes"]["bearerAuth"], {"type": "***", "scheme": "***"})              # everything under a secret-named key is hidden
        self.assertEqual(masked["x-limits"]["token_budget"], 12000)
        self.assertIs(masked["x-limits"]["cookie_secure"], True)
        self.assertIsNone(masked["x-limits"]["password_hint"])
        example = masked["paths"]["/notes/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["example"]
        self.assertEqual((example["api_key"], example["token_budget"], example["revoked"], example["owner"]), ("***", 12000, False, None))
        self.assertIn("the header Authorization: ***", masked["info"]["description"])
        self.assertNotIn("demo-bearer-value-abc123", json.dumps(masked))
        self.assertEqual(masked["x-checks"], {"object_level_authorization": "passed", "broken-authentication": "failed", "session_fixation": "skipped"})
        self.assertEqual(masked["paths"]["/notes/{id}"]["get"]["summary"], "Read one note; spider route /api/session:")
        self.assertEqual(masked["security"], [{"bearerAuth": []}])

    # T5c. Two classes of the round-3 re-review that already leaked at T5. In each document below `mask_text` hides the markers, and every feed of the structured mode must hide them too.
    COOKIE_FLAG_BREAKS = (                                                                                 # a grouped cookie flag whose cookie is on, or glued to, the line that ends in a backslash
        (["curl -sb \\", "a=Zq9z"], ("Zq9z",)), (["-sb Zq1z\\", "sid=abc"], ("Zq1z", "sid=abc")), (["curl -Lsb \\", "a=Zq9z"], ("Zq9z",)),
        (["curl -sb \\", "a=Zq9z", "plain"], ("Zq9z",)), (["curl -vsb \\", '"a=Zq9z"'], ("Zq9z",)), (["curl -4sb Zq1z\\", "sid=Zq2z", "plain"], ("Zq1z", "Zq2z")),
        (["curl -#sb \\", "a=Zq9z \\", "b=Zq8z"], ("Zq9z",)), (["  curl -Lb \\", "sid=Zq9z"], ("Zq9z",)), (["curl -LSsvkfsb \\", "a=Zq9z"], ("Zq9z",)),
        (["curl -sb Zq1z\\", "x=y", "sid=Zq3z"], ("Zq1z",)), (["secret: [", "  curl -sb \\", "a=Zq9z", "]"], ("Zq9z",)), (["{", "curl -sb \\", "a=Zq9z", "}"], ("Zq9z",)),
    )

    def test_a_grouped_cookie_flag_before_a_backslash_line_break_hides_the_cookie_on_the_next_line(self):          # T5c, class 1
        for lines, markers in self.COOKIE_FLAG_BREAKS:
            for ending in ("\n", "\r\n"):
                hidden = [m for m in markers if m not in mask_text(ending.join(lines) + ending)]
                if ending == "\n":
                    self.assertEqual(hidden, list(markers), (lines, "the text masker hides the cookie"))
                for how, shown in self.every_feed(lines, ending).items():
                    for marker in hidden:
                        self.assertNotIn(marker, shown, (lines, ending, how, shown))

    def test_a_grouped_cookie_flag_hides_only_what_can_be_its_cookie(self):                                # the open end reads only a line that ends in an unescaped backslash
        for text in ("tar -xvb 20\nplain", "curl -sb\nplain", "curl -sb \nplain", "curl -sb Zq1z", "ls -lb \\\\"):
            self.assertEqual(self.piecewise(text)[0], text + "\n", text)                                    # nothing to hide, nothing hidden
        self.assertEqual(self.piecewise("curl -sb Zq1z\nplain")[0], "curl -sb Zq1z\nplain\n")                  # no backslash: nothing to read on a next line
        self.assertEqual(self.piecewise("ls -lb \\\\\nplain")[0], "ls -lb \\\\\nplain\n")                      # an even run of backslashes ends the line
        self.assertEqual(self.piecewise("curl -sb a b\\\nplain")[0], "curl -sb a b\\\nplain\n")                # `a b`: the cookie word is `a`, which is no cookie: the base keeps it too
        self.assertEqual(mask_text("curl -sb a b\\\nplain\n"), "curl -sb a b\\\nplain\n")
        self.assertEqual(self.piecewise("curl -sb a=1\nplain")[0], "curl -sb ***\nplain\n")

    CHECK_STATUS_TAILS = (                                                                                 # T5c, class 2: the status word is the whole value, or the value is hidden
        (["db_auth_check: pass Zq1z"], ("Zq1z",)), (["session_check: ok Zq1z"], ("Zq1z",)), (["cookie_check: passed; Zq1z"], ("Zq1z",)), (["my_auth: pass\\", "Zq0z"], ("Zq0z",)),
        (["db_auth_check: pass,Zq1z"], ("Zq1z",)), (["a_session_check: failed Zq1z Zq2z", "b_session_check: skipped"], ("Zq1z", "Zq2z")), (["x = 1; db_auth_check: pass Zq1z"], ("Zq1z",)),
        (["  - cookie_flags: passed # Zq1z"], ("Zq1z",)), (["auth_bypass: blocked\\", "  Zq1z"], ("Zq1z",)), (["auth_check:ok Zq1z"], ("Zq1z",)), (["session_check: ok\tZq1z"], ("Zq1z",)),
        (["secret: [", "  db_auth_check: pass Zq1z", "]"], ("Zq1z",)), (["db_auth_check: pass \\", "Zq1z"], ("Zq1z",)),
    )

    def test_a_check_name_with_anything_after_its_status_word_hides_the_value(self):                          # T5c, class 2
        for lines, markers in self.CHECK_STATUS_TAILS:
            for ending in ("\n", "\r\n"):
                hidden = [m for m in markers if m not in mask_text(ending.join(lines) + ending)]
                self.assertEqual(hidden, list(markers), (lines, ending, "the text masker hides the marker"))
                for how, shown in self.every_feed(lines, ending).items():
                    for marker in hidden:
                        self.assertNotIn(marker, shown, (lines, ending, how, shown))
        for line in ("object_level_authorization: passed", "broken-authentication:failed", "session_fixation: skipped", "auth_bypass: blocked", "  - cookie_flags:pending", "cookie_flags: passed   ",
                     "db_auth_check: pass\t"):
            for ending in ("\n", "\r\n"):
                self.assertEqual(mask_text_structured(line + ending), line + ending, line)                  # the bare status word, with blanks after it, is still a check and its status
                self.assertEqual(self.per_call([line, "plain"], 1, ending), line + ending + "plain" + ending)

    # T5d. Two older shapes that the independent probe of T5c found (both leak with the T5c fixes reverted).
    COLON_AFTER_VALUE = (                                                                                  # C1: a secret key's quoted value followed by a colon: the line lexes as JSON, and a string before a colon was read as a key
        '"password": "Zq1z":', '{"password": "Zq1z":"user": "u"}', '{"a": {"password": "Zq1z": 1}}', '"token": "Zq1z"\t:', '"password": "Zq1z" :', '{"db_auth_check": "pass Zq1z, _checkn": 1}', '{"session": "Zq1z":',
    )

    def test_a_secret_keys_quoted_value_followed_by_a_colon_is_hidden(self):                                  # T5d, C1
        for line in self.COLON_AFTER_VALUE:
            for ending in ("\n", "\r\n"):
                self.assertNotIn("Zq1z", mask_text(line + ending), (line, ending, "the text masker hides the value"))
                for how, shown in self.every_feed([line], ending).items():
                    self.assertNotIn("Zq1z", shown, (line, ending, how, shown))
        for line, kept in (('{"password": "Zq1z":"user": "u"}', '"user": "u"'), ('{"a": {"password": "Zq1z": 1}}', ': 1}}')):                  # what is not the value stays
            self.assertIn(kept, mask_text_structured(line + "\n"), line)
        for line in ('"a": "b":', '{"user": "u":', '"note": "text":', '{"a": "x", "token_budget": 8000}'):
            self.assertEqual(mask_text_structured(line + "\n"), line + "\n", line)                           # no secret name: nothing is hidden

    COLON_AFTER_VALUE_MORE = (                                                                             # the same cause in other positions, found by the mutation probe of T5d: a string that is not in key position is a value
        (['{"password":["Zq1z":"user": "u"}', "plain"], ("Zq1z",)), (['{"a": {"token": {"session" "Zq1z":}}}'], ("Zq1z",)), (['secret: [', '{"db_audh_check": "pass Zq1z, _checkn": 1}', "]"], ("Zq1z",)),
        (['"api_key": ["a", "Zq1z": 1]'], ("Zq1z",)), (['{"password//": "secret: [x"}', "Zq1z"], ("Zq1z",)), (['{"token": {"x -b k"}, "n": 1}', "Zq1z"], ("Zq1z",)),
        (['{"a": [', '"token":{"session""Zq1z":', "Zq1z"], ("Zq1z",)),
    )

    def test_a_string_that_is_not_in_key_position_is_a_value_in_a_secret_entry(self):                         # T5d, C1 class
        for lines, markers in self.COLON_AFTER_VALUE_MORE:
            for ending in ("\n", "\r\n"):
                hidden = [m for m in markers if m not in mask_text(ending.join(lines) + ending)]
                self.assertEqual(hidden, list(markers), (lines, ending, "the text masker hides the marker"))
                for how, shown in self.every_feed(lines, ending).items():
                    for marker in hidden:
                        self.assertNotIn(marker, shown, (lines, ending, how, shown))
        for line in ('{"user": "u", "name": "n"}', '{"a": {"b": "c"}, "d": ["e", "f"]}', '{"token_budget": 8000, "k": "v"}', '{"db_auth_check": "passed", "n": 1}'):
            self.assertEqual(mask_text_structured(line + "\n"), line + "\n", line)                           # nothing to hide: nothing hidden

    def test_the_net_hides_a_span_that_the_text_masker_hides_inside_one_string_and_nothing_else(self):         # T5d: the per-line safety net
        from masking import _hidden_spans
        self.assertEqual(_hidden_spans("abc", "abc"), ([], []))
        self.assertEqual(_hidden_spans('"a": "XY":', '"a": "***":'), ([(6, 8)], [(6, 8)]))
        self.assertEqual(_hidden_spans("a=1 b=2", "a=*** b=***")[1], [(2, 3), (6, 7)])
        self.assertEqual(_hidden_spans("aXa", "a***a")[0], [(1, 2)])
        self.assertIsNone(_hidden_spans("abc", "xyz"))                                                     # not the text with spans replaced: a caller hides more
        self.assertIsNone(_hidden_spans("abc", "a***d"))                                                   # the last piece is no end of the text
        self.assertEqual(_hidden_spans("x ***", "x ***"), ([], []))                                        # a `***` that was there is no secret
        for line in ('{"a": "x", "b": "y":', '"note": "x":', '{"a": "***":'):
            self.assertEqual(mask_text_structured(line + "\n"), line + "\n", line)
        self.assertEqual(mask_text_structured('"password": "Zq1z":\n'), '"password": "***":\n')
        self.assertEqual(json.loads(mask_text_structured('{"password": "Zq1z", "n": {"k": "v"}}\n')), {"password": "***", "n": {"k": "v"}})

    def test_a_string_that_opens_a_secret_entry_hides_the_lines_after_it_but_not_its_siblings(self):           # T5d: the same principle as the pinned cookie flag: the JSON-aware mode masks by key
        for lines, marker in ((['{"a": "secret: [x", "n": 1}', "Zq1z"], "Zq1z"), (['{"password//": "secret: [x"}', "Zq1z"], "Zq1z"), (['["token: {y", 3]', "  Zq1z"], "Zq1z")):
            for ending in ("\n", "\r\n"):
                self.assertNotIn(marker, mask_text(ending.join(lines) + ending), (lines, ending))
                for how, shown in self.every_feed(lines, ending).items():
                    self.assertNotIn(marker, shown, (lines, ending, how, shown))
        self.assertEqual(mask_text_structured('{"a": "secret: [x", "b": "plain", "n": 3}\n'), '{"a": "secret: ***", "b": "plain", "n": 3}\n')       # the siblings on the line of the opener are printed (the text masker would hide them)

    COOKIE_IN_BRACKET = ["secret: [", "bash -c 'curl --cookie \\", "$C'\\", "  ", "]", "Zq1z"]            # C2: the closing quote is swallowed by the cookie flag's continued value, so the base never closes the bracket

    def test_a_cookie_flag_inside_an_unclosed_secret_bracket_hides_the_rest(self):                            # T5d, C2
        for ending in ("\n", "\r\n"):
            self.assertEqual(mask_text(ending.join(self.COOKIE_IN_BRACKET) + ending), "secret: ***", ending)   # the base: the bracket never closes
            for how, shown in self.every_feed(self.COOKIE_IN_BRACKET, ending).items():
                self.assertNotIn("Zq1z", shown, (ending, how, shown))
                self.assertNotIn("]", shown.replace("secret: ***", "").replace("***", ""), (ending, how, shown))
        for lines in (["secret: [", "bash -c 'curl --cookie \\", "$C'\\", "]", "Zq1z"], ["secret: [", "  x 'curl --cookie \\", "$C'\\", "", "]", "Zq1z"],
                      ["secret: {", "bash -c 'curl --cookie \\", "$C'\\", "\t", "}", "Zq1z"]):
            for ending in ("\n", "\r\n"):
                self.assertNotIn("Zq1z", mask_text(ending.join(lines) + ending), (lines, ending))
                for how, shown in self.every_feed(lines, ending).items():
                    self.assertNotIn("Zq1z", shown, (lines, ending, how, shown))

    def test_accepted_divergence_a_cookie_flag_in_a_json_looking_line_leaves_the_sibling_values(self):          # T5d, C3: the controller's ruling, pinned
        """The JSON-aware mode masks by key. The text masker hides the non-secret siblings of a string that holds a cookie flag only as a side effect of swallowing the rest of the line (the flag's value runs
        over the quotes that follow it). Values under non-secret keys after such a string are printed in exec output; `references/remote.md` says so. This test pins it: if it fails, the divergence moved."""
        for line, marker in (('{"a": "curl -sb a=1", "b": "Zq2z"}', "Zq2z"), ('{"se:-b ssion": "Zq1z"}', "Zq1z"), ('{"-b session" "Zq1z"}', "Zq1z")):
            self.assertNotIn(marker, mask_text(line), (line, "the text masker swallows the rest of the line"))
            shown = mask_text_structured(line + "\n")
            self.assertIn('"%s"' % marker, shown, line)                                                       # the sibling value is printed: the accepted divergence
        self.assertEqual(mask_text_structured('{"a": "curl -sb a=1", "b": "Zq2z"}\n'), '{"a": "curl -sb ***", "b": "Zq2z"}\n')     # the cookie itself is hidden, the line stays JSON
        self.assertEqual(json.loads(mask_text_structured('{"a": "curl -sb a=1", "b": "Zq2z"}\n')), {"a": "curl -sb ***", "b": "Zq2z"})
        for line in ('{"a": "tool --password \'abc", "b": "Zq2z"}', '{"a": "tool --password \\"abc", "b": "Zq2z"}',      # L787: an unclosed quoted value (an apostrophe, an escaped double quote)
                     '{"a": "curl --token abc", "b": "Zq2z"}', '{"a": "curl -u us:pw", "b": "Zq2z"}'):                       # L788: a credential flag that is not the cookie flag
            self.assertNotIn("Zq2z", mask_text(line), (line, "the text masker swallows the rest of the line"))
            shown = mask_text_structured(line + "\n")
            self.assertIn('"Zq2z"', shown, line)                                                               # the sibling value is printed: the accepted divergence
            self.assertEqual(json.loads(shown)["b"], "Zq2z", line)                                           # and the line is still JSON
            self.assertNotIn("abc", shown.replace("***", ""), line)                                           # the credential itself is hidden
            self.assertNotIn("us:pw", shown, line)

    def test_the_result_is_a_fixed_point(self):
        for text in (self.DOC.read_text(), "Authorization: Bearer abc123456", 'x "password": "abc", y', "token_budget: 5\nsecret: hunter2hunter2\n", '{"route": "GET /session:", "k": "token: v"}'):
            once = mask_text_structured(text)
            self.assertEqual(mask_text_structured(once), once, text[:40])

    def test_the_open_brackets_can_be_carried_by_the_caller_and_are_bounded(self):
        state = []
        lines = json.dumps({"api_keys": ["sk-demo-aaaa1111"], "after": ["plain"]}, indent=2).splitlines()
        out = [mask_text_structured(line + "\n", state) for line in lines]                       # what `remote.py exec` does: one line at a time, one list
        self.assertEqual(json.loads("".join(out)), {"api_keys": ["***"], "after": ["plain"]})
        self.assertEqual(state, [])
        deep = ['"a": ['] * 20000 + ['"sk-demo-aaaa1111"']
        masked = mask_text_structured("\n".join(deep))
        self.assertNotIn("sk-demo", masked)                                                        # more brackets than `MAX_OPEN_BRACKETS`: the safe side

    def test_the_collapse_at_the_bracket_limit_drops_a_pending_quote_and_keeps_hiding(self):                  # ledger L544
        state = []
        mask_text_structured("secret: " + "[" * masking.MAX_OPEN_BRACKETS + "\n", state)
        self.assertEqual(len(state), masking.MAX_OPEN_BRACKETS)
        mask_text_structured("it's\n", state)                                                                 # the quote that this line leaves open does not fit: the stack collapses to one hiding entry
        self.assertEqual(state, [True])
        self.assertEqual(mask_text_structured("sk-demo-aaaa1111\n", state), "***\n")
        self.assertEqual(state, [True])

    def test_the_state_type_admits_the_quote_and_continuation_levels(self):                                 # ledger L537, L542, L582b: the list holds small integers (2 to 6), not booleans
        self.assertEqual(typing.get_type_hints(mask_text_structured)["state"], Optional[List[int]])
        self.assertEqual(typing.get_type_hints(masking.hide_rest)["state"], List[int])
        self.assertEqual(typing.get_type_hints(secrets_scrub.scrub)["state"], Optional[List[int]])
        state = []
        mask_text_structured("token: abc\\\n", state)
        self.assertEqual(state, [masking._CONTINUED])                                                        # an entry that is no bool

    def test_a_blank_line_after_a_continued_line_prints_as_a_blank(self):                                   # ledger L626
        state = []
        self.assertEqual(mask_text_structured("token: abc\\\n", state), "token: ***\n")
        self.assertEqual(state, [masking._CONTINUED])
        self.assertEqual(mask_text_structured("\n", state), "\n")                                             # the blank line is the continuation `mask_text` swallows: nothing of it is hidden, and it ends the wait
        self.assertEqual(state, [])
        shown = []
        state = []
        for line in ("token: abc\\", "", "after"):
            shown.append(mask_text_structured(line + "\n", state)[:-1])
        self.assertEqual(shown, ["token: ***", "", "after"])
        self.assertEqual(state, [])
        self.assertEqual(mask_text_structured("token: abc\\\n\nsecond\n"), "token: ***\n\nsecond\n")           # `mask_text` prints `second` too
        self.assertEqual(mask_text_structured("token: abc\\\n   \r\nsecond\n"), "token: ***\n   \r\nsecond\n")
        self.assertEqual(mask_text_structured("token: abc\\\nsecond\nafter\n"), "token: ***\n***\nafter\n")      # a continued secret value itself is still hidden
        self.assertEqual(mask_text_structured("token: abc\\\n  sec ret \\\n\nafter\n"), "token: ***\n  ***\n\nafter\n")      # and a chain of them, up to the blank that ends it
        whole = mask_text_structured("token: abc\\\n\nafter")
        self.assertEqual(mask_text_structured(whole), whole)                                                  # the second pass is a fixed point

    def test_a_continued_line_inside_a_secret_named_bracket_then_a_blank_keeps_the_bracket_on_top(self):   # ledger X9, next to L626
        state = []
        shown = [mask_text_structured(line + "\n", state)[:-1] for line in ("api_keys: [", "  token: abc\\", "", "  second", "]")]
        self.assertEqual(shown[2], "")                                                                       # the blank prints blank and ends the continuation
        self.assertEqual(shown[3].strip(), "***")                                                            # the bracket entry is back on top: the next line is hidden
        self.assertNotIn("abc", "\n".join(shown))
        self.assertEqual(state, [])                                                                          # `]` closed the entry
        again = []
        self.assertEqual([mask_text_structured(line + "\n", again)[:-1] for line in shown], shown)           # a second pass is a fixed point

    def test_the_net_is_linear_in_the_hidden_spans_of_one_string_and_in_the_strings_of_one_line(self):         # T5d fix round 1: the net rescanned the hidden spans of a string once per span
        def cost(make, count):
            text = make(count)
            start = time.process_time()
            shown = mask_text_structured(text)
            took = time.process_time() - start
            self.assertNotIn("xx ", shown)                                                                 # the masking is the same, whatever the cost: every `token=xx` value is hidden
            return took
        shapes = (lambda n: '{"a": "' + "token=xx " * n + '"}\n',                                          # one string with many hidden spans (the review's shape)
                  lambda n: '["' + 'token=xx ", "' * n + '"]\n',                                           # many short strings on one line, each with a span of its own
                  lambda n: '{' + '"k": "token=xx ", ' * n + '"z": 1}\n')                                  # the same under keys that are not secret-named
        for index, make in enumerate(shapes):
            small, large = 8000, 64000
            first, second = cost(make, small), cost(make, large)
            self.assertLess(second, 10.0, (index, second))                                                 # quadratic: about 80 s at this size
            self.assertLess(second, max(first, 0.05) * 24, (index, first, second))                       # 8 times the size: linear is about 8 times the cost (24 allows for load), quadratic 64

    def test_structured_mode_is_linear_on_hostile_text(self):                                            # ledger L799: the shapes at 64 KiB; the same shapes at a megabyte are the slow proof below
        self.every_hostile_shape_is_linear(1 << 16, fixed_point=True)

    @slow_only
    def test_structured_mode_is_linear_on_a_megabyte_of_hostile_text(self):
        self.every_hostile_shape_is_linear(1 << 20)

    def every_hostile_shape_is_linear(self, size, fixed_point=False):
        shapes = ('"a": ' * (size // 5), '"token": "' * (size // 10), '{"' * (size // 2), '\\"' * (size // 2), "token: " * (size // 7), '"token": 1,\n' * (size // 13),
                  '"' * size, "\\" * size, "[" * size, "Bearer " * (size // 7), '"x": "' + "\\" * (size - 10), "auth:passed " * (size // 12), ('"k": "' + "a" * 50 + '", ') * (size // 60),
                  '{"token": "' + '\\"' * (size // 2), "-b " * (size // 3), '"token":' + " " * size + "1",
                  '{' + '"password": "Zq1z":' * (size // 20) + '}', '{' + '"k": "***", ' * (size // 12) + '}', '["' + 'secret: [x", "' * (size // 15) + '"]', '"token": {"x -b k"' * (size // 18),       # T5d: the net and the key reading
                  '{"a": "' + '*** -b ' * (size // 7) + '"}', '{' + '"s": "x", "password": "q", ' * (size // 25) + '}', '{' + '"a" ' * (size // 4) + '}', '"a": "b":' * (size // 9),
                  "token: [\n\"x\"\n" * (size // 12), "token: [\n" + "  word word ]\n" * (size // 14), "token: [\n" + "  \"a\n" * (size // 6),
                  "token: [\n" + "  it's [\n" * (size // 10), "token: [\n" + "  # [ {\n" * (size // 9), "token: [\n" + "  \"[x]\" ]\n" * (size // 11), "token: [\n" + "  http://x [ ' ]\n" * (size // 16),
                  "token: [\n" + "  /* [ */ } \" ]\n" * (size // 16), "token: [\n" + "  ] \"x\"\n" * (size // 9))
        opener_quotes = ("token: [ it's\n" + "  x ]\n" * (size // 7), "token: [ \"\n" + "  \"a\" ]\n" * (size // 10), "token: [ // don't\n" * (size // 18), "secret = { \"\n" * (size // 14),
                         "token: [ it's\n" + "  y }\n  \"k2k2k2k2\"\n" * (size // 22), "token: [ x ]\\\n" * (size // 14), "token: [\n" + "  ]\\\n" * (size // 5), "token: [\n]\\\n" + "  a \\\n" * (size // 6),
                         "token: [ it's \\\n" * (size // 16), "x: 1\n" + "token: abc\\\n" * (size // 13), "token: [\n" + "  a \\\n" * (size // 6),
                         "token=\\\n'k': {\n" * (size // 15), "token: [\n]\\\ntoken: [\n" * (size // 20), "token=\\\n" + "[[[[[[[[\n" * (size // 9), "token: [ x ]\\\n  [ it's \\\n" * (size // 22),
                         "token=\\\n\"api_keys\": [\n  \"k2k2k2k2\"\n]\\\n" * (size // 30),
                         "token=\\\n]\n" * (size // 10), "token=\\\n  \"\n" * (size // 12), "\"password: {x\"\n" * (size // 14), "{\"a\": \"token: [x\"}\n" * (size // 19), "x\n" + "token: abc\\\n]]'\"\n" * (size // 18),
                         "Bearer \n" * (size // 8), "Bearer " + " " * size + "x", "token: [\n" + "  Bearer\n  x\n" * (size // 14), "token: [\n" + "  Bearer x ]\n" * (size // 14), "x://" + "a" * size + "\\\n", "a://" * (size // 4) + "\\\n",
                         '-b "a \\\n' * (size // 8), '-b "' * (size // 4) + "\\\n", "token: [\n]" + ', "secret": {' * (size // 13) + "\n", "token: [\n" + '  "a", "secret": {\n' * (size // 20), "x" * size + "\n", "Basic\t" * (size // 6) + "\n",
                         "curl -sb \\\n" * (size // 10), "curl -sb " + "a" * size + "\\\n", "-sb a\\\n" * (size // 7), "-sb " * (size // 4) + "\\\n", "-sb " + "\\ " * (size // 2) + "\\\n", "-Lsb \\\n" + "a=1 \\\n" * (size // 7),
                         "db_auth_check: pass x\n" * (size // 22), "db_auth_check: " + "pass " * (size // 5) + "\n", "db_auth_check: pass\\\n" * (size // 21), "a_check: ok" + " " * size + "x\n")       # fix round 1 of T5b: a continued line that opens an entry; T5c: a cookie flag before a backslash, a status word with a tail
        for text in shapes + opener_quotes:
            start = time.process_time()
            once = mask_text_structured(text)
            self.assertLess(time.process_time() - start, 10.0, text[:16])
            if fixed_point:
                self.assertEqual(mask_text_structured(once), once, text[:16])                              # the result is a fixed point (the slow run skips it: the second pass would double its cost)
        for text in opener_quotes:                                                                     # and line by line, as `remote.py exec` feeds it: one state, the line with its line break
            start = time.process_time()
            state = []
            for line in text.split("\n"):
                mask_text_structured(line + "\n", state)
            self.assertLess(time.process_time() - start, 10.0, text[:16])


class PemBlocks(unittest.TestCase):
    """A PEM private-key block is hidden whole, in `mask_text` and in the structured mode (a `cat` of a key file, a YAML block scalar, a multi-line quoted value, one JSON string): no line of its body
    is printed, whatever the name before it. Public keys and certificates are not private and are kept."""
    BODY = ("AAAdemo1", "BBBdemo2", "CCCdemo3")
    BEGIN = "-----BEGIN %sPRIVATE KEY-----"
    END = "-----END %sPRIVATE KEY-----"

    def block(self, kind="", indent=""):
        return [indent + self.BEGIN % kind] + [indent + word for word in self.BODY] + [indent + self.END % kind]

    def shapes(self, kind=""):
        """`(name, lines)` for the four shapes the pilots met, each followed by a plain line."""
        end = self.END % kind
        return {
            "bare": self.block(kind) + ["after: kept"],
            "scalar": ["private_key: |"] + self.block(kind, "  ") + ["after: kept"],
            "quoted": ['key: "' + self.BEGIN % kind] + list(self.BODY) + [end + '"', "after: kept"],
            "tilde": ["private_key: >-"] + self.block(kind, "    ") + ["after: kept"],
        }

    def feeds(self, lines):
        text = "\n".join(lines)
        outs = {"text": mask_text(text), "whole": mask_text_structured(text)}
        for per in (1, 2):
            state, shown = [], []
            for start in range(0, len(lines), per):
                shown.append(mask_text_structured("\n".join(lines[start:start + per]) + ("\n" if start + per < len(lines) else ""), state))
            outs["per%d" % per] = "".join(shown)
        return outs

    def test_no_line_of_a_private_key_block_is_printed_in_any_shape_or_feed(self):
        for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED ", "DSA "):
            for name, lines in self.shapes(kind).items():
                for how, out in self.feeds(lines).items():
                    for word in self.BODY:
                        self.assertNotIn(word, out, (kind, name, how))
                    self.assertTrue(out.endswith("after: kept"), (kind, name, how, out))                  # what follows the END line prints as it is
                    self.assertEqual(out.count("after: kept"), 1, (kind, name, how))
                    if how != "text":
                        self.assertEqual(mask_text_structured(out), out, (kind, name, how))
                    else:
                        self.assertEqual(mask_text(out), out, (kind, name))

    def test_the_whole_and_the_piecewise_feeds_print_the_same_bytes(self):
        for name, lines in self.shapes("RSA ").items():
            outs = self.feeds(lines)
            self.assertEqual(outs["whole"], outs["per1"], name)
            self.assertEqual(outs["whole"], outs["per2"], name)

    def test_the_text_before_the_marker_and_the_name_of_the_opener_are_kept(self):
        self.assertEqual(mask_text("here: " + self.BEGIN % "" + "\nAAAdemo1\n" + self.END % "" + "\nok"), "here: ***\nok")
        out = mask_text('db_note = "' + self.BEGIN % "RSA " + "\nAAAdemo1\n" + self.END % "RSA " + '"\nok')
        self.assertNotIn("AAAdemo1", out)
        self.assertTrue(out.startswith('db_note = "***'), out)
        self.assertTrue(out.endswith("\nok"), out)
        self.assertEqual(mask_text_structured("note: see\n" + self.BEGIN % "" + "\nAAAdemo1\n" + self.END % ""), "note: see\n***\n***\n***")

    def test_a_block_that_never_ends_hides_the_rest_of_the_output(self):
        lines = [self.BEGIN % "RSA "] + list(self.BODY) + ["after: gone", "more"]
        for how, out in self.feeds(lines).items():
            for word in self.BODY + ("after: gone", "more"):
                self.assertNotIn(word, out, how)
        state = []
        mask_text_structured(self.BEGIN % "", state)
        self.assertEqual(mask_text_structured("still: hidden\nmore", state), "***\n***")           # one line at a time too

    def test_a_key_inside_one_json_string_is_hidden_and_the_line_stays_json(self):
        value = (self.BEGIN % "") + "\\nAAAdemo1\\nBBBdemo2\\n" + (self.END % "") + "\\n"
        for line in ('{"key": "%s", "after": "kept"}' % value, '{"note": "%s", "after": "kept"}' % value, '{"%s": 1}' % ("x" + value)):
            out = mask_text_structured(line)
            json.loads(out)
            self.assertNotIn("AAAdemo1", out)
            self.assertNotIn("BBBdemo2", out)
            self.assertEqual(mask_text_structured(out), out)
        self.assertIn('"after": "kept"', mask_text_structured('{"note": "%s", "after": "kept"}' % value))
        self.assertEqual(json.loads(mask_text_structured('{"note": "%s"}' % value))["note"], "***\n")
        cut = '{"note": "%sAAAdemo1"}' % (self.BEGIN % "",)
        self.assertNotIn("AAAdemo1", mask_text_structured(cut))                                         # a string that holds the marker and no end
        self.assertNotIn("AAAdemo1", json.dumps(mask_json({"note": "x " + (self.BEGIN % "") + "\nAAAdemo1\n" + (self.END % "")})))

    def test_public_keys_and_certificates_are_kept(self):
        for kind in ("PUBLIC KEY", "CERTIFICATE", "RSA PUBLIC KEY", "CERTIFICATE REQUEST"):
            lines = ["-----BEGIN %s-----" % kind, "AAAdemo1", "-----END %s-----" % kind, "after: kept"]
            text = "\n".join(lines)
            self.assertEqual(mask_text(text), text, kind)
            self.assertEqual(mask_text_structured(text), text, kind)

    def test_a_pgp_private_key_block_is_hidden_whole_and_a_pgp_public_key_block_is_kept(self):
        """The armor of a PGP secret key ends its marker with ` BLOCK` before the closing dashes (safety-core-I3)."""
        begin, end = "-----BEGIN PGP PRIVATE KEY BLOCK-----", "-----END PGP PRIVATE KEY BLOCK-----"
        shapes = {
            "bare": [begin, "", *self.BODY, end, "after: kept"],
            "scalar": ["private_key: |"] + ["  " + line for line in (begin, "", *self.BODY, end)] + ["after: kept"],
            "quoted": ['key: "' + begin, *self.BODY, end + '"', "after: kept"],
        }
        for name, lines in shapes.items():
            for how, out in self.feeds(lines).items():
                for word in self.BODY:
                    self.assertNotIn(word, out, (name, how))
                self.assertTrue(out.endswith("after: kept"), (name, how, out))
                self.assertEqual(out.count("after: kept"), 1, (name, how))
        value = begin + "\\nAAAdemo1\\n" + end + "\\n"
        out = mask_text_structured('{"note": "%s", "after": "kept"}' % value)
        json.loads(out)
        self.assertNotIn("AAAdemo1", out)
        self.assertEqual(mask_text("here: " + begin + "\nAAAdemo1\n" + end + "\nok"), "here: ***\nok")
        self.assertEqual(mask_text("-----BEGIN PGP PRIVATE KEY BLOCK-----\nAAAdemo1"), "***")                     # no END marker: to the end
        public = ["-----BEGIN PGP PUBLIC KEY BLOCK-----", "AAAdemo1", "-----END PGP PUBLIC KEY BLOCK-----", "after: kept"]
        self.assertEqual(mask_text("\n".join(public)), "\n".join(public))
        self.assertEqual(mask_text_structured("\n".join(public)), "\n".join(public))
        for kind in ("PGP MESSAGE", "PGP SIGNATURE"):
            lines = ["-----BEGIN %s-----" % kind, "AAAdemo1", "-----END %s-----" % kind]
            self.assertEqual(mask_text("\n".join(lines)), "\n".join(lines), kind)

    def test_a_block_is_hidden_after_other_lines_and_a_second_block_is_hidden_too(self):
        lines = ["a: 1"] + self.block("") + ["b: 2"] + self.block("EC ") + ["c: 3"]
        for how, out in self.feeds(lines).items():
            for word in self.BODY:
                self.assertNotIn(word, out, how)
            for kept in ("a: 1", "b: 2", "c: 3"):
                self.assertIn(kept, out, how)
        end_and_begin = ["-----END PRIVATE KEY----- " + self.BEGIN % "", "AAAdemo1", self.END % "", "tail: kept"]       # the next block opens on the END line
        state, shown = [], []
        for line in self.block("")[:2] + end_and_begin:
            shown.append(mask_text_structured(line, state))
        self.assertNotIn("AAAdemo1", "\n".join(shown))
        self.assertEqual(shown[-1], "tail: kept")

    def test_the_marker_hides_its_block_with_a_crlf_ending_and_blank_lines_inside(self):
        lines = self.block("")
        lines.insert(2, "")
        out = mask_text_structured("\r\n".join(lines + ["after: kept"]))
        self.assertTrue(out.endswith("\r\nafter: kept"), repr(out))
        for word in self.BODY:
            self.assertNotIn(word, out)

    def test_hostile_text_stays_linear(self):
        size = 1 << 16
        for text in ((pem("BEGIN") + "\n") * (size // 28), "-----BEGIN " + "A " * (size // 2), pem("BEGIN") * (size // 28), (pem("END") + "\n") * (size // 26),
                     (pem("BEGIN") + "\nAAA\n" + pem("END") + "\n") * (size // 60), "-----BEGIN " * (size // 11)):
            for run in (mask_text, mask_text_structured):
                start = time.process_time()
                once = run(text)
                self.assertLess(time.process_time() - start, 10.0, text[:20])
                self.assertEqual(run(once), once, text[:20])


class SourceLocations(unittest.TestCase):
    """The place of a failure (`file.ext:line`, `file.ext:line:col`, `file.ext::test`) is not a secret name followed by a value, even when the file name holds a stem."""
    PLACES = ("tests/test_password.py:77", "api/auth.spec.ts:12:5", "[chromium] \u203a password-reset.spec.ts:20:3 \u203a reset flow", "at login (src/session.ts:44:13)", "tests/test_token.py::test_x PASSED",
              "FAILED tests/test_token.py:33: AssertionError", "E assert 401 == 200 (test_token.py:33)", "src/keys.rb:9", "spec/session_spec.rb:4:2: expected", "a/Secret.JAVA:12", "x/cookie.kt::Case.test", "ui/auth.feature:3", "password.py:12:abc")

    def test_a_source_location_is_printed_as_it_is_in_both_modes(self):
        for line in self.PLACES:
            self.assertEqual(mask_text(line), line, line)
            self.assertEqual(mask_text_structured(line), line, line)
            state, shown = [], []
            for part in (line + "\n" + line).split("\n"):
                shown.append(mask_text_structured(part + "\n", state))
            self.assertEqual("".join(shown), line + "\n" + line + "\n")
        text = "\n".join(self.PLACES)
        self.assertEqual(mask_text(text), text)
        self.assertEqual(mask_text_structured(text), text)

    def test_what_is_not_a_location_is_masked_as_before(self):
        for line, want in (("secret.json: abc123def", "secret.json: ***"), ("token.txt:abcdef", "token.txt:***"), ("password.py:12abc", "password.py:***"), ("api_key: 12345678", "api_key: ***"),
                           ("password.py: 77", "password.py: ***"), ("password.py:", "password.py:"), ("token.py=12", "token.py=***"), ("notes_secret.txt:12", "notes_secret.txt:***"),
                           ("password.py:7x", "password.py:***")):
            self.assertEqual(mask_text(line), want, line)
            self.assertEqual(mask_text_structured(line), want, line)
            self.assertEqual(mask_text(want), want, line)                                              # a fixed point

    def test_a_location_that_stands_next_to_a_secret_is_printed_and_the_secret_is_not(self):
        line = "tests/test_token.py:33: AssertionError token: abc12345"
        for out in (mask_text(line), mask_text_structured(line)):
            self.assertEqual(out, "tests/test_token.py:33: AssertionError token: ***")


class NameWords(unittest.TestCase):
    """A name is a secret name when a stem is left in it after the ordinary words that hold one (`author`, `keyboard`, `monkey`), the descriptors (`key_name`, `token_type`, `session_count`) and the identity keys (`dedup_key`) are taken out."""

    def test_ordinary_names_that_hold_a_stem_are_kept_in_both_modes(self):
        for line in ("author: Jane Demo", "keyboard: qwerty", "keyword: a", "monkey: x", "turkey=roast", "tokenizer: wordpiece", "key_name: primary", "token_type: Bearer", "session_count: abc", "sort_key=zz", "dedup_key: web|abc",
                     "primary_key: id", "cache_key = home", "api_key_name: primary", "secret_length: long", "cookie_banner: shown_at_top".replace("cookie_banner", "cookie_label"), "tokenizeOptions: x", "Authors: a, b", "keyFormat: pem",
                     "sessionStatus: on", "authorized_by: nobody".replace("authorized_by", "author_id")):
            self.assertEqual(mask_text(line), line, line)
            self.assertEqual(mask_text_structured(line), line, line)
        for node in ({"dedup_key": "web|abc"}, {"author": "Jane Demo", "key_name": "primary", "n": {"token_type": "Bearer", "session_count": "abc"}}, [{"sortKey": "zz"}]):
            self.assertEqual(mask_json(node), node)
        self.assertEqual(json.loads(mask_text_structured('{"dedup_key": "web|abc", "token_type": "Bearer"}')), {"dedup_key": "web|abc", "token_type": "Bearer"})
        self.assertEqual(mask_text_structured('"dedup_key": "web|abc",'), '"dedup_key": "web|abc",')

    def test_real_secret_names_stay_masked_and_so_does_a_secret_word_next_to_an_ordinary_one(self):
        for line, want in (("AUTHORIZATION=abc12345", "AUTHORIZATION=***"), ("author_token: abc12345", "author_token: ***"), ("monkey_key=abc12345", "monkey_key=***"),
                           ("api_key: abc12345", "api_key: ***"), ("session_id: abc12345", "session_id: ***"), ("Set-Cookie: sid=abc12345", "Set-Cookie: ***"), ("authentication: abc12345", "authentication: ***"),
                           ("access_token: abc12345", "access_token: ***"), ("cookie: abc12345", "cookie: ***"), ("secret_key: abc12345", "secret_key: ***"), ("private_key: abc12345", "private_key: ***"),
                           ("passwd: abc12345", "passwd: ***"), ("PassWord: abc12345", "PassWord: ***"), ("APIKey: abc12345", "APIKey: ***"), ("keyboard_key: abc12345", "keyboard_key: ***"), ("session_primary_key: abc12345", "session_primary_key: ***"),
                           ("tokens: abc12345", "tokens: ***"), ("author.password: abc12345", "author.password: ***"), ("dedup_secret: abc12345", "dedup_secret: ***")):
            self.assertEqual(mask_text(line), want, line)
            self.assertEqual(mask_text_structured(line), want, line)
            self.assertEqual(mask_text(want), want, line)
        for line in ("authorization: Bearer abc12345", "Authorization: Basic abc12345", "author_authorization: abc12345"):
            for run in (mask_text, mask_text_structured):
                out = run(line)
                self.assertNotIn("abc12345", out, line)
                self.assertEqual(run(out), out)
        self.assertEqual(mask_json({"author_token": "abc12345", "authorization": "Bearer abc12345", "api_key": "abc12345", "key_name": "primary", "monkey_key": "abc12345"}),
                         {"author_token": "***", "authorization": "***", "api_key": "***", "key_name": "primary", "monkey_key": "***"})
        self.assertEqual(json.loads(mask_text_structured('{"author_token": "abc12345", "dedup_key": "web|abc", "auth": {"x": "y"}}')), {"author_token": "***", "dedup_key": "web|abc", "auth": {"x": "***"}})

    def test_the_words_of_a_name_are_whole_words(self):
        self.assertEqual(mask_text("authority_token: abc12345"), "authority_token: ***")
        self.assertEqual(mask_text("keyboards_key: abc12345"), "keyboards_key: ***")
        self.assertEqual(mask_text("keys_name: abc12345"), "keys_name: abc12345")                      # a descriptor as the last word of a name of two words describes the secret and is none
        self.assertEqual(mask_text("authored_key: abc12345"), "authored_key: ***")
        self.assertEqual(mask_text("name: abc12345"), "name: abc12345")                                 # no stem at all


class Differential(unittest.TestCase):
    """A bounded, seeded differential: the oracle is this module's own text masker (`mask_text`). Each generated document is fed to `mask_text_structured` whole (with and without the last line break) and at one, two and three
    lines per call with one shared state, LF and CRLF; a marker `Zq<n>z` that `mask_text` hides and a feed prints is a leak (the rule of T5: over-hiding is the permitted direction). The families are the shapes the four review
    probes of `remote.py exec` used. `probe()` is the same generator with a larger count and an oracle of the caller's choice (the report of T5c ran it against `mask_text` at 56fbd048)."""
    SEEDS = (20261201, 20261202, 20261203)
    DOCUMENTS = 1200                                                                                       # per seed: 3,600 documents of the families below plus the 11 fixed ones, five feeds each; the measured 4 to 5 s of CPU on the build host (python3.12, root); the assertion allows 10 s
    SECRET_NAMES = ("secret", "api_keys", "tokens", "password", "passwd", "api_key", '"api_keys"', "'secret'", '"tokens"', "private_key", "credentials", "session")
    CHECK_NAMES = ("db_auth_check", "session_check", "cookie_check", "my_auth", "object_level_authorization", "broken-authentication", "session_fixation", "auth_bypass", "cookie_flags", "a.session-check")
    STATUS = ("pass", "passed", "fail", "failed", "skip", "ok", "error", "unknown", "new", "muted", "blocked", "pending")

    @staticmethod
    def family_entry(rnd, mark):
        """A secret-named bracket: closers, quotes and comments inside it, on the opener line and after it."""
        name, sep = rnd.choice(Differential.SECRET_NAMES), rnd.choice((": ", " = ", ":", "="))
        tail = rnd.choice(("", "", " it's", ' "', " // don't", " # x'", " x ]", " 'a'", " [", " {", " // we don't log", " \\", " ]\\"))
        lines = [name + sep + rnd.choice("[{") + tail]
        for _ in range(rnd.randint(1, 5)):
            lines.append(rnd.choice(("  %s" % mark(), '  "%s"' % mark(), "  pw: %s" % mark(), '  "k": "%s",' % mark(), "  ]", "  }", "  x ]", "  y }", "  it's", '  "', "  [", "  {", "  // c '", "  a: [", "]", "}",
                                     "]\\", "  foo \\", '  {"a": "%s"}' % mark(), '  ["%s", 1]' % mark(), "  note \"[x]\" %s" % mark(), "  Bearer %s]" % mark(), "  --token %s]" % mark())))
        lines += rnd.choice(([], ["]"], ["}"], ["]", "plain"], ["]\\", "%s" % mark()], ["  %s" % mark()]))
        return lines

    @staticmethod
    def family_scheme(rnd, mark):
        """`Bearer` and `Basic` values, including a scheme word that ends a line."""
        scheme = rnd.choice(("Bearer", "Basic", "bearer", "BASIC"))
        return rnd.choice((["Authorization: %s %s" % (scheme, mark())], ["x: %s " % scheme, mark() + " z"], ["see the %s" % scheme, "", "  ", mark()], ["%s %s]" % (scheme, mark()), "plain"],
                           ["secret: [", "%s " % scheme, mark(), "]", mark()], ["  Authorization: %s %s \\" % (scheme, mark()), "#fff %s" % mark()], ["curl -H 'Authorization: %s %s' u" % (scheme, mark())],
                           ["%s \\" % scheme, "%s %s" % (mark(), scheme), mark()], ['{"a": "%s %s", "b": 1}' % (scheme, mark())], ["Proxy-Authorization: %s %s = more %s" % (scheme, mark(), mark())]))

    @staticmethod
    def family_flags(rnd, mark):
        """Secret flags with and without a backslash line break."""
        flag = rnd.choice(("--token", "--password", "--pass", "--api-key", "--secret", "--cookie", "-u", "-b", "-sb", "-Lb", "-Lsb", "-vsb", "-4sb", "-#sb", "-LSsvkfsb"))
        value = rnd.choice(("%s" % mark(), "sid=%s" % mark(), "user:%s" % mark(), '"a=%s"' % mark(), "a=%s \\" % mark()))
        sep = rnd.choice((" ", " ", "=", " \\"))
        prefix = rnd.choice(("curl ", "", "  curl -s ", "wget "))
        if sep == " \\":
            return [prefix + flag + " \\", value] + rnd.choice(([], ["plain"], [mark()], ["x=%s" % mark()]))
        if flag in ("-sb", "-Lb", "-Lsb", "-vsb", "-4sb", "-#sb", "-LSsvkfsb") and rnd.random() < .5:
            return [prefix + flag + " " + mark() + "\\", rnd.choice(("sid=%s" % mark(), "x=y", "a=%s" % mark(), "plain"))] + rnd.choice(([], ["plain"]))
        if flag == "-b" and rnd.random() < .3:
            return [prefix + '-b"a=%s"' % mark(), "plain"]
        return [prefix + flag + sep + value] + rnd.choice(([], ["plain"], [mark()]))

    @staticmethod
    def family_check(rnd, mark):
        """Check names with a status word: the status is kept only when it is the whole value."""
        name, status = rnd.choice(Differential.CHECK_NAMES), rnd.choice(Differential.STATUS)
        tail = rnd.choice(("", "", " " + mark(), "; " + mark(), "," + mark(), " # " + mark(), "\\", " \\", "\t" + mark(), "   ", " (" + mark() + ")"))
        sep = rnd.choice((": ", ":", " = ", "="))
        lines = [rnd.choice(("", "  - ", "x = 1; ")) + name + sep + status + tail]
        if tail.endswith("\\"):
            lines.append(rnd.choice((mark(), "  " + mark() + " z", "plain")))
        if rnd.random() < .2:
            lines.insert(0, rnd.choice(Differential.SECRET_NAMES) + ": [")
            lines.append("]")
        if rnd.random() < .2:
            lines = ['{"%s": "%s %s", "n": 1}' % (name, status, mark())]
        return lines

    @staticmethod
    def family_block(rnd, mark):
        """A block scalar under a secret key."""
        head = rnd.choice(("password: |", "secret: >-", "token: |+", "api_key: >", 'secret: |-', "password: |  # note", "key: >2"))
        body = ["  " + rnd.choice((mark(), "line %s" % mark(), "  deeper %s" % mark(), "", "it's %s" % mark(), "] %s" % mark()))for _ in range(rnd.randint(1, 4))]
        return [head] + body + rnd.choice(([], ["plain: x"], ["tail %s" % mark()], ["  " + mark() + " \\", mark()]))

    @staticmethod
    def family_netrc(rnd, mark):
        """Records of the `machine ... login ... password ...` kind."""
        return rnd.choice((["machine h.example login u password %s" % mark()], ["machine h.example", "  login u", "  password %s" % mark()], ["default login u password %s \\" % mark(), mark()],
                           ["machine h.example login u password '%s' account a" % mark(), "plain"]))

    @staticmethod
    def family_export(rnd, mark):
        """`export NAME=` and `NAME="..."` with a secret name."""
        name = rnd.choice(("API_TOKEN", "DB_PASSWORD", "SECRET_KEY", "session_id", "AUTH", "cookie", "MY_KEY"))
        value = rnd.choice((mark(), '"%s"' % mark(), "'%s'" % mark(), '"a %s b"' % mark(), "%s\\" % mark(), '"%s' % mark(), "$(echo %s)" % mark()))
        lines = [rnd.choice(("export ", "", "  ", "set ")) + name + rnd.choice(("=", " = ", ": ")) + value]
        if value.endswith("\\"):
            lines.append(rnd.choice((mark(), "  %s" % mark(), "plain")))
        return lines + rnd.choice(([], ["plain"]))

    @staticmethod
    def family_connection(rnd, mark):
        """Connection strings with user-info, and secret query parameters."""
        return rnd.choice((["postgres://user:%s@db.example/app" % mark()], ["https://h.example/x?token=%s&a=b" % mark()], ["GET /x?a=1&key=%s HTTP/1.1" % mark()], ["redis://:%s@h.example:6379/0" % mark(), "plain"],
                           ["amqp://u:%s\\" % mark(), "@h.example/v"], ["mongodb://u:p%s\\" % mark(), "%s@h.example" % mark()], ["https://h.example/x?a=1&session=%s;x=1" % mark()],
                           ["curl 'https://h.example/y?api_key=%s&b=%s'" % (mark(), mark())], ["http://u:%s@h.example/a" % mark(), "?token=%s" % mark()]))

    @staticmethod
    def family_cookie(rnd, mark):
        """`Cookie` and `Set-Cookie` headers."""
        return rnd.choice((["Cookie: sid=%s; b=%s" % (mark(), mark())], ["Set-Cookie: sid=%s; Path=/; HttpOnly" % mark()], ["  -H 'Cookie: sid=%s' https://h.example" % mark()], ["Cookie: a=%s \\" % mark(), "b=%s" % mark()],
                           ["Set-Cookie: session=%s\\" % mark(), "  ; Secure %s" % mark()], ['{"Cookie": "sid=%s"}' % mark(), "plain"], ["cookie: a=1", "cookie: b=%s" % mark()], ["-H 'Set-Cookie: s=%s' \\" % mark(), "x"]))

    @staticmethod
    def family_json(rnd, mark):
        """JSON strings with escaped quotes and `\\n`, secret arrays and records."""
        return rnd.choice((['{"password": "a\\"%s", "n": 1}' % mark()], ['{"token": "x\\n%s", "ok": true}' % mark()], ['{"a": "q\\"", "secret": ["%s", "b\\"c"]}' % mark()], ['"api_keys": ["%s",' % mark(), '  "b\\"%s"' % mark(), "]"],
                           ['{', '  "secret": {', '    "a": "%s", "b": ["x\\"y"]' % mark(), "  },", '  "n": 1', "}"], ['{"note": "Authorization: Bearer %s ok"}' % mark()], ['{"x": "pass\\"%s"}' % mark()], ['"cookies": [{"name": "%s"}]' % mark(), "plain"],
                           ['{"note": "api_keys: [ a"}', mark(), '{"x": 1}'], ['{"db_auth_check": "pass %s"}' % mark()], ['"secret: [ "', mark(), "after"], ['{"curl": "-sb \\\\", "x": "%s"}' % mark()]))

    @staticmethod
    def family_misc(rnd, mark):
        """A long single token, Unicode, and a secret name split across a line break."""
        return rnd.choice((["token: " + "a" * 300 + mark()], ["pässword: %s" % mark(), "密码: x", "secret: %s é" % mark()], ["api_", "key: %s" % mark()], ["pass", "word: %s" % mark()], ["tok\\", "en: %s" % mark()],
                           ["secret: " + "x" * 5000 + mark()], ["秘密 token: %s ☃" % mark()], ["TOKEN=%s" % ("é" * 4 + mark())], ["session\\", "_id=%s" % mark()]))

    @staticmethod
    def family_colon(rnd, mark):
        """A secret key's quoted value followed by a colon (T5d, C1): the line lexes as JSON and the value used to be read as a key."""
        key = rnd.choice(('"password"', '"token"', '"session"', '"api_key"', '"db_auth_check"', '"secret"', '"cookie"', '"a_session_check"', '"x.auth"'))
        value = rnd.choice((mark(), "pass %s, _checkn" % mark(), "a %s b" % mark(), "%s\\\"x" % mark(), "ok %s" % mark(), "%s" % mark() + "é"))
        after = rnd.choice((":", ":", " :", "\t:", ": 1", ':"user": "u"', ': "x"', ":", ": true", ":\\", ": [", ': {"k": "%s"}' % mark()))
        text = key + rnd.choice((": ", ":", " : ")) + '"' + value + '"' + after
        lines = [rnd.choice(("%s", "{%s", "{%s}", '{"a": {%s}}', '{"a": %s', '[{%s}]', "  %s", '{"n": 1, %s')) % text]
        if rnd.random() < .3:
            lines += rnd.choice((["plain"], ["  \"k\": \"%s\"" % mark()], [mark()], ["}"]))
        return lines

    @staticmethod
    def family_cookie_bracket(rnd, mark):
        """A flag whose value runs on over a backslash line break inside a secret-named bracket, with a quote before it (T5d, C2): the base's flag value swallows the quote that closes it, and the bracket never closes."""
        opener = rnd.choice(("secret", "api_keys", "tokens", "password", "'secret'", '"tokens"')) + rnd.choice((": [", " = {", ": {", ":[", " = ["))
        flag = rnd.choice(("--cookie", "--cookie", "--token", "-b", "-sb", "--password", "-u", "--secret", "--api-key", "-Lsb", "--pass"))
        quote = rnd.choice(("'", "'", '"'))
        first = rnd.choice(("bash -c %%scurl %s \\", "x %%s%s \\", "  sh -c %%scurl -s %s \\", "run %%s%s \\")) % flag % quote
        second = rnd.choice(("$C%s\\" % quote, "$C%s\\" % quote, "%s\\" % quote, "a=1 %s\\" % quote, mark() + quote + "\\", "$C" + quote, "$C%s \\" % quote))
        blank = rnd.choice(("  ", "  ", "", "\t", "   "))
        lines = [opener, first, second]
        if rnd.random() < .85:
            lines.append(blank)
        lines += rnd.choice((["]"], ["}"], ["]", mark()], ["  " + mark(), "]"], ["]", "plain", mark()], ["  x ]", mark()]))
        if lines[-1] != mark() and rnd.random() < .6:
            lines.append(mark())
        return lines

    @staticmethod
    def family_pem(rnd, mark):
        """A private-key block (T5d late ledger, M3): bare, as a block scalar, in a multi-line quote, with or without an END line, and followed by lines of other families; the marker is the body."""
        kind = rnd.choice(("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "))
        begin, end = "-----BEGIN %sPRIVATE KEY-----" % kind, "-----END %sPRIVATE KEY-----" % kind
        body = ["  " * rnd.randint(0, 1) + rnd.choice((mark(), mark(), "", "x %s" % mark(), "]%s" % mark(), "'%s" % mark(), '"%s' % mark())) for _ in range(rnd.randint(1, 4))]
        head = rnd.choice((["private_key: |"], ["key: |-"], ["secret: >"], ['key: "' + begin], ["token = '" + begin], ["x: " + begin], ["note"], []))
        first = [] if head and head[0].endswith(begin) else ["  " + begin if rnd.random() < .4 else begin]
        tail = rnd.choice(([end], [end], [end + '"'], ["  " + end], [], [end + " " + begin, mark()], [end, "after: " + mark()], [end, "plain"]))
        return head + first + body + tail

    POOL = ("secret:", "api_keys:", "token=", "password:", "tokens: [", "secret = {", "[", "{", "]", "}", "'", '"', "it's", "//", "#", "/*", "\\", " \\", "Bearer", "Basic", "Authorization:", "curl", "-sb", "-Lsb", "-b", "-u",
            "--token", "--cookie", "-H", "pass", "ok", "failed", "x_check:", "db_auth_check:", "my_auth:", "session_check:", "cookie_flags:", "Set-Cookie:", "Cookie:", "machine", "login", "password", "export", "API_TOKEN=",
            "postgres://u:", "@h", "?token=", "&key=", "a=", "sid=", "|", ">-", ":", "=", ",", ";", "\u00e9", "plain", "x", "pw:", "\t")

    @staticmethod
    def family_pool(rnd, mark):
        """Lines of random pieces: names, flags, status words, closers, quotes and backslashes, glued with or without a blank."""
        lines = []
        for _ in range(rnd.randint(1, 6)):
            parts = [mark() if rnd.random() < .22 else rnd.choice(Differential.POOL) for _ in range(rnd.randint(1, 6))]
            lines.append(rnd.choice((" ", " ", "")).join(parts) + rnd.choice(("", "", "", "\\", " \\")))
        return lines

    FAMILIES = ("entry", "scheme", "flags", "check", "block", "netrc", "export", "connection", "cookie", "json", "misc", "pool", "colon", "cookie_bracket", "pem")
    FIXED = (                                                                                              # the review probes of T5 to T5d, verbatim
        ["api_keys: [ it's", "  foo ]", '  "k2k2k2k2"', "]"], ["secret = { don't", "  a: [", "  b ]", "  c ]", "  pw: hunter2hunter2", "}"], ["curl -sb \\", "a=Zq9z"], ["-sb Zq1z\\", "sid=abc"], ["curl -Lsb \\", "a=Zq9z"],
        ["db_auth_check: pass Zq1z"], ["session_check: ok Zq1z"], ["cookie_check: passed; Zq1z"], ["my_auth: pass\\", "Zq0z"], ["secret: [", "Bearer x]", "Zq0z"], ["x: Bearer ", "Zq0z z"],
        ['"password": "Zq1z":'], ['{"password": "Zq1z":"user": "u"}'], ['{"a": {"password": "Zq1z": 1}}'], ['"token": "Zq1z"\t:'], ['"password": "Zq1z" :'], ['{"db_auth_check": "pass Zq1z, _checkn": 1}'], ['{"session": "Zq1z":'],      # T5d, C1
        ["secret: [", "bash -c 'curl --cookie \\", "$C'\\", "  ", "]", "Zq1z"],                                  # T5d, C2
        ["private_key: |", "  " + pem("BEGIN"), "  Zq1z", "  " + pem("END"), "plain"], ['key: "' + pem("BEGIN", "RSA "), "Zq1z", pem("END", "RSA ") + '"', "plain"],     # plan 6: PEM blocks
    )

    @classmethod
    def document(cls, rnd, counter):
        def mark():
            counter[0] += 1
            return "Zq%dz" % counter[0]
        lines: List[str] = []
        for _ in range(rnd.choice((1, 1, 2, 2, 3))):
            lines += getattr(cls, "family_" + rnd.choice(cls.FAMILIES))(rnd, mark)
            lines += rnd.choice(([], [], ["plain: line"], [""], ["// note it's"]))
        return lines

    @staticmethod
    def feeds(lines, ending):
        """What `remote.py exec` can print for the document: whole (with and without the last line break), and one, two and three lines per call with one state."""
        joined = ending.join(lines)
        fed = {"whole": (mask_text_structured(joined), joined), "whole+": (mask_text_structured(joined + ending), joined + ending)}
        for per in (1, 2, 3):
            state, out = [], []
            for start in range(0, len(lines), per):
                out.append(mask_text_structured(ending.join(lines[start:start + per]) + ending, state))
            fed[str(per)] = ("".join(out), joined + ending)
        return fed

    @classmethod
    def leaks(cls, lines, ending, oracle):
        """`(feed name, marker, printed)` for every marker that `oracle` hides in a text and a feed prints."""
        found = []
        markers = re.findall(r"Zq\d+z|k2k2k2k2|hunter2hunter2", "\n".join(lines))
        for how, (shown, source) in cls.feeds(lines, ending).items():
            hidden_by_base = oracle(source)
            for marker in markers:
                if marker not in hidden_by_base and marker in shown:
                    found.append((how, marker, shown))
        return found

    @classmethod
    def probe(cls, family, seed, count, oracle=mask_text):
        """The leaks of `count` generated documents of one `family` (one of `FAMILIES`, or "mix" for several of them): `[(lines, ending, how, marker)]`."""
        rnd = random.Random(seed)
        counter = [0]
        found = []
        for _ in range(count):
            ending = "\r\n" if rnd.random() < .15 else "\n"
            if family == "mix":
                lines = cls.document(rnd, counter)
            else:
                def mark() -> str:
                    counter[0] += 1
                    return "Zq%dz" % counter[0]
                lines = getattr(cls, "family_" + family)(rnd, mark)
            for how, marker, _shown in cls.leaks(lines, ending, oracle):
                found.append((lines, ending, how, marker))
        return found

    def test_no_marker_that_the_text_masker_hides_is_printed(self):
        start = time.process_time()
        total = 0
        for lines in self.FIXED:
            for ending in ("\n", "\r\n"):
                self.assertEqual(self.leaks(lines, ending, mask_text), [], (lines, ending))
        for seed in self.SEEDS:
            rnd = random.Random(seed)
            counter = [0]
            for _ in range(self.DOCUMENTS):
                lines = self.document(rnd, counter)
                ending = "\r\n" if rnd.random() < .15 else "\n"
                total += 1
                found = self.leaks(lines, ending, mask_text)
                self.assertEqual(found[:1], [], (seed, lines, ending))
        self.assertEqual(total, len(self.SEEDS) * self.DOCUMENTS)
        self.assertLess(time.process_time() - start, 10.0)


class MaskJson(unittest.TestCase):
    """`mask_json`: the parsed form. A string is masked on its own, a number, a boolean and null never are, and the shape of the document is the one it had."""

    def test_only_strings_are_masked_and_the_shape_stays(self):
        node = {"token_budget": 12000, "api_key": "demo-key-value-1234", "ok": True, "none": None, "route": "GET /session:", "tokens": ["a1", "b2"], "bearerAuth": {"type": "http"},
                "note": "send Authorization: Bearer demo-bearer-value-abc123 now", "object_level_authorization": "passed", "n": [1, 2.5, {"password": "x1y2z3w4"}]}
        out = mask_json(node)
        self.assertEqual(out, {"token_budget": 12000, "api_key": "***", "ok": True, "none": None, "route": "GET /session:", "tokens": ["***", "***"], "bearerAuth": {"type": "***"},
                               "note": "send Authorization: ***", "object_level_authorization": "passed", "n": [1, 2.5, {"password": "***"}]})
        self.assertEqual(mask_json(out), out)
        self.assertEqual(node["api_key"], "demo-key-value-1234")                                   # the input is not changed

    def test_every_string_under_a_secret_named_key_is_masked_at_any_depth(self):                  # review of T5, Critical 2
        node = {"cookies": [{"name": "sid", "value": "s3cr3tvalue", "secure": True, "maxAge": 300}], "auth": {"data": {"deep": ["deep-demo-3333", 7]}, "ok_flag": None},
                "other": [{"name": "kept", "n": 1}], "object_level_authorization": "passed", "session": {"object_level_authorization": "passed", "id": "abc"}}
        self.assertEqual(mask_json(node), {"cookies": [{"name": "***", "value": "***", "secure": True, "maxAge": 300}], "auth": {"data": {"deep": ["***", 7]}, "ok_flag": None},
                                           "other": [{"name": "kept", "n": 1}], "object_level_authorization": "passed", "session": {"object_level_authorization": "passed", "id": "***"}})

    def test_a_number_that_is_a_known_value_is_masked_and_other_numbers_stay(self):                # review of T5, Critical 1
        doc = {"otp": 482913, "code": "482913", "list": [482913, 7], "k": {"a": 482913, "b": 1.5}, "flag": True}
        self.assertEqual(mask_json(doc, {"482913"}), {"otp": "***", "code": "***", "list": ["***", 7], "k": {"a": "***", "b": 1.5}, "flag": True})
        self.assertEqual(mask_json(doc), doc)                                                      # no known value: numbers are numbers
        self.assertEqual(mask_json({"pin": 1.5, "n": 15}, {"1.5"}), {"pin": "***", "n": 15})

    def test_the_values_pass_comes_first(self):
        value = "demo-pin-481516"
        self.assertEqual(mask_json({"msg": "pin %s here" % value, "k": ["x", value]}, value_forms(value)), {"msg": "pin *** here", "k": ["x", "***"]})
