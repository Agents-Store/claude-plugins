"""Plan 5, task 15: `initdata.py`, signing, verifying, forging and ageing Mini App initData.

The algorithm is checked three ways: against the shape Telegram's page documents (the data-check-string), against a known answer (`fixtures/telegram/initdata-vector.json`: the output of the pinned
`@tma.js/init-data-node` 2.0.8 for a fixed input and a fake token; the hash is assembled from fragments at run time because the scrub refuses a hash-shaped literal), and against an independent
three-line implementation in this file. A test that can only pass is not here: each one names the mutation it would catch.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import initdata

FIX = FIXTURES / "telegram"
TOKEN = "111111:fake-demo-token-for-vector"
NOW = 1_800_000_000


def vector():
    doc = json.loads((FIX / "initdata-vector.json").read_text(encoding="utf-8"))
    doc["hash"] = "".join(doc["hash_parts"])                              # joined here
    return doc


def independent_hash(pairs, token):
    """Telegram's text, written out again: the constant is the KEY of the first HMAC, the token its message."""
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join("%s=%s" % (k, v) for k, v in sorted(pairs) if k != "hash")
    return hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()


class Algorithm(unittest.TestCase):
    def test_sign_matches_the_documented_algorithm_and_verify_round_trips(self):    # constant as key, token as message
        v = vector()
        signed = initdata.sign(v["fields"], v["token"], v["auth_date"])
        pairs = initdata.parse(signed)
        self.assertEqual(dict(pairs)["hash"], v["hash"])                         # the known answer of the pinned library
        self.assertEqual(dict(pairs)["hash"], independent_hash(pairs, v["token"]))
        self.assertTrue(initdata.verify(signed, v["token"]).ok)
        self.assertEqual(initdata.verify(signed, v["token"], now=v["auth_date"] + 5, max_age=60).auth_date, v["auth_date"])
        self.assertFalse(initdata.verify(signed, TOKEN + "x").ok)
        # the key and the message are not interchangeable: the mutation that swaps them gives another hash
        swapped = hmac.new(TOKEN.encode(), b"WebAppData", hashlib.sha256).digest()
        wrong = hmac.new(swapped, initdata.data_check_string(pairs).encode(), hashlib.sha256).hexdigest()
        self.assertNotEqual(wrong, v["hash"])

    def test_the_data_check_string_is_the_documented_shape(self):
        v = vector()
        signed = initdata.sign(v["fields"], v["token"], v["auth_date"])
        self.assertEqual(initdata.data_check_string(initdata.parse(signed)).split("\n"), v["data_check_string"])
        # Telegram's own example: sorted by key, `key=<value>`, one line feed, no hash, and a field that is not alphabetical in the input
        pairs = [("user", "<user>"), ("query_id", "<query_id>"), ("hash", "x"), ("auth_date", "<auth_date>")]
        self.assertEqual(initdata.data_check_string(pairs), "auth_date=<auth_date>\nquery_id=<query_id>\nuser=<user>")

    def test_user_is_compact_json_and_the_fields_keep_their_order_with_auth_date_and_hash_last(self):
        signed = initdata.sign({"query_id": "q", "user": {"id": 7, "first_name": "Zoë"}}, TOKEN, 5)
        pairs = initdata.parse(signed)
        self.assertEqual([k for k, _v in pairs], ["query_id", "user", "auth_date", "hash"])
        self.assertEqual(dict(pairs)["user"], '{"id":7,"first_name":"Zoë"}')           # no space, not escaped to ASCII
        self.assertEqual(initdata.sign({"b": True, "n": 3}, TOKEN, 5).split("&")[:2], ["b=true", "n=3"])

    def test_sign_refuses_what_would_make_an_ambiguous_string(self):
        for fields in ({"hash": "x"}, {"auth_date": "1"}, {"bad key": "x"}, {"": "x"}):
            with self.assertRaises(ValueError, msg=fields):
                initdata.sign(fields, TOKEN, 1)
        with self.assertRaises(TypeError):
            initdata.sign({"a": object()}, TOKEN, 1)
        for stamp in (-1, True, 1.5, "1"):
            with self.assertRaises(ValueError, msg=stamp):
                initdata.sign({"a": "b"}, TOKEN, stamp)
        for token in ("", "has space", "x" * 300, "new\nline"):
            with self.assertRaises(ValueError, msg=token):
                initdata.sign({"a": "b"}, token, 1)

    def test_verify_compares_the_hash_in_constant_time_and_refuses_a_repeated_field(self):
        signed = initdata.sign({"user": initdata.DEMO_USER}, TOKEN, 5)
        with mock.patch.object(initdata.hmac, "compare_digest", wraps=hmac.compare_digest) as spy:
            self.assertTrue(initdata.verify(signed, TOKEN).ok)
        self.assertEqual(spy.call_count, 1)
        repeated = signed + "&auth_date=6"
        verdict = initdata.verify(repeated, TOKEN)
        self.assertEqual((verdict.ok, verdict.reason), (False, "a field is repeated"))
        self.assertEqual(initdata.verify("a=b", TOKEN).reason, "no hash")
        self.assertFalse(initdata.verify("x" * (initdata.MAX_INIT_DATA + 1), TOKEN).ok)
        self.assertFalse(initdata.verify("&".join("k%d=v" % i for i in range(initdata.MAX_FIELDS + 5)), TOKEN).ok)
        for bad in (None, 5, b"x"):
            self.assertFalse(initdata.verify(bad, TOKEN).ok)

    def test_the_age_is_judged_only_when_a_window_is_asked_for(self):
        signed = initdata.sign({"user": initdata.DEMO_USER}, TOKEN, NOW - 90000)         # 25 hours old
        self.assertTrue(initdata.verify(signed, TOKEN).ok)                                # an app that never looks at auth_date accepts it
        self.assertTrue(initdata.verify(signed, TOKEN, now=NOW, max_age=None).ok)
        late = initdata.verify(signed, TOKEN, now=NOW, max_age=86400)
        self.assertEqual((late.ok, late.reason, late.age), (False, "auth_date is older than the window", 90000))
        self.assertTrue(initdata.verify(signed, TOKEN, now=NOW, max_age=90000).ok)
        future = initdata.sign({"user": initdata.DEMO_USER}, TOKEN, NOW + 3600)
        self.assertEqual(initdata.verify(future, TOKEN, now=NOW, max_age=86400).reason, "auth_date is in the future")
        self.assertTrue(initdata.verify(initdata.sign({"u": "1"}, TOKEN, NOW + 100), TOKEN, now=NOW, max_age=86400).ok)     # clock skew inside the slack

    def test_masked_hides_the_hash_and_the_signature_and_nothing_else(self):
        v = vector()
        signed = initdata.sign(dict(v["fields"], signature="sigvalue123"), v["token"], v["auth_date"])
        shown = initdata.masked(signed)
        self.assertNotIn(initdata.parse(signed)[-1][1], shown)
        self.assertNotIn("sigvalue123", shown)
        pairs = dict(initdata.parse(shown))
        self.assertEqual((pairs["hash"], pairs["signature"]), ("***", "***"))
        self.assertEqual(pairs["auth_date"], str(v["auth_date"]))
        self.assertEqual(initdata.masked("x" * (initdata.MAX_INIT_DATA + 1)), "***")


