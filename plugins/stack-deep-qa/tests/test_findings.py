from __future__ import annotations

import json
import subprocess
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import ledger
import random
import re
import time

import findings as findings_module
import qa_guard
from findings import FindingError, STATIC_ORACLES, add, is_confirmed, load, mask_text, normalize
from state import new_run

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

FINDINGS_PY = DEEPQA / "findings.py"

BUG = {"title": "Checkout throws on an empty cart", "surface": "web", "kind": "bug", "severity": "high",
       "confidence": "high", "oracle": "pageerror", "oracle_level": 1, "route": "/checkout",
       "signature": "TypeError: cart.items is undefined", "flow": "checkout",
       "reproductions": {"passed": 2, "attempts": 3}, "evidence": ["evidence/trace.zip"]}
SEC = {"title": "Reflected XSS in search", "surface": "security", "kind": "security", "severity": "high",
       "confidence": "high", "oracle": "dast", "oracle_level": 1, "route": "/search", "signature": "xss-reflected-q",
       "cwe": "CWE-79", "location": {"uri": "https://staging.example.test/search", "parameter": "q"},
       "reproductions": {"passed": 3, "attempts": 3}, "evidence": ["evidence/xss-request.txt"]}


def problems(raw):
    try:
        normalize(raw)
    except FindingError as exc:
        return exc.problems
    return []


def fp(root, *args, **kw):                                                         # S5: the script's own `main` in this process; `fp_process` starts the real one
    return run_main(findings_module, "--root", str(root), *args, cwd=root, **kw)


def fp_process(root, *args, **kw):
    return run_py(FINDINGS_PY, "--root", str(root), *args, cwd=root, **kw)


class Identity(unittest.TestCase):
    def test_fingerprint_is_stable_and_ignores_prose(self):
        a, b = normalize(BUG), normalize({**BUG, "title": "Other words", "steps": ["x"]})
        self.assertEqual(a["id"], b["id"])
        self.assertRegex(a["id"], r"^DQ-[0-9a-f]{8}$")
        self.assertRegex(a["fingerprint"], r"^[0-9a-f]{16}$")
        self.assertEqual(a["schema"], "deep-qa/finding@1")
        self.assertEqual(a["status"], "new")
        self.assertEqual(a["dedup_key"], a["fingerprint"])           # not a security finding
        self.assertNotEqual(a["id"], normalize({**BUG, "route": "/cart"})["id"])

    def test_security_dedup_key_uses_cwe_url_and_parameter(self):
        x = normalize({**SEC, "location": {"uri": "https://Staging.example.test/search?b=2&a=1#f", "parameter": "q"}})
        y = normalize({**SEC, "location": {"uri": "https://staging.example.test/search?a=1&b=2", "parameter": "q"}})
        self.assertEqual(x["dedup_key"], y["dedup_key"])
        other = normalize({**SEC, "location": {"uri": "https://staging.example.test/search", "parameter": "page"}})
        self.assertNotEqual(x["dedup_key"], other["dedup_key"])
        self.assertNotEqual(x["dedup_key"], x["fingerprint"])

    def test_dedup_key_falls_back_to_file_line_then_route(self):                 # R51
        base = {k: v for k, v in SEC.items() if k not in ("location", "evidence")}
        base.update(oracle="sast", reproductions={"passed": 1, "attempts": 1})
        a = normalize({**base, "location": {"file": "src/a.py", "line": 3}})
        b = normalize({**base, "location": {"file": "src/a.py", "line": 4}})
        c = normalize(base)
        d = normalize({**base, "route": "/other"})
        self.assertEqual(len({a["dedup_key"], b["dedup_key"], c["dedup_key"], d["dedup_key"]}), 4)
        self.assertEqual(c["dedup_key"], normalize({**base, "signature": "different"})["dedup_key"])


class Rules(unittest.TestCase):
    def test_level_three_oracles_are_observations_only(self):
        with self.assertRaisesRegex(FindingError, "observation"):
            normalize({**BUG, "oracle_level": 3})
        self.assertEqual(normalize({**BUG, "oracle_level": 3, "kind": "observation"})["kind"], "observation")

    def test_dynamic_security_findings_need_evidence(self):
        with self.assertRaisesRegex(FindingError, "no exploit, no report"):
            normalize({**SEC, "evidence": []})
        with self.assertRaisesRegex(FindingError, "no exploit, no report"):
            normalize({k: v for k, v in SEC.items() if k != "evidence"})
        for oracle in sorted(STATIC_ORACLES):
            normalize({**SEC, "oracle": oracle, "evidence": []})

    def test_a_name_list_oracle_needs_no_evidence_and_the_message_names_the_oracle_otherwise(self):       # gap 25
        for oracle in sorted(STATIC_ORACLES):
            self.assertEqual(normalize({**SEC, "oracle": oracle, "evidence": []})["oracle"], oracle)
        for surface, folder in (("security", "evidence/security/ or evidence/dast/"), ("api", "evidence/api/")):
            with self.assertRaises(FindingError) as raised:
                normalize({**SEC, "surface": surface, "oracle": "policy-check", "evidence": []})
            text = str(raised.exception)
            self.assertIn("the oracle policy-check", text)                  # which oracle asked
            self.assertIn(folder, text)                                     # where the file goes
            self.assertIn("STATIC_ORACLES", text)                           # and which ones need none
            self.assertNotIn("dynamic oracle", text)                        # an oracle that is on no list is not called dynamic

    def test_confirmation_needs_two_of_three_for_dynamic_and_one_for_static(self):
        self.assertFalse(is_confirmed(normalize({**BUG, "reproductions": {"passed": 1, "attempts": 3}})))
        self.assertTrue(is_confirmed(normalize({**BUG, "reproductions": {"passed": 2, "attempts": 3}})))
        self.assertTrue(is_confirmed(normalize({**SEC, "oracle": "sast", "evidence": [],
                                                "reproductions": {"passed": 1, "attempts": 1}})))
        self.assertFalse(is_confirmed(normalize({**BUG, "status": "muted"})))
        self.assertFalse(is_confirmed(normalize({**BUG, "kind": "observation"})))

    def test_reproductions_are_consistent(self):
        for bad in ({"passed": 4, "attempts": 3}, {"passed": 0, "attempts": 0}, {"passed": -1, "attempts": 3},
                    {"passed": True, "attempts": 3}, {"passed": 1}, {"passed": 1, "attempts": 3, "extra": 1}):
            with self.subTest(bad=bad):
                self.assertTrue(problems({**BUG, "reproductions": bad}))

    def test_evidence_paths_stay_inside_the_run(self):                                # Review Focus 5
        for bad in ["../../outside.txt", "/tmp/outside.txt", "evidence/../../x", "trace.zip", "evidence/",
                    "evidence/a/../b", "evidence\\x.txt", "evidence//x", "evidence/x\ny", "C:/x", "evidence/a b.png"]:
            with self.subTest(path=bad):
                with self.assertRaises(FindingError):
                    normalize({**BUG, "evidence": [bad]})
        self.assertEqual(normalize({**BUG, "evidence": ["evidence/shots/a-1.png"]})["evidence"],
                         ["evidence/shots/a-1.png"])

    def test_every_problem_is_collected_before_raising(self):                         # R50
        found = problems({**BUG, "severity": "huge", "confidence": "sure", "oracle_level": True, "title": "a\nb"})
        self.assertGreaterEqual(len(found), 4)

    def test_required_fields_and_enums(self):
        for key in ("title", "surface", "kind", "severity", "confidence", "oracle", "oracle_level", "route",
                    "signature", "reproductions"):
            with self.subTest(missing=key):
                self.assertTrue(problems({k: v for k, v in BUG.items() if k != key}))
        for key, bad in (("surface", "desktop"), ("kind", "feature"), ("severity", "urgent"), ("confidence", "sure"),
                         ("status", "open"), ("oracle", "Has Space"), ("oracle_level", 4), ("oracle_level", "1"),
                         ("flow", "a/b"), ("cwe", "CWE-0"), ("cwe", "79"), ("title", "x" * 201), ("title", "  "),
                         ("route", "")):
            with self.subTest(key=key, bad=bad):
                self.assertTrue(problems({**BUG, key: bad}))

    def test_unknown_fields_are_typos(self):
        self.assertTrue(problems({**BUG, "severty": "low"}))

    def test_computed_fields_must_match_the_finding(self):
        good = normalize(BUG)
        self.assertEqual(normalize(good), good)
        for key in ("schema", "fingerprint", "id", "dedup_key"):
            with self.subTest(key=key):
                found = problems({**good, key: "x"})
                self.assertTrue(any(key in p and "does not match" in p for p in found), found)

    def test_types_are_strict(self):
        for key, bad in (("steps", "one"), ("steps", [1]), ("evidence", "evidence/a"), ("env", ["x"]),
                         ("env", {"colour": "red"}), ("env", {"seed": 1.5}), ("env", {"seed": True}),
                         ("location", ["x"]), ("location", {"host": "x"}), ("location", {"line": True}),
                         ("location", {"line": 0}), ("location", {"line": "3"}), ("expected", 3)):
            with self.subTest(key=key, bad=bad):
                self.assertTrue(problems({**BUG, key: bad}))
        ok = normalize({**BUG, "env": {"commit": "abc", "seed": 7}, "steps": ["open"], "expected": "a", "actual": "b"})
        self.assertEqual(ok["env"], {"commit": "abc", "seed": 7})

    def test_location_uri_and_file(self):
        for bad in ("https://user:pw@staging.example.test/x", "https://staging.example.test@evil.example.test/x",
                    "ftp://staging.example.test/x", "/relative/path", "https://", "https://staging.example.test:abc/x",
                    "https://staging.example.test/a b"):
            with self.subTest(uri=bad):
                self.assertTrue(problems({**SEC, "location": {"uri": bad}}))
        for bad in ("/tmp/x.py", "../x.py", "src/../x.py", "src\\x.py", ""):
            with self.subTest(file=bad):
                self.assertTrue(problems({**SEC, "location": {"file": bad}}))
        for ok in ("http://192.0.2.7/x", "wss://staging.example.test/socket", "https://[2001:db8::1]/x"):
            with self.subTest(uri=ok):
                self.assertEqual(problems({**SEC, "location": {"uri": ok}}), [])

    def test_a_route_carrying_a_credential_is_refused(self):                          # Review Focus 4
        self.assertTrue(problems({**BUG, "route": "https://admin:s3cret@staging.example.test/checkout"}))
        self.assertEqual(problems({**BUG, "route": "https://staging.example.test/checkout"}), [])

    def test_a_credential_url_never_reaches_the_file(self):                           # Review Focus 4
        run = _run_dir(self)
        with self.assertRaises(FindingError):
            add(run, {**SEC, "location": {"uri": "https://admin:s3cret@staging.example.test/x"}})
        self.assertFalse((run / "findings.jsonl").exists())


