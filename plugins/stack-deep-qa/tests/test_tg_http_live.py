"""Plan 5, task 20: the forgery case of `tg_http.py` against what a correct last-wins parser answered in the live run (`fixtures/telegram/live/http-clean-initdata-forgery.json`).

The live bot reads the LAST of two repeated `user` fields, as most parsers do. The recorded answers are replayed through the case, so the test fails on the code that reported a correct bot as forged.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import tg_http
from test_tg_http import Base

LIVE = FIXTURES / "telegram" / "live"


def recorded(name):
    return json.loads((LIVE / name).read_text(encoding="utf-8"))


class ForgeryAgainstALastWinsParser(Base):
    """The clean bot reads the LAST of two repeated `user` fields (`dict(parse_qsl(...))`), as most Python and many JavaScript parsers do. It therefore accepts `duplicate-keys-first` (the signed field comes last),
    answers with the string's own user, and rejects `duplicate-keys-last` (the edited field comes last: the hash no longer matches). That is correct behaviour, and the case must not call it a forgery."""

    def replay(self, doc, change=None, spec=None):
        """The recorded answers in the order the case sends its requests: the control, the request with no initData, then each variant."""
        rows = [doc["control"], doc["baseline"]] + list(doc["variants"])
        if change:
            rows = [change(dict(row)) for row in rows]
        if spec:
            self.write_spec(spec)
        sent = []

        def fake(method, url, headers, body, **kw):
            row = rows[len(sent)]
            sent.append(row["label"])
            return tg_http.Response(row["status"], {}, row["body"].encode("utf-8"), False)
        mock.patch.object(tg_http, "HTTP", fake).start()
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        self.assertEqual(sent, [row["label"] for row in rows])
        return self.result()

    @staticmethod
    def answer(label, status, body):
        def change(row):
            if row["label"] == label:
                row.update(status=status, verdict="accepted" if status == 200 else "rejected", body=body)
            return row
        return change

    def chain(self, *changes):
        def change(row):
            for one in changes:
                row = one(row)
            return row
        return change

    def candidates(self):
        import secrets_scrub
        import tg_results
        with secrets_scrub.active(self.root):
            return tg_results.candidates(self.run_dir / "telegram", run_dir=self.run_dir)

    def test_an_accepted_repeated_field_that_served_the_strings_own_user_is_a_note_not_a_finding(self):
        live = recorded("http-clean-initdata-forgery.json")
        self.assertEqual({v["label"]: v["verdict"] for v in live["variants"]}["duplicate-keys-first"], "accepted")      # what the real server did
        doc = self.replay(live)
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("clean", True, []))
        self.assertEqual({v["label"]: v["verdict"] for v in doc["variants"]}["duplicate-keys-first"], "accepted")
        self.assertEqual([n.split(" ")[0] for n in doc["notes"]], ["duplicate-keys-first"])
        self.assertIn("names the string's own user", doc["notes"][0])
        self.assertEqual(self.candidates()["candidates"], [])

    def test_the_answer_that_names_the_edited_user_is_a_finding_with_its_control(self):
        live = recorded("http-clean-initdata-forgery.json")
        doc = self.replay(live, self.chain(self.answer("duplicate-keys-first", 401, '{"ok": false}'), self.answer("duplicate-keys-last", 200, '{"ok": true, "user_id": 1002}')))
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        self.assertEqual([f["variants"] for f in doc["findings"]], [["duplicate-keys-last"]])
        finding = doc["findings"][0]
        self.assertEqual((finding["oracle"], finding["confidence"], finding["control"]), ("initdata-forgery-accepted", "high", "control"))
        self.assertIn("names the edited user", finding["title"])
        self.assertEqual([v for v in doc["variants"] if v["label"] == "duplicate-keys-last"][0]["names"], ["1002"])

    def test_a_success_rule_that_pins_the_user_id_does_not_hide_an_answer_for_the_edited_user(self):             # (a)
        spec = {"schema": tg_http.SPEC_SCHEMA, "request": {"method": "POST", "path": "/api/me", "init_data": {"in": "header", "name": "Authorization", "prefix": "tma "},
                                                           "success": {"status": [200], "contains": "\"user_id\": {user_id}"}},
                "webhook": {"path": "/hook", "secret_env": "TG_TEST_HOOK_PHRASE", "settle_seconds": 0, "effect_methods": ["sendMessage"]}}
        live = recorded("http-clean-initdata-forgery.json")
        doc = self.replay(live, self.chain(self.answer("duplicate-keys-first", 401, '{"ok": false}'), self.answer("duplicate-keys-last", 200, '{"ok": true, "user_id": 1002}')), spec)
        last = [v for v in doc["variants"] if v["label"] == "duplicate-keys-last"][0]
        self.assertEqual(last["verdict"], "rejected")                                                             # the pinned rule says no ...
        self.assertEqual([f["variants"] for f in doc["findings"]], [["duplicate-keys-last"]])                      # ... and the finding is there all the same
        self.assertEqual(doc["status"], "findings")

    def test_an_accepted_repeated_field_with_no_user_in_the_answer_is_a_low_finding_never_clean(self):          # (b)
        live = recorded("http-clean-initdata-forgery.json")
        doc = self.replay(live, self.answer("duplicate-keys-first", 200, '{"ok": true}'))
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        finding = doc["findings"][0]
        self.assertEqual((finding["variants"], finding["confidence"]), (["duplicate-keys-first"], "low"))
        self.assertTrue(finding["title"].startswith("verify:"))
        self.assertIn("does not echo the user", finding["title"])
        self.assertIn("A correct parser that reads one of the two fields and does not echo the user produces this too", finding["actual"])      # the finding says it can be a false alarm
        found = self.candidates()["candidates"]
        self.assertEqual([(c["oracle"], c["confidence"]) for c in found], [("initdata-forgery-accepted", "low")])   # the importer carries it: the run does not read clean
        self.assertTrue(found[0]["title"].startswith("verify:"))

    def test_both_repeated_strings_accepted_is_a_finding_about_the_hash(self):                                    # (c)
        live = recorded("http-clean-initdata-forgery.json")
        doc = self.replay(live, self.answer("duplicate-keys-last", 200, '{"ok": true, "user_id": 1001}'))
        self.assertEqual([f["variants"] for f in doc["findings"]], [["duplicate-keys-first", "duplicate-keys-last"]])
        self.assertEqual(doc["findings"][0]["confidence"], "high")
        self.assertIn("does not cover the user field", doc["findings"][0]["title"])
        self.assertEqual(doc["notes"], [])

    def test_the_other_forged_variants_stay_findings_when_accepted(self):
        live = recorded("http-clean-initdata-forgery.json")
        doc = self.replay(live, self.answer("hash-dropped", 200, '{"ok": true, "user_id": 1001}'))
        self.assertEqual([f["variants"] for f in doc["findings"]], [["hash-dropped"]])