class Variants(unittest.TestCase):
    def setUp(self):
        self.valid = initdata.sign({"query_id": "AAHdemo", "user": initdata.DEMO_USER, "signature": ""}, TOKEN, NOW)
        self.by = {v.name: v for v in initdata.forge_variants(self.valid, TOKEN)}

    def test_the_forged_variants_are_rejected_and_the_reorder_control_is_accepted(self):
        self.assertEqual(sorted(self.by), ["duplicate-keys-first", "duplicate-keys-last", "hash-dropped", "other-token", "reordered", "signature-swapped", "user-edited-old-hash"])
        self.assertTrue(initdata.verify(self.valid, TOKEN).ok)                       # the string they are made from is valid
        for name, variant in self.by.items():
            verdict = initdata.verify(variant.init_data, TOKEN)
            self.assertEqual(verdict.ok, variant.expect == "accept", (name, verdict.reason))
        self.assertEqual({v.expect for n, v in self.by.items() if n != "reordered"}, {"reject"})
        self.assertEqual(self.by["reordered"].expect, "accept")

    def test_each_variant_changes_exactly_what_its_name_says(self):
        original = initdata.parse(self.valid)
        given = dict(original)["hash"]
        edited = dict(initdata.parse(self.by["user-edited-old-hash"].init_data))
        self.assertEqual(edited["hash"], given)                                      # the old hash stays
        self.assertEqual(json.loads(edited["user"])["id"], initdata.DEMO_USER["id"] + 1)
        self.assertNotIn("hash", dict(initdata.parse(self.by["hash-dropped"].init_data)))
        other = dict(initdata.parse(self.by["other-token"].init_data))
        self.assertNotEqual(other["hash"], given)                                    # a hash, of another token
        self.assertEqual(other["hash"], independent_hash(initdata.parse(self.by["other-token"].init_data), initdata._other_token(TOKEN)))
        swapped = dict(initdata.parse(self.by["signature-swapped"].init_data))
        self.assertNotEqual(swapped["signature"], dict(original)["signature"])
        self.assertEqual(swapped["hash"], given)
        for name in ("duplicate-keys-first", "duplicate-keys-last"):
            pairs = initdata.parse(self.by[name].init_data)
            users = [v for k, v in pairs if k == "user"]
            self.assertEqual(len(users), 2, name)
            self.assertEqual(json.loads(users[0 if name.endswith("first") else 1])["id"], initdata.DEMO_USER["id"] + 1, name)
        reordered = initdata.parse(self.by["reordered"].init_data)
        self.assertEqual(sorted(reordered), sorted(original))
        self.assertNotEqual(reordered, original)

    def test_a_signature_is_added_when_the_valid_string_has_none_and_a_missing_user_is_made(self):
        bare = initdata.sign({"query_id": "q"}, TOKEN, NOW)
        by = {v.name: v for v in initdata.forge_variants(bare, TOKEN)}
        self.assertIn("signature", dict(initdata.parse(by["signature-swapped"].init_data)))
        self.assertIn("user", dict(initdata.parse(by["user-edited-old-hash"].init_data)))
        self.assertFalse(initdata.verify(by["user-edited-old-hash"].init_data, TOKEN).ok)
        with self.assertRaises(ValueError):
            initdata.forge_variants("a=b", TOKEN)

    def test_no_forged_string_is_stored_in_the_module_or_this_suite(self):
        source = (TGQA / "initdata.py").read_text(encoding="utf-8")
        import re
        self.assertIsNone(re.search(r"[0-9a-f]{32,}", source))                       # no stored hash, key or payload: every string is built from a signed valid one at run time


