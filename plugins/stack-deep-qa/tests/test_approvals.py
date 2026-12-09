from __future__ import annotations

import json
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import approvals
from approvals import Approval, find_valid, grant, list_all


class Approvals(unittest.TestCase):
    KW = dict(run_id="20261203-120000-abcd", target_id="prod", action_class="mutate", flow="checkout",
              scope_sha256="a" * 64)

    def d(self) -> Path:
        return make_project(self, {}) / "approvals"

    def test_grant_writes_a_file_and_find_valid_returns_it(self):
        d = self.d()
        a = grant(d, answer="yes, go ahead", **self.KW)
        self.assertRegex(a.id, r"^apr-[0-9a-f]{8}$")
        self.assertTrue((d / f"{a.id}.json").is_file())
        self.assertEqual(find_valid(d, **self.KW), a)
        self.assertEqual(json.loads((d / f"{a.id}.json").read_text(encoding="utf-8")), a.to_json())
        self.assertEqual([p.name for p in d.iterdir()], [f"{a.id}.json"])

    def test_approval_is_bound_to_run_target_class_flow_and_scope(self):
        d = self.d()
        grant(d, answer="yes", **self.KW)
        for key, other in [("run_id", "20261203-120001-abcd"), ("target_id", "staging"),
                           ("action_class", "active-scan"), ("flow", "refund"), ("scope_sha256", "b" * 64)]:
            self.assertIsNone(find_valid(d, **{**self.KW, key: other}), key)

    def test_expired_approval_is_ignored(self):
        d = self.d()
        grant(d, answer="yes", ttl_minutes=1, clock=lambda: 1000, **self.KW)
        self.assertIsNotNone(find_valid(d, clock=lambda: 1059, **self.KW))
        self.assertIsNone(find_valid(d, clock=lambda: 1060, **self.KW))
        self.assertIsNone(find_valid(d, clock=lambda: 1061, **self.KW))

    def test_answer_must_hold_the_humans_words(self):
        d = self.d()
        for answer in ["", "   ", "\n\t"]:
            with self.assertRaises(ValueError):
                grant(d, answer=answer, **self.KW)
        self.assertFalse(d.exists() and list(d.iterdir()))

    def test_ttl_is_capped_at_24_hours(self):
        a = grant(self.d(), answer="yes", ttl_minutes=10_000, clock=lambda: 0, **self.KW)
        self.assertEqual(a.expires_at, "1970-01-02T00:00:00Z")
        self.assertEqual(a.granted_at, "1970-01-01T00:00:00Z")

    def test_default_ttl_is_two_hours(self):
        a = grant(self.d(), answer="yes", clock=lambda: 0, **self.KW)
        self.assertEqual(a.expires_at, "1970-01-01T02:00:00Z")

    def test_bad_ttl_is_refused(self):
        for ttl in (0, -5, True, 1.5, "60"):
            with self.assertRaises(ValueError):
                grant(self.d(), answer="yes", ttl_minutes=ttl, **self.KW)

    def test_hostile_files_in_the_directory_are_skipped(self):
        d = self.d()
        d.mkdir(parents=True)
        (d / "evil.json").write_text("{not json")
        (d / "apr-0000000x.json").write_text("[]")
        self.assertEqual(list_all(d), [])

    def test_only_complete_files_named_after_their_id_count(self):
        d = self.d()
        a = grant(d, answer="yes", **self.KW)
        good = a.to_json()
        (d / "apr-11111111.json").write_text(json.dumps(good))                      # id differs from the name
        (d / "apr-22222222.json").write_text(json.dumps({**good, "id": "apr-22222222", "flow": 5}))
        (d / "apr-33333333.json").write_text(json.dumps({**good, "id": "apr-33333333", "action_class": "nope"}))
        incomplete = {k: v for k, v in good.items() if k != "answer"}
        (d / "apr-44444444.json").write_text(json.dumps({**incomplete, "id": "apr-44444444"}))
        (d / "apr-55555555.json").write_bytes(b"\xff\xfe")
        (d / "apr-66666666.json").mkdir()
        (d / "apr-77777777.json.bak").write_text(json.dumps({**good, "id": "apr-77777777"}))
        (d / "apr-88888888.json").write_text(json.dumps({**good, "id": "apr-88888888", "run_id": "../../x"}))
        self.assertEqual(list_all(d), [a])

    def test_deeply_nested_file_is_skipped(self):
        d = self.d()
        a = grant(d, answer="yes", **self.KW)
        (d / "apr-99999999.json").write_text("[" * 30000)
        self.assertEqual(list_all(d), [a])
        self.assertEqual(find_valid(d, **self.KW), a)

    def test_grant_refuses_an_answer_find_valid_could_not_read_back(self):
        d = self.d()
        with self.assertRaises(ValueError):
            grant(d, answer="\u0434" * 12000, **self.KW)
        self.assertFalse(d.exists() and list(d.iterdir()))
        # a long but fitting answer in the same script still round-trips
        a = grant(d, answer="\u0434" * 2000, **self.KW)
        self.assertEqual(find_valid(d, **self.KW), a)

    def test_list_all_is_ordered_by_grant_time_then_id(self):
        d = self.d()
        late = grant(d, answer="b", clock=lambda: 2000, **self.KW)
        early = grant(d, answer="a", clock=lambda: 1000, **self.KW)
        self.assertEqual(list_all(d), [early, late])

    def test_missing_directory_means_no_approvals(self):
        d = self.d()
        self.assertEqual(list_all(d), [])
        self.assertIsNone(find_valid(d, **self.KW))

    def test_grant_never_overwrites_an_existing_approval(self):
        d = self.d()
        ids = [b"\x00" * 4, b"\x00" * 4, b"\x01" * 4]
        with mock.patch("approvals.os.urandom", side_effect=ids):
            first = grant(d, answer="one", **self.KW)
            second = grant(d, answer="two", **self.KW)
        self.assertEqual((first.id, second.id), ("apr-00000000", "apr-01010101"))
        self.assertEqual(first.answer, "one")
        self.assertEqual((d / "apr-00000000.json").read_text(encoding="utf-8"),
                         json.dumps(first.to_json(), sort_keys=True))

    def test_approval_id_selects_one_approval(self):
        d = self.d()
        a = grant(d, answer="a", **self.KW)
        b = grant(d, answer="b", **self.KW)
        self.assertEqual(find_valid(d, approval_id=b.id, **self.KW), b)
        self.assertEqual(find_valid(d, approval_id=a.id, **self.KW), a)
        self.assertIsNone(find_valid(d, approval_id="apr-00000000", **self.KW))
        self.assertIsNone(find_valid(d, approval_id="../x", **self.KW))
        self.assertIsNone(find_valid(d, approval_id=a.id, **{**self.KW, "flow": "refund"}))

    def test_hostile_fields_are_refused_by_grant(self):
        d = self.d()
        for key, bad in [("run_id", "../../x"), ("run_id", "20261203-120000-abcd\n"), ("target_id", "a/b"),
                         ("target_id", "prod\n"), ("target_id", "PROD"), ("action_class", "root"),
                         ("flow", "a/b"), ("flow", "checkout\n"), ("scope_sha256", "A" * 64),
                         ("scope_sha256", "a" * 63), ("scope_sha256", "a" * 64 + "\n"), ("scope_sha256", 5)]:
            with self.assertRaises(ValueError, msg=(key, bad)):
                grant(d, answer="yes", **{**self.KW, key: bad})
        self.assertFalse(d.exists() and list(d.iterdir()))

    def test_approval_is_frozen(self):
        a = grant(self.d(), answer="yes", **self.KW)
        with self.assertRaises(Exception):
            a.flow = "other"  # type: ignore[misc]
        self.assertIsInstance(a, Approval)