def _run_dir(test):
    root = make_project(test, {})
    return root / ".deep-qa" / "runs" / new_run(root, "quick")


PLANTED = "hunter2-example"
SHAPES = (                                                    # (input, expected after masking)
    ("see https://jane:%s@staging.example.test/x" % PLANTED, "see https://***@staging.example.test/x"),
    ("Authorization: Bearer %s" % PLANTED, "Authorization: ***"),
    ("sent Bearer %s today" % PLANTED, "sent Bearer *** today"),
    ("header Basic %s end" % PLANTED, "header Basic *** end"),
    ("GET /x?token=%s&page=2" % PLANTED, "GET /x?token=***&page=2"),
    ("GET /x?page=2&api_key=%s" % PLANTED, "GET /x?page=2&api_key=***"),
    ("API_KEY=%s" % PLANTED, "API_KEY=***"),
    ("set SESSION_ID='%s' now" % PLANTED, "set SESSION_ID='***' now"),
    ("password: %s" % PLANTED, "password: ***"),
    ('{"password": "%s", "page": 2}' % PLANTED, '{"password": "***", "page": 2}'),
    ("{'token':'%s'}" % PLANTED, "{'token':'***'}"),
    ("X-Api-Key: %s" % PLANTED, "X-Api-Key: ***"),
    ("Cookie: sid=%s; theme=dark" % PLANTED, "Cookie: ***"),
    ("curl --password %s https://staging.example.test" % PLANTED, "curl --password *** https://staging.example.test"),
    ("curl --token=%s" % PLANTED, "curl --token=***"),
    ("curl -u jane:%s https://staging.example.test" % PLANTED, "curl -u *** https://staging.example.test"),
    ("curl -ujane:%s" % PLANTED, "curl -u***"),
    ("curl -b %s" % PLANTED, "curl -b ***"),
    ("curl --cookie 'sid=%s' -X GET" % PLANTED, "curl --cookie *** -X GET"),
    ("curl -H 'Authorization: Bearer %s' -H 'Accept: text/html'" % PLANTED, "curl -H 'Authorization: ***' -H 'Accept: text/html'"),
)
KEPT = ('{"authenticated": true}', "auth: false", "session=null", "TOKEN=TRUE", "Authenticated: True", "password: null")
CORPUS = tuple(i for i, _ in SHAPES) + KEPT + (
    "", "***", "Bearer ***", "token=***", "a: b", "Cookie: a=b; c=d", "-u", "--password", "--password=", "KEY=",
    'password: "x y"', "'token': 'abc'", "-b -b -b", "-u -u x", "Authorization: Basic Basic", "X-Api-Key:",
    "--token --token x", "https://***@h.example.test", "https://a:b@c:d@h.example.test", "token: token: x",
    "key=key=key", "auth=Bearer abc", "session: a\nb", "-H 'Cookie: a=b' --user=x", "password=\"a b\"",
)