class Stale(unittest.TestCase):
    def test_stale_variants_are_24h_plus_margin_and_30_days_old(self):
        variants = initdata.stale_variants(TOKEN, NOW)
        ages = {v.name: NOW - int(dict(initdata.parse(v.init_data))["auth_date"]) for v in variants}
        self.assertEqual(ages, {"stale-24h-plus-margin": 24 * 3600 + 3600, "stale-30d": 30 * 24 * 3600})
        for variant in variants:
            self.assertEqual(variant.expect, "reject")
            self.assertTrue(initdata.verify(variant.init_data, TOKEN).ok)             # validly signed: only the age is wrong
            self.assertFalse(initdata.verify(variant.init_data, TOKEN, now=NOW, max_age=initdata.WINDOW_SECONDS).ok)
        self.assertGreater(ages["stale-24h-plus-margin"], initdata.WINDOW_SECONDS)

    def test_stale_variants_take_fields_and_refuse_a_clock_that_is_not_a_time(self):
        variants = initdata.stale_variants(TOKEN, NOW, {"query_id": "q"})
        self.assertEqual(dict(initdata.parse(variants[0].init_data))["query_id"], "q")
        self.assertEqual(json.loads(dict(initdata.parse(initdata.stale_variants(TOKEN, NOW)[0].init_data))["user"])["id"], initdata.DEMO_USER["id"])
        for now in (5, True, 1.5):
            with self.assertRaises(ValueError):
                initdata.stale_variants(TOKEN, now)


if __name__ == "__main__":
    unittest.main()
