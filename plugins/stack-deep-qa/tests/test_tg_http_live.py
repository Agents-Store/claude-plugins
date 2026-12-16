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

    def replay(self, doc, change=None):
        """The recorded answers in the order the case sends its requests: the control, the request with no initData, then each variant."""
        rows = [doc["control"], doc["baseline"]] + list(doc["variants"])
        if change:
            rows = [change(dict(row)) for row in rows]
        sent = []

        def fake(method, url, headers, body, **kw):
            row = rows[len(sent)]
            sent.append(row["label"])
            return tg_http.Response(row["status"], {}, row["body"].encode("utf-8"), False)
        mock.patch.object(tg_http, "HTTP", fake).start()
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        self.assertEqual(sent, [row["label"] for row in rows])
        return self.result()

    def test_an_accepted_repeated_field_that_served_the_strings_own_user_is_a_note_not_a_finding(self):
        live = recorded("http-clean-initdata-forgery.json")
        self.assertEqual({v["label"]: v["verdict"] for v in live["variants"]}["duplicate-keys-first"], "accepted")      # what the real server did
        doc = self.replay(live)
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("clean", True, []))
        self.assertEqual({v["label"]: v["verdict"] for v in doc["variants"]}["duplicate-keys-first"], "accepted")
        self.assertEqual([n.split(" ")[0] for n in doc["notes"]], ["duplicate-keys-first"])
        self.assertIn("served the string's own user", doc["notes"][0])

    def test_the_same_acceptance_with_an_answer_that_names_the_edited_user_is_a_finding_with_its_control(self):
        live = recorded("http-clean-initdata-forgery.json")

        def names_the_edited_user(row):
            if row["label"] == "duplicate-keys-last":
                row.update(status=200, verdict="accepted", body='{"ok": true, "user_id": 1002}')
            return row
        doc = self.replay(live, names_the_edited_user)
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        self.assertEqual([f["variants"] for f in doc["findings"]], [["duplicate-keys-last"]])
        finding = doc["findings"][0]
        self.assertEqual((finding["oracle"], finding["confidence"], finding["control"]), ("initdata-forgery-accepted", "high", "control"))
        self.assertIn("names the edited user", finding["title"])
        self.assertEqual([v for v in doc["variants"] if v["label"] == "duplicate-keys-last"][0]["names"], ["1002"])

    def test_the_other_forged_variants_stay_findings_when_accepted(self):
        live = recorded("http-clean-initdata-forgery.json")

        def accepts_a_dropped_hash(row):
            if row["label"] == "hash-dropped":
                row.update(status=200, verdict="accepted", body='{"ok": true, "user_id": 1001}')
            return row
        doc = self.replay(live, accepts_a_dropped_hash)
        self.assertEqual([f["variants"] for f in doc["findings"]], [["hash-dropped"]])