class Masking(unittest.TestCase):                                                  # R71, Review Focus 4
    def test_every_shape_is_masked(self):
        for raw, expected in SHAPES:
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), expected)
                self.assertNotIn(PLANTED, mask_text(raw))

    def test_every_free_text_field_is_masked(self):
        fields = {
            "title": lambda v: {"title": v}, "signature": lambda v: {"signature": v},
            "route": lambda v: {"route": v}, "expected": lambda v: {"expected": v},
            "actual": lambda v: {"actual": v}, "rule_id": lambda v: {"rule_id": v},
            "steps": lambda v: {"steps": ["open the page", v]}, "env": lambda v: {"env": {"commit": v}},
        }
        for name, build in fields.items():
            for raw, expected in SHAPES:
                if name == "route" and "://" in raw:
                    continue                                      # userinfo in a route is refused, not masked
                with self.subTest(field=name, raw=raw[:30]):
                    f = normalize({**BUG, **build(raw)})
                    value = f[name]
                    value = value[-1] if name == "steps" else value["commit"] if name == "env" else value
                    self.assertEqual(value, expected)
                    self.assertNotIn(PLANTED, json.dumps(f))

    def test_the_query_of_location_uri_is_masked_and_userinfo_is_still_refused(self):
        f = normalize({**SEC, "location": {"uri": "https://staging.example.test/s?q=1&access_token=%s" % PLANTED,
                                           "parameter": "q"}})
        self.assertEqual(f["location"]["uri"], "https://staging.example.test/s?q=1&access_token=***")
        self.assertTrue(problems({**SEC, "location": {"uri": "https://jane:%s@staging.example.test/" % PLANTED}}))
        self.assertTrue(problems({**BUG, "route": "https://jane:%s@staging.example.test/" % PLANTED}))

    def test_validated_shapes_are_not_masked(self):
        f = normalize({**SEC, "location": {"uri": "https://staging.example.test/s", "parameter": "session-token",
                                           "method": "GET"}})
        self.assertEqual((f["location"]["parameter"], f["location"]["method"]), ("session-token", "GET"))
        self.assertEqual(normalize({**BUG, "flow": "auth-flow"})["flow"], "auth-flow")

    def test_true_false_and_null_are_kept(self):
        for raw in KEPT:
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), raw)
        self.assertEqual(normalize({**BUG, "actual": '{"authenticated": true}'})["actual"], '{"authenticated": true}')

    def test_plain_text_is_left_alone(self):
        for raw in ("Checkout throws on an empty cart", "TypeError: cart.items is undefined", "GET /search?q=1&page=2",
                    "click -H but nothing else", "Timeout: 30s", "status: 500"):
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), raw)

    def test_masking_is_a_fixed_point(self):
        for raw in CORPUS:
            with self.subTest(raw=raw):
                once = mask_text(raw)
                self.assertEqual(mask_text(once), once)

    def test_masking_is_a_fixed_point_on_random_text(self):
        parts = ["token", "=", ":", " ", "-u", "-b", "--password", "--token", "Bearer", "Basic", "***", "x", "a:b",
                 "key", "?", "&", "'", '"', "true", "null", "Cookie", "auth", "\n", ",", ";", "https://", "@", "/", "{", "[", "\\\\", "Authorization", "password", "-H", "\'"]
        rng = random.Random(71)
        for _ in range(3000):
            raw = "".join(rng.choice(parts) for _ in range(rng.randint(1, 10)))
            once = mask_text(raw)
            self.assertEqual(mask_text(once), once, raw)

    def test_normalize_is_idempotent_and_keeps_the_identity_of_the_masked_text(self):
        raw = {**BUG, "title": "Login fails: password=%s" % PLANTED, "steps": ["curl --token %s" % PLANTED],
               "actual": "Authorization: Bearer %s" % PLANTED, "env": {"commit": "token=%s" % PLANTED}}
        once = normalize(raw)
        self.assertEqual(normalize(once), once)
        self.assertEqual(once["title"], "Login fails: password=***")
        again = normalize({**raw, "title": "Login fails: password=other-example"})
        self.assertEqual(once["id"], again["id"])                         # the same masked finding

    def test_add_and_validate_keep_no_secret_on_disk(self):
        root = make_project(self, {})
        rid = new_run(root, "quick")
        run = root / ".deep-qa" / "runs" / rid
        raw = {**BUG, "title": "Login fails with password=%s" % PLANTED,
               "steps": ["curl -u jane:%s https://staging.example.test/login" % PLANTED],
               "actual": '{"token": "%s", "authenticated": true}' % PLANTED}
        f, created = add(run, raw)
        self.assertTrue(created)
        self.assertNotIn(PLANTED, (run / "findings.jsonl").read_text())
        self.assertNotIn(PLANTED, (run / "ledger.jsonl").read_text())
        v = fp(root, "validate", "--run", rid)
        self.assertEqual((v.returncode, json.loads(v.stdout)), (0, {"findings": 1}))
        self.assertEqual(load(run)[0], f)
        self.assertNotIn(PLANTED, json.dumps(load(run)))
        r = fp(root, "add", "--run", rid, "--json", json.dumps(raw))
        self.assertEqual((r.returncode, json.loads(r.stdout)["created"]), (0, False))
        self.assertNotIn(PLANTED, r.stdout + r.stderr)


QUOTED_FORMS = (                                              # (input, expected after masking)
    ('password: "%s"' % PLANTED, 'password: "***"'),
    ('password:"%s"' % PLANTED, 'password:"***"'),
    ("secret: '%s'" % PLANTED, "secret: '***'"),
    ('PASSWORD="%s x"' % PLANTED, 'PASSWORD="***"'),
    ('Cookie: "sid=%s"' % PLANTED, 'Cookie: "***"'),
    ('{"password": "a\\"%s"}' % PLANTED, '{"password": "***"}'),
    ('{"token": {"a": "%s"}}' % PLANTED, '{"token": ***}'),   # the object closes where its own bracket does (triage 238)
    ('token: ["%s", "x"]' % PLANTED, "token: ***"),
    ('Authorization: Digest username="jane", response="%s"' % PLANTED, "Authorization: ***"),
    ('Proxy-Authorization: Digest response="%s"' % PLANTED, "Proxy-Authorization: ***"),
    ("curl -H 'Authorization: Digest response=\"%s\"' -H 'Accept: text/html'" % PLANTED,
     "curl -H 'Authorization: ***' -H 'Accept: text/html'"),
    ('password: "%s' % PLANTED, 'password: "***'),
)
MIB = 1 << 20