T0 = 1_796_000_000.0
BOUND = dict(run_id="20261204-101500-abcd", target_id="prod", action_class="mutate", flow="checkout",
             scope_sha256="a" * 64)


class TtlAtUse(unittest.TestCase):                                              # security review: TTL cap at use
    def setUp(self):
        self.d = make_project(self, {}) / "approvals"
        self.d.mkdir()

    def _rewrite(self, a, **fields):
        path = self.d / (a.id + ".json")
        path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))

    def test_approval_with_a_span_over_the_cap_is_ignored(self):
        a = grant(self.d, answer="yes, change prices", clock=lambda: T0, **BOUND)
        self._rewrite(a, expires_at=approvals._fmt(int(T0) + approvals.MAX_TTL_MINUTES * 60 + 60))
        self.assertIsNone(find_valid(self.d, clock=lambda: T0 + 60, **BOUND))

    def test_approval_with_expiry_before_grant_is_refused(self):                    # LEDGER:67
        a = grant(self.d, answer="yes, change prices", clock=lambda: T0 + 250, **BOUND)    # granted a little ahead: inside the skew
        for expires in (T0 + 100, T0 + 250, T0 + 249):                                     # before the grant, at it, a second before
            self._rewrite(a, expires_at=approvals._fmt(int(expires)))
            self.assertIsNone(find_valid(self.d, clock=lambda: T0, **BOUND), expires)
            self.assertIsNone(find_valid(self.d, clock=lambda: T0 + 250, **BOUND), expires)
            self.assertEqual(list_all(self.d), [], expires)                                # not a well-formed approval at all
        self._rewrite(a, expires_at=approvals._fmt(int(T0) + 250 + 60))                    # one minute after the grant is the least a grant writes
        self.assertEqual(find_valid(self.d, clock=lambda: T0, **BOUND).id, a.id)
        self.assertEqual([x.id for x in list_all(self.d)], [a.id])

    def test_approval_granted_in_the_future_is_ignored(self):
        grant(self.d, answer="yes, change prices", clock=lambda: T0 + 3600, **BOUND)
        self.assertIsNone(find_valid(self.d, clock=lambda: T0, **BOUND))
        self.assertIsNotNone(find_valid(self.d, clock=lambda: T0 + 3600 - 299, **BOUND))


if __name__ == "__main__":
    unittest.main()
