"""Plan 5, task 20: what the plugin does with the real outputs of the live Telegram run, read from `fixtures/telegram/live/` (recorded by `tests/live/test_live_telegram.py`).

Each class below is the unit test of one thing the live run proved wrong or settled, so it fails without the fix and needs no Docker:

- the relay's fake `getMe` and the generated aiogram test's `BOT_INFO` against the fields that aiogram 3.34.0 requires of `getMe` (`aiogram-getme-required.json`);
- the importers on the real relay logs, seam results and HTTP results of the clean and the buggy bot.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import unittest
from pathlib import Path

from helpers import *  # noqa: F401,F403
import relay_server
import secrets_scrub
import tg_relay
import tg_results
from test_tg_http import RUN

LIVE = FIXTURES / "telegram" / "live"
TEMPLATE = TGASSETS / "templates" / "aiogram_test.py.tmpl"


def recorded(name):
    return json.loads((LIVE / name).read_text(encoding="utf-8"))


class GetMe(unittest.TestCase):
    def test_the_relay_fake_bot_has_every_field_the_pinned_aiogram_requires_of_getme(self):
        required = recorded("aiogram-getme-required.json")["required"]
        self.assertEqual(recorded("aiogram-getme-required.json")["returning"], "BotFullInfo")
        answer = relay_server.fake_answer("getMe", "", 1)
        self.assertTrue(answer["ok"])
        missing = [name for name in required if name not in answer["result"]]
        self.assertEqual(missing, [], "aiogram's own get_me raises ClientDecodeError on the relay's answer (the live run of task 20)")
        for name, value in answer["result"].items():
            if name.startswith(("can_", "supports_", "has_", "needs_", "allows_")):
                self.assertIsInstance(value, bool, name)

    def test_the_generated_aiogram_test_answers_getme_with_every_required_field(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        start = text.index("BOT_INFO = {")
        depth, end = 0, start
        for index in range(text.index("{", start), len(text)):
            depth += {"{": 1, "}": -1}.get(text[index], 0)
            if depth == 0:
                end = index + 1
                break
        info = ast.literal_eval(text[text.index("{", start):end])
        required = recorded("aiogram-getme-required.json")["required"]
        self.assertEqual([name for name in required if name not in info], [])

    def test_the_api_server_urls_are_the_test_shape_only_when_spelled_out(self):
        urls = recorded("aiogram-api-server-urls.json")
        self.assertIn("/test/getMe", urls["explicit_base_and_file"])
        self.assertNotIn("/test/", urls["from_base"])                                   # PF-16: `from_base` is the production shape of any root


class Importers(unittest.TestCase):
    """The importers read the real relay logs and results of both bots."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.tg = self.run_dir / "telegram"
        self.tg.mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def load(self, bot):
        shutil.copyfile(str(LIVE / ("relay-record-%s.jsonl" % bot)), str(self.tg / tg_relay.RECORDED_NAME))
        (self.tg / "seams" / "1").mkdir(parents=True)
        (self.tg / "seams" / "1" / "result.json").write_text((LIVE / ("seams-aiogram-%s.json" % bot)).read_text(encoding="utf-8"), encoding="utf-8")
        for number, case in enumerate(("initdata-forgery", "initdata-replay", "webhook-secret"), 1):
            (self.tg / "http" / str(number)).mkdir(parents=True)
            (self.tg / "http" / str(number) / "result.json").write_text((LIVE / ("http-%s-%s.json" % (bot, case))).read_text(encoding="utf-8"), encoding="utf-8")
        return tg_results.candidates(self.tg, run_dir=self.run_dir)

    def test_the_log_of_the_clean_bot_is_complete_and_its_results_hold_no_candidate(self):
        found = self.load("clean")
        self.assertEqual(tg_relay.read_log_state(self.tg / tg_relay.RECORDED_NAME)["state"], "complete")      # a clean stop of the relay closed it
        self.assertEqual(found["candidates"], [])
        self.assertTrue(found["complete"], found["failed_runs"])

    def test_the_results_of_the_buggy_bot_become_exactly_the_seeded_candidates(self):
        found = self.load("buggy")
        self.assertEqual(tg_relay.read_log_state(self.tg / tg_relay.RECORDED_NAME)["state"], "complete")
        self.assertTrue(found["complete"], found["failed_runs"])
        self.assertEqual(sorted(c["oracle"] for c in found["candidates"]), ["auth-date-unchecked", "callback-data-over-64", "tg-seam-failure", "webhook-no-secret"])
        for candidate in found["candidates"]:
            self.assertTrue(candidate["id"].startswith("TG-"))