def hostile_runs(size):
    """The runs a quadratic pattern chokes on, about `size` characters each (`MIB` is the full size: DEEP_QA_SLOW's absolute bound; the default run takes the ratio of two small sizes)."""
    return {
        "name characters, no stem": "a" * size,
        "dots and dashes": "a-" * (size // 2),
        "semicolons": ";" * size,
        "ampersands": "&" * size,
        "question marks": "?" * size,
        "scheme starts": "a://" * (size // 4),
        "repeated token=": "token=" * (size // 6),
        "repeated password:": "password:" * (size // 9),
        "base64-like blob": "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo+/" * (size // 38),
        "one long line": "word " * (size // 5),
        "many short lines": "x: y\n" * (size // 5),
    }


def small_hostile_runs(size):
    """The runs that need minutes of a quadratic pattern even at an eighth of `MIB` (their sizes are fractions of `size`)."""
    return {
        "scheme run": "a" * (size // 8) + "://",
        "stems back to back": "token" * (size // 32),
        "repeated quoted pairs": "token: '" * (size // 64),
        "repeated flags": "--user " * (size // 64),
        "short flag then spaces": "-b" + " " * (size // 8),
        "bearer then spaces": "Bearer" + " " * (size // 8),
        "unclosed quotes": 'password: "' + "x " * (size // 16),
        "attached quotes": "-b'" * (size // 32),
        "wrapped headers": "-H 'Cookie: " * (size // 64),
    }


HOSTILE_RUNS = hostile_runs(MIB)                              # about 1 MiB each: the runs a quadratic pattern chokes on
SMALL_HOSTILE_RUNS = small_hostile_runs(MIB)                  # a quadratic pattern needs minutes even at this size


WRAPPED_FORMS = (                                              # (input, expected after masking)
    ('curl -H "Authorization: Digest username=\\"x\\", response=\\"%s\\"" https://staging.example.test' % PLANTED,
     'curl -H "Authorization: ***" https://staging.example.test'),
    ('curl -H "Cookie: sid=\\"%s\\"; a=b" now' % PLANTED, 'curl -H "Cookie: ***" now'),
    ("curl -H 'Authorization: Digest username=\\'x\\', response=\\'%s\\'' https://staging.example.test" % PLANTED,
     "curl -H 'Authorization: ***' https://staging.example.test"),
    ("curl -H 'Cookie: sid=\\'%s\\'; a=b' now" % PLANTED, "curl -H 'Cookie: ***' now"),
)
HOSTILE_ALPHABET = ("#", "{", "}", "[", "]", "?", "&", ";", "=", ":", '"', "'", "\\", " ", "\t", "\n", "\r\n",
                    "Authorization", "Cookie", "-H", "--password", "token", "secret", "passw", "key", "auth",
                    "session", "x", "true", "null", "***", "Bearer", "Basic", "://", "@", "/", "-u", "-b", ",",
                    "a", "0")
FIXED_POINT_ITERATIONS = 40000


class FixedPoint(unittest.TestCase):                                                  # R73
    def test_the_known_counterexample_is_stable(self):
        for raw in ("?token=#}", "?token=#]", "&key=#}", "x?auth=#}"):
            once = mask_text(raw)
            self.assertEqual(mask_text(once), once, raw)
            self.assertNotIn("=#", once)

    def test_masking_is_a_fixed_point_over_the_hostile_alphabet(self):
        rng = random.Random(73)
        for _ in range(FIXED_POINT_ITERATIONS):
            raw = "".join(rng.choice(HOSTILE_ALPHABET) for _ in range(rng.randint(1, 12)))
            once = mask_text(raw)
            if mask_text(once) != once:
                self.fail("not a fixed point: %r -> %r -> %r" % (raw, once, mask_text(once)))

    def test_one_pass_settles_within_a_few_re_runs_so_the_fallback_is_never_needed(self):
        rng = random.Random(74)
        for _ in range(20000):
            raw = "".join(rng.choice(HOSTILE_ALPHABET) for _ in range(rng.randint(1, 12)))
            cur = raw
            for _ in range(4):
                nxt = findings_module._mask_once(cur)
                if nxt == cur:
                    break
                cur = nxt
            else:
                self.fail("no convergence in 4 passes: %r" % raw)

    def test_normalize_is_idempotent_on_findings_built_from_hostile_text(self):
        rng = random.Random(75)
        made = 0
        for _ in range(4000):
            raw = "".join(rng.choice(HOSTILE_ALPHABET) for _ in range(rng.randint(1, 12)))
            try:
                f = normalize({**BUG, "title": "t " + raw.replace("\n", " ").replace("\r", " "), "actual": raw,
                               "steps": [raw], "env": {"commit": raw}, "route": "/r " + raw.replace("\n", " ")})
            except FindingError:
                continue
            made += 1
            self.assertEqual(normalize(f), f, raw)
        self.assertGreater(made, 1000)

    def test_a_finding_with_the_counterexample_survives_validate(self):
        root = make_project(self, {})
        rid = new_run(root, "quick")
        add(root / ".deep-qa" / "runs" / rid, {**BUG, "actual": "GET /x?token=#}", "location": {
            "uri": "https://staging.example.test/x?token=#}"}})
        v = fp(root, "validate", "--run", rid)
        self.assertEqual((v.returncode, json.loads(v.stdout)), (0, {"findings": 1}))


class WrappedHeaders(unittest.TestCase):                                              # R73 A
    def test_escaped_quotes_inside_a_wrapped_header_are_masked(self):
        for raw, expected in WRAPPED_FORMS:
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), expected)
                self.assertEqual(mask_text(expected), expected)

    def test_wrapped_forms_in_every_free_text_field(self):
        for raw, _ in WRAPPED_FORMS:
            for build in (lambda v: {"title": v}, lambda v: {"actual": v}, lambda v: {"steps": [v]}):
                f = normalize({**BUG, **build(raw)})
                self.assertNotIn(PLANTED, json.dumps(f), raw)
                self.assertEqual(normalize(f), f)

    def test_text_after_the_wrapper_survives(self):
        self.assertEqual(mask_text("-H 'Cookie: a\\'b' -H 'Accept: x'"), "-H 'Cookie: ***' -H 'Accept: x'")


class QuotedValues(unittest.TestCase):                                               # R72
    def test_every_quoted_form_is_masked(self):
        for raw, expected in QUOTED_FORMS:
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), expected)
                self.assertNotIn(PLANTED, mask_text(raw))

    def test_quoted_forms_are_masked_in_every_free_text_field_and_are_a_fixed_point(self):
        for raw, _ in QUOTED_FORMS:
            once = mask_text(raw)
            self.assertEqual(mask_text(once), once, raw)
            for build in (lambda v: {"title": v}, lambda v: {"actual": v}, lambda v: {"steps": [v]},
                          lambda v: {"env": {"commit": v}}, lambda v: {"route": v}):
                f = normalize({**BUG, **build(raw)})
                self.assertNotIn(PLANTED, json.dumps(f), raw)
                self.assertEqual(normalize(f), f)

    def test_quoted_keeps_true_false_and_null(self):
        for raw in ('password: "true"', "token: 'null'", '"auth": "false"', "auth: FALSE"):
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), raw)

    def test_text_around_a_header_in_quotes_survives(self):
        self.assertEqual(mask_text("run curl -H 'Cookie: sid=%s' -H 'X-Trace: 7' now" % PLANTED),
                         "run curl -H 'Cookie: ***' -H 'X-Trace: 7' now")


class AuthorizationWithAnySeparator(unittest.TestCase):                              # ledger 237, R72
    FORMS = (
        ('Authorization=Digest username="jane", response="%s"' % PLANTED, "Authorization=***"),
        ('Authorization = Digest username="jane", response="%s"' % PLANTED, "Authorization = ***"),
        ('Authorization =Digest response="%s", nc=1' % PLANTED, "Authorization =***"),
        ("Proxy-Authorization=Negotiate %s extra" % PLANTED, "Proxy-Authorization=***"),
        ("authorization=Bearer %s more words" % PLANTED, "authorization=***"),
        ("curl -H 'Authorization=Digest response=\"%s\"' -H 'Accept: text/html'" % PLANTED,
         "curl -H 'Authorization=***' -H 'Accept: text/html'"),
        ("Authorization: Digest response=%s" % PLANTED, "Authorization: ***"),
    )

    def test_the_whole_value_is_masked_whatever_the_scheme_and_the_separator(self):
        for raw, expected in self.FORMS:
            with self.subTest(raw=raw):
                self.assertEqual(mask_text(raw), expected)
                self.assertNotIn(PLANTED, mask_text(raw))
                self.assertEqual(mask_text(mask_text(raw)), mask_text(raw))
                self.assertNotIn(PLANTED, json.dumps(normalize({**BUG, "actual": raw})))

    def test_other_names_with_an_equals_sign_still_mask_one_token(self):
        self.assertEqual(mask_text("API_KEY=%s --flag value" % PLANTED), "API_KEY=*** --flag value")
        self.assertEqual(mask_text("auth_mode=plain x"), "auth_mode=*** x")


class Linear(unittest.TestCase):                                                     # R72
    def test_every_masking_pattern_is_linear_on_hostile_runs_at_small_sizes(self):     # S5, the default run: the ratio of 16 KiB to 32 KiB (a pattern that needs a minute at 1 MiB takes 0.06 s and 0.25 s, over 2.6 x 0.06 s)
        assert_linear(self, lambda size: {**hostile_runs(size), **small_hostile_runs(size)}, mask_text, small=LINEAR_SMALL, bound=30.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_every_masking_pattern_is_linear_on_hostile_runs(self):                  # DEEP_QA_SLOW=1: 1 MiB
        started = time.process_time()                     # CPU time, so a busy machine cannot fail it
        slowest = ("", 0.0)
        for name, text in list(HOSTILE_RUNS.items()) + list(SMALL_HOSTILE_RUNS.items()):
            t0 = time.process_time()
            mask_text(text)
            took = time.process_time() - t0
            slowest = max(slowest, (name, took), key=lambda x: x[1])
        total = time.process_time() - started
        self.assertLess(total, 30.0, "slowest run: %s %.2fs" % slowest)

    def test_normalize_is_linear_on_a_hostile_route_and_title_at_small_sizes(self):  # S5, the default run: the ratio of 16 KiB to 32 KiB
        def run(text):
            try:
                normalize({**BUG, "route": text})
            except FindingError:
                pass
        assert_linear(self, lambda size: {"a": "a" * size, "a://": "a://" * (size // 4), "a then ://x": "a" * size + "://x"}, run, small=LINEAR_SMALL, bound=30.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_normalize_is_linear_on_a_hostile_route_and_title(self):                # DEEP_QA_SLOW=1: 1 MiB
        started = time.process_time()
        for text in ("a" * MIB, "a://" * (MIB // 4), "a" * MIB + "://x"):
            try:
                normalize({**BUG, "route": text})
            except FindingError:
                pass
        self.assertLess(time.process_time() - started, 30.0)

    def test_the_guard_patterns_mask_what_they_masked_before(self):
        corpus = ("1http://jane:%s@h.example.test/a" % PLANTED, "x://u@h", "see https://a:b@h.example.test now",
                  "?token?x=%s" % PLANTED, "?a=1?token=%s" % PLANTED, "x;token=%s&y=1" % PLANTED,
                  "https://h.example.test/p?x=1&api_key=%s#frag" % PLANTED, "a=b&session=%s" % PLANTED,
                  "a=token=%s" % PLANTED, "&auth=", "?;&=&?", "Bearer %s tail" % PLANTED, "Basic x,y")
        old_user = re.compile(r"([a-z][a-z0-9+.-]*://)[^/?#\s@]*@", re.IGNORECASE)
        old_query = re.compile(r"([?&;][^=&#\s]*%s[^=&#\s]*=)[^&#\s]*" % qa_guard._SENSITIVE, re.IGNORECASE)
        for raw in corpus:
            expected = old_query.sub(r"\1***", qa_guard._SCHEME_AUTH_RE.sub(r"\1\2***", old_user.sub(r"\1***@", raw)))
            with self.subTest(raw=raw):
                self.assertEqual(qa_guard.redact_text(raw), expected)


class Storage(unittest.TestCase):
    def test_add_deduplicates_by_fingerprint(self):
        run = _run_dir(self)
        first = add(run, BUG)
        self.assertTrue(first[1])
        second = add(run, {**BUG, "title": "Reworded"})
        self.assertFalse(second[1])
        self.assertEqual(second[0]["id"], first[0]["id"])
        self.assertEqual(second[0]["title"], BUG["title"])                       # the stored one is returned
        self.assertEqual(len((run / "findings.jsonl").read_text().splitlines()), 1)

    def test_add_writes_one_ledger_entry_per_new_finding(self):                    # R48
        run = _run_dir(self)
        f = add(run, BUG)[0]
        add(run, BUG)
        added = [e for e in ledger.read(run / "ledger.jsonl") if e["event"] == "finding.added"]
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]["surface"], added[0]["detail"]),
                         ("web", {"id": f["id"], "kind": "bug", "severity": "high"}))
        self.assertTrue(ledger.verify(run / "ledger.jsonl").ok)

    def test_lines_are_canonical_json(self):
        run = _run_dir(self)
        f = add(run, BUG)[0]
        line = (run / "findings.jsonl").read_text().rstrip("\n")
        self.assertEqual(line, json.dumps(f, sort_keys=True, separators=(",", ":")))

    def test_add_refuses_a_directory_outside_the_run_layout(self):                 # R48
        root = make_project(self, {})
        for rel in ("elsewhere", ".deep-qa/runs/not-a-run-id", ".deep-qa/cache/20260101-000000-abcd"):
            (root / rel).mkdir(parents=True)
            with self.subTest(rel=rel):
                with self.assertRaises(ValueError):
                    add(root / rel, BUG)
                self.assertFalse((root / rel / "findings.jsonl").exists())

    def test_a_guard_failure_raises_and_the_line_stays(self):                      # R48
        run = _run_dir(self)
        failed = subprocess.CompletedProcess([], 5, "", "cannot write the ledger")
        with mock.patch.object(subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "5"):
                add(run, BUG)
        self.assertEqual(len(load(run)), 1)

    def test_load_reads_back_and_names_the_bad_line(self):
        run = _run_dir(self)
        self.assertEqual(load(run), [])
        add(run, BUG)
        add(run, SEC)
        self.assertEqual([f["kind"] for f in load(run)], ["bug", "security"])
        with open(str(run / "findings.jsonl"), "a") as f:
            f.write("not json\n")
        with self.assertRaisesRegex(ValueError, "line 3"):
            load(run)

    def test_an_edited_stored_line_is_caught(self):
        run = _run_dir(self)
        f = add(run, BUG)[0]
        edited = dict(f, severity="low")                                            # fingerprint still matches; fine
        (run / "findings.jsonl").write_text(json.dumps(edited) + "\n")
        self.assertEqual(load(run)[0]["severity"], "low")
        (run / "findings.jsonl").write_text(json.dumps(dict(f, route="/cart")) + "\n")
        with self.assertRaisesRegex(ValueError, "line 1"):
            load(run)


class Cli(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.rid = new_run(self.root, "quick")
        self.run = self.root / ".deep-qa" / "runs" / self.rid

    def test_the_script_runs_as_a_process_with_its_streams_and_exit_codes(self):       # S5: the process boundary of `findings.py`, kept
        r = fp_process(self.root, "add", "--run", self.rid, "--json", json.dumps(BUG))
        self.assertEqual((r.returncode, json.loads(r.stdout)["created"]), (0, True), r.stderr)
        with open(str(self.run / "findings.jsonl"), "a") as f:
            f.write("{broken\n")
        v = fp_process(self.root, "validate", "--run", self.rid)
        self.assertEqual(v.returncode, 5)
        self.assertNotIn("Traceback", v.stderr)
        self.assertEqual(fp_process(self.root, "validate", "--run", "../x").returncode, 2)

    def test_cli_add_and_validate(self):
        r = fp(self.root, "add", "--run", self.rid, "--json", json.dumps(BUG))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((sorted(out), out["created"], out["id"]), (["created", "id"], True, normalize(BUG)["id"]))
        again = json.loads(fp(self.root, "add", "--run", self.rid, "--json", json.dumps(BUG)).stdout)
        self.assertFalse(again["created"])
        v = fp(self.root, "validate", "--run", self.rid)
        self.assertEqual((v.returncode, json.loads(v.stdout)), (0, {"findings": 1}))
        with open(str(self.run / "findings.jsonl"), "a") as f:
            f.write("{broken\n")
        v = fp(self.root, "validate", "--run", self.rid)
        self.assertEqual(v.returncode, 5)
        self.assertIn("line 2", v.stderr)

    def test_validate_without_a_file_is_zero_findings(self):
        v = fp(self.root, "validate", "--run", self.rid)
        self.assertEqual((v.returncode, json.loads(v.stdout)), (0, {"findings": 0}))

    def test_add_from_a_file(self):
        path = self.root / "f.json"
        path.write_text(json.dumps(SEC), encoding="utf-8")
        r = fp(self.root, "add", "--run", self.rid, "--file", str(path))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_bad_input_is_exit_2(self):                                              # R49
        big = self.root / "big.json"
        big.write_text(" " * (1024 * 1024 + 1) + "{}", encoding="utf-8")
        binary = self.root / "bin.json"
        binary.write_bytes(b"\xff\xfe{}")
        cases = (("--json", "not json"), ("--json", "[1]"), ("--json", '"x"'), ("--json", "null"),
                 ("--file", str(self.root / "missing.json")), ("--file", str(big)), ("--file", str(binary)),
                 ("--file", str(self.root)))
        for flag, value in cases:
            with self.subTest(flag=flag, value=value[-20:]):
                r = fp(self.root, "add", "--run", self.rid, flag, value)
                self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(fp(self.root, "add", "--run", self.rid).returncode, 2)
        self.assertFalse((self.run / "findings.jsonl").exists())

    def test_an_invalid_finding_is_exit_5_with_one_problem_per_line(self):          # R49
        r = fp(self.root, "add", "--run", self.rid, "--json", json.dumps({**BUG, "severity": "huge", "kind": "x"}))
        self.assertEqual(r.returncode, 5)
        self.assertGreaterEqual(len([ln for ln in r.stderr.splitlines() if ln.strip()]), 2)
        self.assertFalse((self.run / "findings.jsonl").exists())

    def test_list_filters_by_status(self):
        for raw in (BUG, {**SEC, "status": "known"}):
            self.assertEqual(fp(self.root, "add", "--run", self.rid, "--json", json.dumps(raw)).returncode, 0)
        everything = json.loads(fp(self.root, "list", "--run", self.rid).stdout)
        self.assertEqual(len(everything), 2)
        known = json.loads(fp(self.root, "list", "--run", self.rid, "--status", "known").stdout)
        self.assertEqual([f["kind"] for f in known], ["security"])
        self.assertEqual(fp(self.root, "list", "--run", self.rid, "--status", "open").returncode, 2)

    def test_hostile_identifiers_and_roots_are_refused_first(self):                 # R4/R33, Review Focus 5
        before = sorted(str(p) for p in self.root.rglob("*"))
        for value in ("../../x", "..", "", "20260101-000000-abcd", self.rid + "\n", self.rid[:-4] + "ABCD",
                      "/tmp/outside.txt", self.rid + "/../" + self.rid):
            for cmd in (("add", "--json", json.dumps(BUG)), ("validate",), ("list",)):
                with self.subTest(run=value, cmd=cmd[0]):
                    r = fp(self.root, cmd[0], "--run", value, *cmd[1:])
                    self.assertEqual(r.returncode, 2, r.stderr)
        r = run_py(FINDINGS_PY, "--root", str(self.root / "nowhere"), "validate", "--run", self.rid, cwd=self.root)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), before)


class PlanFiveRegistry(unittest.TestCase):                                        # plan 5 task 2: the ids, env keys and oracle names of MCP, CLI and Telegram

    def test_spec_revision_and_protocol_era_are_env_keys(self):                                 # PF-13
        ok = normalize({**BUG, "env": {"spec_revision": "2025-06-18", "protocol_era": "2025", "seed": 3}})
        self.assertEqual(ok["env"], {"spec_revision": "2025-06-18", "protocol_era": "2025", "seed": 3})
        self.assertEqual(findings_module.ENV_KEYS, ("commit", "browser", "device", "seed", "spec_revision", "protocol_era"))
        self.assertTrue(problems({**BUG, "env": {"spec_rev": "x"}}))
        self.assertTrue(problems({**BUG, "env": {"spec_revision": 2.5}}))

    def test_the_static_oracles_are_exactly_the_listed_names(self):                            # PF-14: rug-pull and excessive-permissions need no execution evidence
        self.assertEqual(STATIC_ORACLES, {"sast", "sca", "secrets", "iac", "description-lint", "flag-drift", "excessive-permissions", "rug-pull",
                                          "tg-rule-webhook-secret", "tg-rule-initdata", "tg-rule-auth-date", "tg-rule-parse-mode", "tg-rule-callback-owner",
                                          "tg-rule-callback-length", "tg-rule-token"})
        for oracle in ("rug-pull", "excessive-permissions", "tg-rule-token", "flag-drift"):
            found = normalize({**SEC, "oracle": oracle, "evidence": [], "reproductions": {"passed": 1, "attempts": 1}})
            self.assertTrue(is_confirmed(found), oracle)                                             # one reading is enough for a static oracle

    def test_the_dynamic_oracle_names_need_evidence_and_two_of_three(self):                    # PF-20
        for oracle in ("tg-seam-failure", "stars-refund", "stars-invoice-payload", "initdata-in-url", "miniapp-foreign-origin-links"):
            self.assertNotIn(oracle, STATIC_ORACLES)
            with self.assertRaisesRegex(FindingError, "no exploit, no report"):
                normalize({**SEC, "oracle": oracle, "evidence": []})
            found = normalize({**SEC, "oracle": oracle, "reproductions": {"passed": 1, "attempts": 3}})
            self.assertFalse(is_confirmed(found), oracle)
        self.assertEqual(findings_module.DYNAMIC_ORACLES, ("tg-seam-failure", "initdata-in-url", "miniapp-foreign-origin-links"))
        self.assertEqual(findings_module.DYNAMIC_ORACLE_PREFIXES, ("stars-",))


CANDIDATE = {"id": "API-1a2b3c4d", "title": "Order list answers 500", "surface": "api", "kind": "bug", "severity": "high",
             "oracle": "http-5xx", "route": "GET /orders", "signature": "not_a_server_error",
             "actual": "status 500, body said password: hunter2-example", "seed": 4, "role": "alice",
             "invocation": {"tool": "schemathesis", "service": "web", "port": 3000, "spec": "openapi.json"},
             "location": {"method": "GET", "uri": "http://shop.example.test/orders"}}
STATIC = {"id": "SEC-0123abcd", "title": "Shell call fed by user input", "surface": "security", "kind": "security",
          "severity": "high", "oracle": "sast", "route": "app/jobs.py", "signature": "py-shell:app/jobs.py:12",
          "rule_id": "py-shell", "cwe": "CWE-78", "location": {"file": "app/jobs.py", "line": 12}}


class FromCandidateAttempts(unittest.TestCase):
    def test_given_attempts_are_stored_exactly(self):
        cand = {**CANDIDATE, "reproductions": {"passed": 1, "attempts": 5}}
        raw = findings_module.from_candidate(cand, confidence="high", oracle_level=1, reproductions=2, attempts=3)
        self.assertEqual(raw["reproductions"], {"passed": 2, "attempts": 3})
        self.assertEqual(findings_module.from_candidate(cand, confidence="high", oracle_level=1,
                                                        reproductions=2)["reproductions"], {"passed": 2, "attempts": 5})

    def test_attempts_below_the_reproductions_or_below_one_are_refused(self):
        for reproductions, attempts in ((2, 1), (0, 0), (0, -1), (1, True), (1, "3"), (1, 1.5)):
            with self.subTest(reproductions=reproductions, attempts=attempts):
                with self.assertRaises(FindingError):
                    findings_module.from_candidate(CANDIDATE, confidence="high", oracle_level=1,
                                                   reproductions=reproductions, attempts=attempts)


class CandidateSource(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.rid = new_run(self.root, "quick")
        self.run = self.root / ".deep-qa" / "runs" / self.rid
        (self.run / "candidates").mkdir()

    def write(self, name, *candidates):
        (self.run / "candidates" / name).write_text(json.dumps({"candidates": list(candidates), "skipped": 0}),
                                                    encoding="utf-8")

    def add(self, cid, *extra):
        args = ("--reproductions", "2", "--attempts", "3", "--confidence", "high", "--oracle-level", "1")
        return fp(self.root, "add", "--run", self.rid, "--candidate", cid, *(extra or args))

    def stored(self):
        return json.loads(fp(self.root, "list", "--run", self.rid).stdout)

    def test_mcp_cli_and_telegram_candidates_are_stored_with_their_env(self):                  # plan 5 task 2
        samples = (("MCP-0a1b2c3d", "mcp", "description-lint", {"spec_revision": "2025-06-18", "protocol_era": "2025"}),
                   ("CLI-1b2c3d4e", "cli", "flag-drift", {"commit": "abc1234"}),
                   ("TG-2c3d4e5f", "telegram", "tg-seam-failure", {"seed": 5}))
        for cid, surface, oracle, env in samples:
            candidate = {"id": cid, "title": "t " + oracle, "surface": surface, "kind": "bug", "severity": "low", "oracle": oracle, "route": "r", "signature": "s " + oracle,
                         "oracle_level": 1, "reproductions": {"passed": 1, "attempts": 1}, "evidence": ["evidence/%s/0123456789abcdef.json" % surface], "env": env}
            self.write(surface + "-one.json", candidate)
            r = self.add(cid)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted((f["surface"], f["env"]) for f in self.stored()), sorted((s[1], s[3]) for s in samples))
        self.assertEqual(self.add("XYZ-0a1b2c3d").returncode, 2)

    def test_dast_candidate_ids_are_stored_by_find_candidate(self):
        dast = {"id": "DAST-0a1b2c3d", "title": "Content Security Policy (CSP) Header Not Set", "surface": "security",
                "kind": "security", "severity": "medium", "oracle": "zap-10038", "route": "GET /", "signature": "zap|10038|GET|/|-",
                "cwe": "CWE-693", "oracle_level": 1, "tool": "zap", "reproductions": {"passed": 1, "attempts": 1},
                "evidence": ["evidence/dast/zap/0123456789abcdef.json"], "location": {"method": "GET", "uri": "http://shop.example.test/"}}
        self.write("dast-zap.json", dast)
        self.assertEqual(findings_module.find_candidate(self.run, "DAST-0a1b2c3d")["oracle"], "zap-10038")
        for bad in ("DAST-0A1B2C3D", "DAST-0a1b2c3", "DAST-0a1b2c3d4", "DAS-0a1b2c3d", "dast-0a1b2c3d", "DAST_0a1b2c3d"):
            with self.assertRaises(ValueError, msg=bad):
                findings_module.find_candidate(self.run, bad)
        r = self.add("DAST-0a1b2c3d")                                   # two reproductions, as a dynamic oracle needs
        self.assertEqual(r.returncode, 0, r.stderr)
        stored = self.stored()
        self.assertEqual(len(stored), 1)
        self.assertEqual((stored[0]["oracle"], stored[0]["evidence"]), ("zap-10038", ["evidence/dast/zap/0123456789abcdef.json"]))
        self.assertEqual(stored[0]["reproductions"], {"passed": 2, "attempts": 3})
        self.assertTrue(findings_module.is_confirmed(stored[0]))
        # one reproduction is a candidate that was seen once: a dynamic finding is not confirmed by it
        self.assertFalse(findings_module.is_confirmed({**stored[0], "reproductions": {"passed": 1, "attempts": 1}}))
        # a dynamic security candidate without evidence is not stored: no exploit, no report
        self.write("dast-zap.json", {k: v for k, v in dast.items() if k != "evidence"})
        self.assertNotEqual(self.add("DAST-0a1b2c3d").returncode, 0)

    def test_mob_candidate_ids_are_stored_by_find_candidate(self):
        mob = {"id": "MOB-0a1b2c3d", "title": "maestro-assertion: Assertion is false", "surface": "android", "kind": "bug", "severity": "high",
               "oracle": "maestro-assertion", "route": "checkout", "signature": "assertConditionCommand: Assertion is false", "oracle_level": 2,
               "flow": "checkout", "reproductions": {"passed": 1, "attempts": 1}, "evidence": ["evidence/android/0123456789abcdef.json"],
               "steps": ["run flow checkout"], "env": {"device": "emulator-5554 api 35"}}
        self.write("mobile-1.json", mob)
        self.assertEqual(findings_module.find_candidate(self.run, "MOB-0a1b2c3d")["oracle"], "maestro-assertion")
        for bad in ("MOB-0A1B2C3D", "MOB-0a1b2c3", "MOB-0a1b2c3d4", "MO-0a1b2c3d", "mob-0a1b2c3d", "MOB_0a1b2c3d"):
            with self.assertRaises(ValueError, msg=bad):
                findings_module.find_candidate(self.run, bad)
        with self.assertRaises(ValueError) as raised:
            findings_module.find_candidate(self.run, "XYZ-0a1b2c3d")
        self.assertIn("MOB-", str(raised.exception))                                       # the error names the prefix
        r = self.add("MOB-0a1b2c3d", "--reproductions", "2", "--attempts", "3", "--confidence", "medium", "--oracle-level", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        (stored,) = self.stored()
        self.assertEqual((stored["surface"], stored["oracle"], stored["oracle_level"], stored["evidence"]),
                         ("android", "maestro-assertion", 2, ["evidence/android/0123456789abcdef.json"]))
        self.assertEqual(stored["reproductions"], {"passed": 2, "attempts": 3})
        self.assertTrue(findings_module.is_confirmed(stored))
        self.write("mobile-2.json", mob)
        with self.assertRaises(ValueError) as raised:
            findings_module.find_candidate(self.run, "MOB-0a1b2c3d")                # an id that two files carry is refused
        self.assertIn("2 candidates", str(raised.exception))

    def test_the_oracle_that_reproduced_a_candidate_is_recorded_as_a_step(self):
        dast = {"id": "DAST-0a1b2c3d", "title": "XSS", "surface": "security", "kind": "security", "severity": "high",
                "oracle": "zap-40012", "route": "GET /search", "signature": "zap|40012|GET|/search|q", "cwe": "CWE-79",
                "oracle_level": 1, "tool": "zap", "reproductions": {"passed": 1, "attempts": 1}, "steps": ["Open the search page."],
                "evidence": ["evidence/dast/zap/0123456789abcdef.json"],
                "location": {"method": "GET", "uri": "http://shop.example.test/search?q=1", "parameter": "q"}}
        self.write("dast-zap.json", dast)
        full = ("--reproductions", "2", "--attempts", "2", "--confidence", "high", "--oracle-level", "1")
        for bad in ("Dalfox-XSS", "dalfox xss", "../x", "-x", "x" * 64, ""):
            self.assertEqual(self.add("DAST-0a1b2c3d", *full, "--reproduced-by", bad).returncode, 2, bad)
        self.assertFalse((self.run / "findings.jsonl").exists())
        r = self.add("DAST-0a1b2c3d", *full, "--reproduced-by", "dalfox-xss")
        self.assertEqual(r.returncode, 0, r.stderr)
        stored = self.stored()[0]
        self.assertEqual(stored["oracle"], "zap-40012")                                      # the finding is still the candidate's
        self.assertEqual(stored["steps"], ["Open the search page.", "Reproduced by the oracle dalfox-xss."])
        self.assertTrue(findings_module.is_confirmed(stored))
        stray = fp(self.root, "add", "--run", self.rid, "--json", json.dumps(BUG), "--reproduced-by", "dalfox-xss")
        self.assertEqual(stray.returncode, 2, stray.stderr)                                   # it goes with --candidate only

    FULL = ("--reproductions", "2", "--attempts", "3", "--confidence", "high", "--oracle-level", "1")

    def test_add_candidate_takes_severity_and_kind_and_records_who_rated(self):
        self.write("api-schemathesis.json", dict(STATIC, id="SEC-0123abcd"))
        r = self.add("SEC-0123abcd", *self.FULL, "--severity", "low", "--kind", "observation")
        self.assertEqual(r.returncode, 0, r.stderr)
        (found,) = self.stored()
        self.assertEqual((found["severity"], found["kind"]), ("low", "observation"))
        self.assertEqual(found["steps"], ["Rated by the verifier: severity low, was high; kind observation, was security."])
        self.assertNotIn("rated", json.dumps({k: v for k, v in found.items() if k != "steps"}))

    def test_a_value_equal_to_the_candidates_own_adds_no_step_and_no_option_changes_nothing(self):
        self.write("api-schemathesis.json", dict(STATIC, id="SEC-0123abcd"))
        r = self.add("SEC-0123abcd", *self.FULL, "--severity", "high")
        self.assertEqual(r.returncode, 0, r.stderr)
        (found,) = self.stored()
        self.assertEqual(found["severity"], "high")
        self.assertNotIn("steps", found)

    def test_an_unknown_severity_or_kind_is_refused_and_nothing_is_stored(self):
        self.write("api-schemathesis.json", dict(STATIC, id="SEC-0123abcd"))
        allowed = {"--severity": ", ".join(findings_module.SEVERITIES), "--kind": ", ".join(findings_module.KINDS)}
        for flag, bad in (("--severity", "urgent"), ("--severity", "High"), ("--kind", "vulnerability"), ("--kind", ""), ("--kind", "nope")):
            r = self.add("SEC-0123abcd", *self.FULL, flag, bad)
            self.assertEqual(r.returncode, 2, (flag, bad, r.stderr))
            self.assertIn("%s must be one of %s" % (flag[2:], allowed[flag]), r.stderr)              # L777: `rate` is the one check, and its message lists the allowed values
        r = self.add("SEC-0123abcd", *self.FULL, "--severity", "urgent", "--kind", "nope")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("severity must be one of", r.stderr)                                           # both wrong: both said
        self.assertIn("kind must be one of", r.stderr)
        self.assertFalse((self.run / "findings.jsonl").exists())
        stray = fp(self.root, "add", "--run", self.rid, "--json", json.dumps(BUG), "--severity", "low")
        self.assertEqual(stray.returncode, 2, stray.stderr)                                   # it goes with --candidate only

    def test_an_api_candidate_is_stored_without_its_bookkeeping_and_with_the_real_numbers(self):
        self.write("api-schemathesis.json", CANDIDATE)
        r = self.add("API-1a2b3c4d")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)["created"])
        (found,) = self.stored()
        for dropped in ("invocation", "seed", "role"):
            self.assertNotIn(dropped, found)
        self.assertNotIn("hunter2-example", json.dumps(found))
        self.assertIn("***", found["actual"])
        self.assertEqual(found["reproductions"], {"passed": 2, "attempts": 3})
        self.assertEqual((found["confidence"], found["oracle_level"], found["surface"]), ("high", 1, "api"))
        self.assertNotIn("hunter2-example", (self.run / "findings.jsonl").read_text(encoding="utf-8"))
        self.assertFalse(json.loads(self.add("API-1a2b3c4d").stdout)["created"])

    def test_a_static_candidate_is_found_by_its_id_too(self):
        self.write("security-static.json", STATIC)
        r = self.add("SEC-0123abcd", "--reproductions", "1", "--attempts", "1", "--confidence", "medium",
                     "--oracle-level", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.stored()[0]["cwe"], "CWE-78")

    def test_an_unknown_and_a_duplicated_id_exit_2_and_store_nothing(self):
        self.write("api-schemathesis.json", CANDIDATE)
        self.assertEqual(self.add("API-ffffffff").returncode, 2)
        self.write("api-cats.json", CANDIDATE)
        r = self.add("API-1a2b3c4d")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((self.run / "findings.jsonl").exists())

    def test_an_id_that_is_not_a_candidate_id_exits_2(self):
        self.write("api-schemathesis.json", CANDIDATE)
        for cid in ("DQ-1a2b3c4d", "API-1A2B3C4D", "API-1a2b3c4", "../x", ""):
            with self.subTest(cid=cid):
                self.assertEqual(self.add(cid).returncode, 2)

    def test_the_four_options_go_with_the_candidate_and_only_with_it(self):
        self.write("api-schemathesis.json", CANDIDATE)
        full = ["--reproductions", "2", "--attempts", "3", "--confidence", "high", "--oracle-level", "1"]
        for index in range(0, len(full), 2):                       # each one missing in turn
            with self.subTest(missing=full[index]):
                partial = full[:index] + full[index + 2:]
                self.assertEqual(self.add("API-1a2b3c4d", *partial).returncode, 2)
        for flag, value in (("--reproductions", "2"), ("--attempts", "3"), ("--confidence", "high"),
                            ("--oracle-level", "1")):
            for source in (("--json", json.dumps(BUG)), ("--file", str(self.root / "f.json"))):
                with self.subTest(flag=flag, source=source[0]):
                    r = fp(self.root, "add", "--run", self.rid, *source, flag, value)
                    self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse((self.run / "findings.jsonl").exists())

    def test_attempts_below_the_reproductions_are_refused(self):
        self.write("api-schemathesis.json", CANDIDATE)
        r = self.add("API-1a2b3c4d", "--reproductions", "3", "--attempts", "2", "--confidence", "high",
                     "--oracle-level", "1")
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertFalse((self.run / "findings.jsonl").exists())

    def test_a_linked_or_oversized_candidates_file_is_not_read(self):
        outside = self.root / "outside.json"
        outside.write_text(json.dumps({"candidates": [CANDIDATE]}), encoding="utf-8")
        (self.run / "candidates" / "api-schemathesis.json").symlink_to(outside)
        self.assertEqual(self.add("API-1a2b3c4d").returncode, 2)
        (self.run / "candidates" / "api-schemathesis.json").unlink()
        (self.run / "candidates" / "api-cats.json").write_text('{"candidates": ' + "[" * 70 + "]" * 70 + "}",
                                                               encoding="utf-8")
        self.assertEqual(self.add("API-1a2b3c4d").returncode, 2)

    def test_a_web_candidate_is_found_by_its_id_and_stored_with_the_callers_numbers(self):   # security review M6
        web = {**BUG, "id": "WEB-0a1b2c3d", "reproductions": {"passed": 1, "attempts": 1}}
        self.write("web-checkout.json", web)
        r = self.add("WEB-0a1b2c3d")
        self.assertEqual(r.returncode, 0, r.stderr)
        (found,) = self.stored()
        self.assertEqual((found["surface"], found["oracle"], found["route"], found["flow"]),
                         ("web", "pageerror", "/checkout", "checkout"))
        self.assertEqual(found["reproductions"], {"passed": 2, "attempts": 3})
        for cid in ("WEB-0A1B2C3D", "WEB-0a1b2c3", "WEB-ffffffff", "WEB-0a1b2c3d0"):
            self.assertEqual(self.add(cid).returncode, 2, cid)

    def test_hostile_candidate_text_stays_data(self):                              # security review M6
        evil = "TypeError: x'; echo injected; echo '\"$(id)`id`"
        web = {**BUG, "id": "WEB-0a1b2c3d", "signature": "sig", "actual": evil}
        self.write("web-checkout.json", web)
        self.assertEqual(self.add("WEB-0a1b2c3d").returncode, 0)
        self.assertIn("echo injected; echo", self.stored()[0]["actual"])

    def test_a_web_candidate_is_stored_with_json_and_its_own_reproductions(self):
        web = {**BUG, "reproductions": {"passed": 3, "attempts": 3}}
        r = fp(self.root, "add", "--run", self.rid, "--json", json.dumps(web))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.stored()[0]["reproductions"], {"passed": 3, "attempts": 3})


if __name__ == "__main__":
    unittest.main()
