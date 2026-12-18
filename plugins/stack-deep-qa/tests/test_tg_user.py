"""Plan 5, task 17: the Telethon driver, the test accounts, the `~~tg-user` contract and the evidence policy.

No Telegram, no network, no Docker: the driver's logic runs over a fake client (`tg_driver.Driver(client, tl)`), and `tg_user.py` and `tg_accounts.py` run in this process against a fake `docker` that
plays the driver container (it reads the mounted args file, writes the mounted answer and session). The guard command is the real one (`common.guarded`), read by the real reader
(`tools.required_class`) and judged by the real gate (`qa_guard._gate`) before the child runs. Test numbers, hashes and tokens are built at run time: a planted value is looked for in everything the run left
behind, and it must stand only in the private files that are meant to hold it."""
from __future__ import annotations

import contextlib
import io
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import stat
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import cmdkit
import findings
import provision
import qa_guard
import scope_yaml
import secret_file
import secrets_scrub
import tg_accounts
import tg_driver
import tg_purge
import tg_relay
import tg_results
import tg_user
import tools
from scope import _DRAFT_HEADER

RUN = "20261214-130000-abcd"
HASH_VALUE = "hash" + "value" + "-" + "qrstu" + "123"                               # joined here: a planted api_hash
API_ID = "1234" + "567"
SESSION = "sess" + "ion" + "-" + "string" + "-" + "abcdefghijklmnop"                  # joined here: a planted session
TOKEN = "424242" + ":" + "demo" * 9                                                   # joined here: a bot-token-shaped run, only at run time
TEXT_VALUE = "planted" + "-text-" + "zq91"
CLASSES = ["observe", "mutate"]
BOT = "@demo_bot"


# ---------------------------------------------------------------- the driver over a fake client

class FakeFlood(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


class FakeUnoccupied(Exception):
    pass


class FakeCodeInvalid(Exception):
    pass


class Request:
    def __init__(self, **kw):
        self.kw = kw


class Button:
    def __init__(self, text, data=None, url=None):
        self.text, self.data, self.url = text, data, url


class KeyboardButtonCallback(Button):
    pass


class Row:
    def __init__(self, buttons):
        self.buttons = buttons


class Msg:
    def __init__(self, i, text="", bot=True, rows=None, edited=False):
        self.id, self.message, self.sender = i, text, types.SimpleNamespace(bot=bot)
        self.reply_markup = types.SimpleNamespace(rows=[Row(r) for r in rows]) if rows else None
        self.entities = []
        self.edit_date = datetime(2026, 12, 14, tzinfo=timezone.utc) if edited else None
        self.date = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)
        self.clicked = []

    def click(self, **kw):
        self.clicked.append(kw)
        return types.SimpleNamespace(message="clicked", alert=False, url=None)


class FakeClient:
    def __init__(self):
        self.sent, self.requests, self.floods = [], [], []
        self.messages = {}
        self.next_id = 100

    def send_message(self, chat, text, reply_to=None):
        if self.floods:
            raise FakeFlood(self.floods.pop(0))
        self.next_id += 1
        self.sent.append((chat, text))
        return Msg(self.next_id, text, bot=False)

    def get_messages(self, chat, ids=None, limit=None, min_id=None):
        if ids is not None:
            return self.messages.get(ids)
        return [m for m in sorted(self.messages.values(), key=lambda m: -m.id) if min_id is None or m.id > min_id][:limit or 1]

    def __call__(self, request):
        self.requests.append(request)
        return types.SimpleNamespace(message="Forbidden", alert=True, url=None)


class Clock:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def make_driver(client=None, allowed=("demo_bot",)):
    clock = Clock()
    tl = types.SimpleNamespace(GetBotCallbackAnswerRequest=Request, errors=types.SimpleNamespace(FloodWaitError=FakeFlood, PhoneNumberUnoccupiedError=FakeUnoccupied,
                                                                                                    PhoneCodeInvalidError=FakeCodeInvalid, PhoneCodeEmptyError=FakeCodeInvalid))
    client = client or FakeClient()
    return tg_driver.Driver(client, tl, list(allowed), sleep=clock.sleep, clock=clock.time), client, clock


class DriverOps(unittest.TestCase):
    def test_describe_declares_environments_test_and_the_contract_ops(self):
        described = tg_driver.describe()
        self.assertEqual(described["driver"], "telethon")
        self.assertEqual(described["environments"], ["test"])
        self.assertEqual(set(described["ops"]), {"describe", "open_dialog", "send_text", "press_button", "read_last", "wait_reply", "upload_file", "read_entities", "inline_query"})
        self.assertEqual(described["pacing"]["per_chat_interval_s"], 1.0)
        self.assertEqual(described["pacing"]["flood_sleep_max_s"], 60)
        for flag in ("forged_callback_data", "press_button_data", "answer_text", "start_param"):
            self.assertIn(flag, described["capabilities"])
        self.assertEqual(tg_user.own_describe(), described)
        driver, _client, _clock = make_driver()
        self.assertEqual(driver.run("describe", {}), described)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(tg_user.main(["describe"]), 0)
        self.assertEqual(json.loads(out.getvalue()), described)

    def test_the_contract_file_lists_every_op_and_flag_once(self):
        text = (PLUGIN / "skills/telegram-qa/references/tg-user-contract.md").read_text()
        for op in tg_driver.CONTRACT_OPS:
            self.assertEqual(len(re.findall(r"^\| `%s` \|" % op, text, re.M)), 1, op)
        flags = text.split("## Capability flags")[1].split("##")[0]
        for flag in tg_driver.CAPABILITIES:
            self.assertEqual(flags.count("`%s`" % flag), 1, flag)
        for error in ("flood_wait", "unsupported", "timeout", "not_in_scope", "forbidden_tool"):
            self.assertIn("`%s`" % error, text)

    def test_press_button_by_data_uses_the_raw_callback_request(self):
        driver, client, _clock = make_driver()
        pressed = Msg(7, "menu", rows=[[KeyboardButtonCallback("Open", data=b"view:11")]])
        client.messages[7] = pressed
        out = driver.run("press_button", {"chat": BOT, "message_id": 7, "by": "data", "value": "view:" + "7" * 70})      # more bytes than any real button holds
        self.assertEqual(len(client.requests), 1)
        request = client.requests[0]
        self.assertIsInstance(request, Request)
        self.assertEqual((request.kw["peer"], request.kw["msg_id"]), ("demo_bot", 7))
        self.assertIsInstance(request.kw["data"], bytes)
        self.assertEqual(request.kw["data"], ("view:" + "7" * 70).encode())
        self.assertEqual(pressed.clicked, [])                                                  # Message.click(data=) would only match a button the message has
        self.assertEqual((out["answer_text"], out["alert"]), ("Forbidden", True))
        by_text = driver.run("press_button", {"chat": BOT, "message_id": 7, "by": "text", "value": "Open"})
        self.assertEqual(pressed.clicked, [{"text": "Open"}])
        self.assertEqual(len(client.requests), 1)                                              # the text press made no raw request
        self.assertEqual(by_text["answer_text"], "clicked")

    def test_messages_carry_their_buttons_and_the_bytes_of_their_data(self):
        driver, client, _clock = make_driver()
        client.messages[9] = Msg(9, "Pick", rows=[[KeyboardButtonCallback("A", data=b"a:1"), Button("B", url="https://shop.example.test/x")]], edited=True)
        out = driver.run("read_last", {"chat": BOT, "n": 1})
        message = out["messages"][0]
        self.assertTrue(message["edited"] and message["from_bot"])
        self.assertEqual(message["buttons"][0][0], {"text": "A", "kind": "callback", "data_hex": b"a:1".hex(), "data": "a:1"})
        self.assertEqual(message["buttons"][0][1]["url"], "https://shop.example.test/x")

    def test_floodwait_up_to_60_seconds_is_slept_and_longer_is_returned_not_retried(self):
        driver, client, clock = make_driver()
        client.floods = [30]
        out = driver.run("send_text", {"chat": BOT, "text": "hi"})
        self.assertIn("message_id", out)
        self.assertIn(31, clock.slept)                                                         # slept the wait (and a second)
        self.assertEqual(len(client.sent), 1)
        driver, client, clock = make_driver()
        client.floods = [75, 1]
        out = driver.run("send_text", {"chat": BOT, "text": "hi"})
        self.assertEqual(out, {"error": "flood_wait", "wait_seconds": 75})                      # longer: returned
        self.assertEqual(client.sent, [])                                                       # and never retried
        self.assertEqual(client.floods, [1])
        self.assertFalse([s for s in clock.slept if s >= 60])
        driver, client, clock = make_driver()
        client.floods = [5, 6]
        out = driver.run("send_text", {"chat": BOT, "text": "hi"})                              # a second flood after the one retry is returned, not looped on
        self.assertEqual(out["error"], "flood_wait")
        self.assertEqual(client.sent, [])
        self.assertEqual(json.loads((FIXTURES / "telegram/floodwait.json").read_text()), {"error": "flood_wait", "wait_seconds": 75})

    def test_one_message_a_second_to_a_chat(self):
        driver, client, clock = make_driver()
        driver.run("send_text", {"chat": BOT, "text": "one"})
        driver.run("send_text", {"chat": BOT, "text": "two"})
        self.assertEqual(len(client.sent), 2)
        self.assertTrue(any(abs(s - 1.0) < 1e-6 for s in clock.slept), clock.slept)             # the second send waited out the first's second
        pacer = tg_driver.Pacer(clock.time, clock.sleep)
        self.assertEqual(pacer.wait("x"), 0.0)
        clock.now += 0.25
        self.assertAlmostEqual(pacer.wait("x"), 0.75)
        self.assertEqual(pacer.wait("y"), 0.0)                                                  # another chat has its own second

    def test_a_chat_the_run_does_not_name_is_not_in_scope_and_an_unknown_op_is_forbidden(self):
        driver, client, _clock = make_driver()
        self.assertEqual(driver.run("send_text", {"chat": "@other_bot", "text": "x"})["error"], "not_in_scope")
        self.assertEqual(driver.run("send_text", {"chat": "BotFather", "text": "x"})["error"], "not_in_scope")
        self.assertEqual(driver.run("delete_messages", {"chat": BOT})["error"], "forbidden_tool")
        self.assertEqual(driver.run("open_dialog", {"bot": "someone_else"})["error"], "not_in_scope")
        self.assertEqual(client.sent, [])
        botfather, client2, _ = make_driver(allowed=("BotFather",))
        self.assertIn("message_id", botfather.run("send_text", {"chat": "@BotFather", "text": "/newbot"}))

    def test_open_dialog_sends_the_start_parameter_as_plain_text(self):
        driver, client, _clock = make_driver()
        driver.run("open_dialog", {"bot": BOT, "start_param": "ref-1"})
        driver.run("open_dialog", {"bot": BOT})
        self.assertEqual([t for _c, t in client.sent], ["/start ref-1", "/start"])

    def test_wait_reply_times_out_instead_of_hanging(self):
        driver, client, clock = make_driver()
        out = driver.run("wait_reply", {"chat": BOT, "after_message_id": 5, "timeout_s": 3})
        self.assertEqual((out["messages"], out["timed_out"]), ([], True))
        self.assertGreaterEqual(clock.now, 1003.0)
        client.messages[6] = Msg(6, "pong")
        out = driver.run("wait_reply", {"chat": BOT, "after_message_id": 5, "timeout_s": 3})
        self.assertEqual((out["timed_out"], out["messages"][0]["text"]), (False, "pong"))

    def test_signup_distinguishes_a_rejected_code_and_never_returns_the_session(self):
        driver, client, _clock = make_driver()
        client.send_code_request = lambda phone: None
        client.sign_in = mock.Mock(side_effect=FakeCodeInvalid())
        client.get_me = lambda: types.SimpleNamespace(id=5)
        self.assertEqual(driver.run("signup", {"phone": TEST_PHONE, "code": "22222"}), {"error": "code_invalid", "detail": "FakeCodeInvalid unknown length=unknown"})
        client.sign_in = mock.Mock(side_effect=FakeUnoccupied())
        client.sign_up = mock.Mock()
        out = driver.run("signup", {"phone": TEST_PHONE, "code": "22222", "first_name": "QA"})
        self.assertEqual(out, {"user_id": 5, "signed_up": True})
        client.sign_up.assert_called_once_with("22222", first_name="QA", last_name="")

    def test_signup_takes_a_telegram_test_number_and_no_other(self):                                  # final fix wave B6
        for phone in ("x", "", "+" + TEST_PHONE, " " + TEST_PHONE, TEST_PHONE + "\n", TEST_PHONE[:-1], TEST_PHONE + "0", "99966" + "0" + "1234", "99966" + "4" + "1234",
                      "99967" + "1" + "1234", "15555550100", "\uff19" * 10, TEST_PHONE.replace("9", "\u0669", 1), None, 99966 * 100000):
            driver, client, _clock = make_driver()
            client.send_code_request = mock.Mock()
            client.sign_in = mock.Mock()
            out = driver.run("signup", {"phone": phone, "code": "22222"})
            self.assertEqual(out["error"], "unsupported" if not isinstance(phone, str) else "not_in_scope", repr(phone))
            client.send_code_request.assert_not_called()                                                 # nothing was asked of Telegram for a number that is not a test number
            client.sign_in.assert_not_called()
        for dc in "123":
            driver, client, _clock = make_driver()
            client.send_code_request = mock.Mock()
            client.sign_in = mock.Mock(side_effect=FakeCodeInvalid())
            out = driver.run("signup", {"phone": "99966" + dc + "4711", "code": "22222"})
            self.assertEqual(out["error"], "code_invalid")
            client.send_code_request.assert_called_once()

    def test_a_rejected_code_says_what_telegram_announced_and_never_the_number_or_the_code(self):
        """The live run of 2026-12-17: every documented code was rejected on DC 1, 2 and 3 while Telegram announced an SMS code of five digits; the bare `code_invalid` hid that."""
        driver, client, _clock = make_driver()
        sms = type("SentCodeTypeSms", (), {})()
        sms.length = 5
        client.send_code_request = lambda phone: types.SimpleNamespace(type=sms)
        client.sign_in = mock.Mock(side_effect=FakeCodeInvalid())
        out = driver.run("signup", {"phone": TEST_PHONE, "code": "22222"})
        self.assertEqual(out, {"error": "code_invalid", "detail": "FakeCodeInvalid SentCodeTypeSms length=5"})
        self.assertNotIn(TEST_PHONE, json.dumps(out))
        self.assertNotIn("22222", json.dumps(out))
        client.send_code_request = lambda phone: types.SimpleNamespace(type=types.SimpleNamespace(length="five"))
        self.assertEqual(driver.run("signup", {"phone": TEST_PHONE, "code": "22222"})["detail"], "FakeCodeInvalid SimpleNamespace length=unknown")    # a length that is not an int is not repeated

    def test_the_driver_file_imports_telethon_only_inside_connect(self):
        source = (PLUGIN / "skills/telegram-qa/assets/telegram/tg_driver.py").read_text()
        top = source.split("def connect(")[0].split("class Driver")[0]
        self.assertNotIn("import telethon", top)
        self.assertNotIn("from telethon", top)
        self.assertIn("flood_sleep_threshold=FLOOD_SLEEP_MAX", source)
        self.assertIn("set_dc(", source)
        self.assertIn('"rdns": False', source)


# ---------------------------------------------------------------- run-time payloads

class Payloads(unittest.TestCase):
    def test_canaries_are_assembled_at_run_time_and_start_params_cover_the_limits(self):
        for kind in tg_user.CANARY_KINDS:
            made = tg_user.canaries(RUN, kind)
            self.assertEqual(len(made), 5)
            self.assertTrue(all(isinstance(c, str) and c for c in made))
        nonce = tg_user.nonce_of(RUN)
        specs = {s["id"]: s for s in tg_user.canary_specs(RUN, "text")}
        self.assertIn("QA" + nonce, specs["curly"]["text"])
        self.assertEqual(specs["curly"]["evaluated"], "49QA" + nonce)
        self.assertNotIn(specs["curly"]["evaluated"], specs["curly"]["text"])                  # the unevaluated text cannot stand in for the evaluated one
        self.assertNotIn(specs["shell"]["evaluated"], specs["shell"]["text"])
        self.assertEqual({s["expect"] for s in specs.values()}, {"eval", "error", "silent"})
        other = tg_user.canaries("20261214-130000-abce", "text")
        self.assertNotEqual(other, tg_user.canaries(RUN, "text"))                                # another run, another marker
        self.assertTrue(all(len(c) <= 100 and "/" not in c for c in tg_user.canaries(RUN, "file_name")))
        with self.assertRaises(ValueError):
            tg_user.canaries(RUN, "nothing")
        with self.assertRaises(ValueError):
            tg_user.canaries("not a run", "text")
        # nothing is stored whole: no file of the plugin holds a canary as one literal
        whole = ["{" + "{7*7}" + "}", "$" + "{7*7}", "$" + "(printf", "<" + "b>QA"]                       # joined here: so that this file holds none either
        ours = [p for p in (PLUGIN / "skills/telegram-qa/scripts").glob("tg_*.py")] + [PLUGIN / "skills/telegram-qa/assets/telegram/tg_driver.py", PLUGIN / "CONNECTORS.md",
                PLUGIN / "skills/telegram-qa/references/tg-user-contract.md", PLUGIN / "skills/telegram-qa/references/test-dc.md", PLUGIN / "skills/telegram-qa/references/tos.md",
                PLUGIN / "tests/test_tg_user.py", PLUGIN / "tests/test_tg_results.py", *(PLUGIN / "tests/fixtures/telegram").glob("*.json*")]
        for path in ours:
            if path.is_file():
                text = path.read_text(errors="replace")
                for literal in whole:
                    self.assertNotIn(literal, text, (path.name, literal))

    def test_start_params_cover_the_limits(self):
        params = tg_user.start_param_specs(RUN)
        self.assertEqual([p["kind"] for p in params], list(tg_user.START_KINDS))
        by = {p["kind"]: p["value"] for p in params}
        self.assertEqual(len(by["len64"]), 64)
        self.assertEqual(len(by["len65"]), 65)
        self.assertEqual(by["empty"], "")
        self.assertRegex(by["len64"], r"^[A-Za-z0-9_-]{64}$")                                   # the allowed set
        self.assertRegex(by["len65"], r"^[A-Za-z0-9_-]{65}$")
        self.assertEqual(by["repeated"].split(" ")[0], by["repeated"].split(" ")[1])
        self.assertRegex(by["foreign-id"], r"^\d+$")
        self.assertTrue(by["spent-token"])
        self.assertEqual(tg_user.start_params(RUN), [p["value"] for p in params])
        self.assertNotEqual(tg_user.start_params("20261214-130000-abce"), tg_user.start_params(RUN))

    def test_a_canary_of_the_context_fills_the_text_and_the_caller_carries_no_payload(self):
        out, ctx = tg_user.check_args("send_text", {"chat": BOT, "ctx": {"case": "c1", "step": "probe", "canary": {"kind": "text", "id": "curly"}}}, RUN)
        self.assertEqual(out["text"], tg_user.canary_specs(RUN, "text")[1]["text"])
        self.assertEqual(ctx["canary"]["expect"], "eval")
        self.assertIn("evaluated", ctx["canary"])
        out, _ctx = tg_user.check_args("open_dialog", {"bot": BOT, "ctx": {"start_param_kind": "len65"}}, RUN)
        self.assertEqual(len(out["start_param"]), 65)
        out, _ctx = tg_user.check_args("send_text", {"chat": BOT, "text": "mine", "ctx": {"canary": {"kind": "text", "id": "curly"}}}, RUN)
        self.assertEqual(out["text"], "mine")                                                    # a text the caller gave is never replaced

    def test_arguments_are_typed_bounded_and_named_by_key_only_in_errors(self):
        bad = [("send_text", {"chat": BOT, "text": "x", "extra": 1}), ("send_text", {"text": "x"}), ("press_button", {"chat": BOT, "message_id": 1, "by": "voice", "value": "v"}),
               ("press_button", {"chat": BOT, "message_id": True, "by": "data", "value": "v"}), ("send_text", {"chat": "no spaces here", "text": "x"}),
               ("send_text", {"chat": BOT, "text": "x" * 5000}), ("upload_file", {"chat": BOT, "path": "../etc/x"}), ("send_text", {"chat": BOT, "text": "x", "ctx": {"owner": "c"}}),
               ("send_text", {"chat": BOT, "text": "x", "ctx": {"unknown": 1}}), ("send_text", {"chat": BOT, "text": "x", "ctx": {"canary": {"kind": "text", "id": "Bad Id"}}}),
               ("send_text", {"chat": BOT, "text": "x", "ctx": {"before_sha": "zz"}}), ("delete_messages", {"chat": BOT}), ("send_text", ["list"])]
        for op, raw in bad:
            with self.assertRaises(ValueError, msg=(op, raw)) as caught:
                tg_user.check_args(op, raw, RUN)
            self.assertNotIn(TEXT_VALUE, str(caught.exception))


class Terms(unittest.TestCase):
    def test_tos_quotes_the_terms_the_layer_rests_on_and_the_owners_condition(self):
        text = (PLUGIN / "skills/telegram-qa/references/tos.md").read_text()
        for quoted in ("1.4: \"It is forbidden to interfere with the basic functionality of Telegram.", "1.5: \"Your use of the Telegram API is further subject to the Telegram Terms of Service for Content Licensing",
                       "benchmarking", "4.3: \"You agree not to use your TPA to collect, store, aggregate or process data beyond what is essential", "explicit, informed, affirmative and continued consent",
                       "purged after the report", "API terms 2.1", "closed to new accounts", "`~~tg-user`"):
            self.assertIn(quoted, text)
        for script in ("tg_purge.py", "user/transcript.jsonl"):
            self.assertIn(script, text)

    def test_the_test_dc_reference_names_the_documented_shape_and_what_is_unverified(self):
        text = (PLUGIN / "skills/telegram-qa/references/test-dc.md").read_text()
        for needle in ("99966XYYYY", "five times", "UNVERIFIED", "port 443", "private file", "TG_TEST_BOT_TOKEN"):
            self.assertIn(needle, text)


class Selection(unittest.TestCase):
    def test_the_first_driver_whose_environments_hold_the_target_is_picked_and_the_plugins_own_is_first(self):
        own = tg_user.own_describe()
        private = {"driver": "other", "environments": ["production"], "capabilities": [], "pacing": {}}
        both = {"driver": "both", "environments": ["test", "production"]}
        self.assertEqual(tg_user.pick_driver("test", [own, private, both])["driver"], "telethon")
        self.assertEqual(tg_user.pick_driver("production", [own, private, both])["driver"], "other")
        self.assertEqual(tg_user.pick_driver("production", [own, both])["driver"], "both")
        self.assertIsNone(tg_user.pick_driver("production", [own]))
        self.assertIsNone(tg_user.pick_driver("test", [{"driver": "x"}, {"driver": "y", "environments": "test"}, "junk"]))
        self.assertEqual(tg_user.telegram_environment("local"), "test")
        self.assertEqual(tg_user.telegram_environment("staging"), "production")
        self.assertEqual(tg_user.telegram_environment("production"), "production")

    def test_connectors_defines_tg_user_and_names_no_private_adapter(self):
        text = (PLUGIN / "CONNECTORS.md").read_text()
        self.assertIn("`~~tg-user`", text)
        self.assertIn("the plugin's own driver (`skills/telegram-qa/scripts/tg_user.py`", text)
        self.assertIn("any driver the user binds that implements the contract in `skills/telegram-qa/references/tg-user-contract.md`", text)
        self.assertIn("environments", text)
        forbidden = ["deep-qa-" + "private", "tg-user-" + "adapter", "tg-" + "client"]                  # joined here so that this file holds none of them either
        for path in PLUGIN.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in (".py", ".md", ".json", ".yml", ".txt", ".toml", ".tmpl"):
                content = path.read_text(errors="replace").lower()
                for name in forbidden:
                    self.assertNotIn(name, content, (str(path.relative_to(PLUGIN)), name))


# ---------------------------------------------------------------- the accounts and the driver container, against a fake docker

class FakeDocker:
    """Plays `docker` for the run: the relay is up, the driver's container is created by `docker run` and gone afterwards. A `handler(op, role, args, state)` plays the driver and returns its answer."""

    def __init__(self, test):
        self.test = test
        self.calls = []
        self.leftover = False
        self.handler = lambda op, role, args: {"error": "unsupported"}
        self.guard_calls = []

    def __call__(self, argv, env=None, cwd=None, timeout=None):
        argv = [str(a) for a in argv]
        self.calls.append({"argv": argv, "env": dict(env or {}), "timeout": timeout})
        if argv[0] != "docker":
            return self.guard(argv, env, cwd, timeout)
        if argv[1:3] == ["network", "inspect"]:
            return 0, "[{}]", ""
        if argv[1] == "inspect":
            if argv[2] == provision.tguser_name(RUN) and self.leftover:
                return 0, json.dumps([{"Config": {"Labels": {provision.RUN_LABEL: RUN}}}]), ""
            return (0, json.dumps([{"Config": {"Labels": {provision.RUN_LABEL: RUN}}}]), "") if argv[2] == provision.tgrelay_name(RUN) else (1, "", "no such object")
        if argv[1] == "rm":
            return 0, "", ""
        if argv[1] == "run":
            return self.run_driver(argv)
        return 1, "", "unexpected"

    def run_driver(self, argv):
        mounts = {}
        for i, word in enumerate(argv):
            if word == "-v":
                src, dst, mode = argv[i + 1].rsplit(":", 2)
                mounts[dst] = (src, mode)
        op, role = argv[-2], argv[-1]
        self.test.assertNotIn("/session", mounts)                                                  # a file, never the folder that also holds the bot token
        args = json.loads(Path(mounts["/io"][0], "args.json").read_text())
        answer = self.handler(op, role, args, mounts)
        Path(mounts["/io"][0], "result.json").write_text(json.dumps(answer))
        return 0, "", ""

    def guard(self, argv, env, cwd, timeout):
        inner = argv[argv.index("--") + 1:]
        target, cls = argv[argv.index("--target") + 1], argv[argv.index("--class") + 1]
        record = {"argv": argv, "inner": inner, "target": target, "class": cls}
        self.guard_calls.append(record)
        refusal = qa_guard._gate(self.test.judge, inner, target, cls)[0]
        if refusal is not None:
            record["refusal"] = refusal
            return 125, "", json.dumps(refusal) + "\n"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_user.main(inner[3:])
        return code, out.getvalue(), err.getvalue()

    def driver_runs(self):
        return [c for c in self.calls if c["argv"][:2] == ["docker", "run"]]


class Base(unittest.TestCase):
    def scope_text(self, bot_classes=CLASSES, env="local", also=()):
        targets = [{"id": "bot-0", "kind": "bot", "match": BOT, "env": env, "classes": bot_classes}]
        targets += [{"id": "bot-%d" % (i + 1), "kind": "bot", "match": BOT, "env": e, "classes": bot_classes} for i, e in enumerate(also)]
        return _DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets})

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": self.scope_text(), "README.md": "x\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "telegram").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(secrets_scrub.clear_cache)
        self.notes, self.sleeps = [], []
        self.site = self.root.parent / (self.root.name + "-site")
        (self.site / "telethon").mkdir(parents=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.site), ignore_errors=True))
        mock.patch.dict(os.environ, {"TG_TEST_API_ID": API_ID, "TG_TEST_API_HASH": HASH_VALUE, "TG_TEST_BOT_TOKEN": ""}).start()
        made, real_make = [], secret_file.make_private_dir                                      # the session folders of these tests are made in the real temp folder: each test removes the ones it made

        def making(prefix, *args, **kwargs):
            path = real_make(prefix, *args, **kwargs)
            made.append(str(path))
            return path
        mock.patch.object(secret_file, "make_private_dir", making).start()
        self.addCleanup(lambda: [shutil.rmtree(folder, ignore_errors=True) for folder in made])
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision, "site_dir", lambda name, lock, environ: self.site).start()
        mock.patch.object(tg_user, "SLEEP", lambda s: self.sleeps.append(s)).start()
        self.chowns = []
        mock.patch.object(tg_user, "CHOWN", lambda path, uid, gid, follow_symlinks=True: self.chowns.append((path, uid, gid, follow_symlinks))).start()
        mock.patch.object(tg_accounts, "SLEEP", lambda s: self.sleeps.append(s)).start()
        mock.patch.object(tg_accounts, "RNG", random.Random(7)).start()
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
        self.docker = FakeDocker(self)
        mock.patch.object(tg_user, "RUNNER", self.docker).start()
        self.sessions = []
        self.docker.handler = self.driver

    def driver(self, op, role, args, mounts):
        if op == "signup":
            session = Path(mounts["/session/%s.session" % role][0])
            session.write_text(SESSION)
            return {"user_id": 5, "signed_up": True}
        return {"error": "unsupported"}

    def call(self, module, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(["--root", str(self.root), *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def provision(self, role="a"):
        return self.call(tg_accounts, "provision", "--run", RUN, "--role", role)

    def op(self, role, op, doc, *extra):
        self.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(doc).encode()))
        with mock.patch("sys.stdin", self.stdin):
            return self.call(tg_user, "op", "--run", RUN, "--target", "bot:" + BOT, "--role", role, "--op", op, "--json", "-", *extra)

    def state(self):
        return json.loads((self.run_dir / "telegram/user/accounts.json").read_text())

    def everything(self, skip=()):
        """Every byte the run left behind that is not a private file: results, transcript, evidence, state, notes and the printed streams."""
        parts = [self.out, self.err, json.dumps(self.notes), json.dumps([c["argv"] for c in self.docker.calls])]
        for path in self.run_dir.rglob("*"):
            if path.is_file() and path.name not in skip:
                parts.append(path.read_text(errors="replace"))
        return "\n".join(parts)


class Accounts(Base):
    def test_test_numbers_and_codes_follow_the_documented_shape(self):
        rng = random.Random(3)
        for dc in (1, 2, 3):
            number = tg_accounts.test_number(dc, rng)
            self.assertRegex(number, r"^99966%d\d{4}$" % dc)
            self.assertEqual(tg_accounts.login_code(dc), str(dc) * 5)
            self.assertEqual(tg_accounts.login_code(dc, 6), str(dc) * 6)
        for bad in (0, 4, True, "2"):
            with self.assertRaises(ValueError):
                tg_accounts.test_number(bad, rng)
            with self.assertRaises(ValueError):
                tg_accounts.login_code(bad)
        with self.assertRaises(ValueError):
            tg_accounts.login_code(2, 7)
        self.assertGreater(len({tg_accounts.test_number(2, rng) for _ in range(50)}), 40)                      # the four random digits vary

    def test_a_new_number_is_chosen_on_floodwait(self):
        phones = []

        def handler(op, role, args, mounts):
            phones.append(args["phone"])
            if len(phones) < 3:
                return {"error": "flood_wait", "wait_seconds": 300}
            return self.driver(op, role, args, mounts)
        self.docker.handler = handler
        self.assertEqual(self.provision(), 0, self.err)
        self.assertEqual(len(phones), 3)
        self.assertEqual(len(set(phones)), 3)                                                    # a new number each time
        self.assertTrue(all(re.fullmatch(r"999662\d{4}", p) for p in phones))
        self.assertEqual(self.state()["roles"]["a"]["dc"], 2)
        self.docker.handler = lambda *a: {"error": "flood_wait", "wait_seconds": 300}           # every number floods: stop after the limit, leave no session
        self.assertEqual(self.provision("b"), 4)
        self.assertIn("could not be signed up (flood_wait)", self.err)

    def test_a_code_that_is_rejected_both_ways_stops_with_what_telegram_announced(self):
        """The live run of 2026-12-17 (the same failure on DC 1, 2 and 3): the stop names the announced kind and length, never the number or the code."""
        self.docker.handler = lambda *a: {"error": "code_invalid", "detail": "PhoneCodeInvalidError SentCodeTypeSms length=5"}
        self.assertEqual(self.provision(), 4)
        self.assertIn("could not be signed up (code_invalid, PhoneCodeInvalidError SentCodeTypeSms length=5)", self.err)
        self.assertEqual([p for p in self.run_dir.rglob("*") if p.suffix == ".session"], [])       # no session file left in the run
        self.assertNotRegex(self.err, r"99966\d{5}")
        self.assertNotIn("22222", self.err)

    def test_a_rejected_code_is_retried_at_six_digits_on_the_same_number(self):
        seen = []

        def handler(op, role, args, mounts):
            seen.append((args["phone"], args["code"]))
            if len(args["code"]) == 5:
                return {"error": "code_invalid"}
            return self.driver(op, role, args, mounts)
        self.docker.handler = handler
        self.assertEqual(self.provision(), 0, self.err)
        self.assertEqual(seen[0][0], seen[1][0])
        self.assertEqual((seen[0][1], seen[1][1]), ("22222", "222222"))
        self.assertIn("login code of 6 digits", self.out)                                          # what the live run records: how long the code was (the number and the code never are printed)
        self.assertNotIn("222222", self.out.replace("login code of 6 digits", ""))

    def test_a_first_code_that_works_is_reported_as_five_digits(self):
        self.assertEqual(self.provision(), 0, self.err)
        self.assertIn("login code of 5 digits", self.out)

    def test_the_session_lives_in_a_private_file_and_is_removed_at_down(self):
        self.assertEqual(self.provision(), 0, self.err)
        state = self.state()
        folder = Path(state["session_dir"])
        session = folder / "a.session"
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(session).st_mode), 0o600)
        self.assertNotIn(".deep-qa", folder.parts)                                                # outside any state folder
        self.assertFalse(str(folder).startswith(str(self.root)))
        self.assertEqual(session.read_text(), SESSION)
        registry = json.loads(secrets_scrub.tg_registry_path(self.root).read_text())["runs"][RUN]
        self.assertEqual(registry["files"], [str(session)])                                       # the registry names the file, never its content
        self.assertNotIn(SESSION, json.dumps(registry))
        self.assertTrue(re.fullmatch(r"999662\d{4}", registry["phones"][0]))
        self.assertIn(SESSION, secrets_scrub.tg_values(self.root) and "".join(secrets_scrub.tg_values(self.root)))      # the scrub list holds it
        order = []
        real = secret_file.remove_private_dir

        def removing(path):
            order.append(("remove", [c["argv"][1] for c in self.docker.calls][-1]))
            return real(path)
        with mock.patch.object(secret_file, "remove_private_dir", removing):
            self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0, self.err)
        self.assertFalse(folder.exists())
        self.assertFalse((self.run_dir / "telegram/user/accounts.json").exists())
        self.assertNotIn(RUN, json.loads(secrets_scrub.tg_registry_path(self.root).read_text())["runs"])
        self.assertEqual(order, [("remove", "inspect")])                                          # the container was confirmed gone (a new inspect) before the folder went
        self.assertNotIn(SESSION, "".join(secrets_scrub.tg_values(self.root, {})))                  # and the scrub list no longer holds it

    def test_down_clears_nothing_while_the_container_remains(self):
        self.assertEqual(self.provision(), 0, self.err)
        folder = Path(self.state()["session_dir"])
        self.docker.leftover = True                                                              # `docker inspect` keeps finding it, `rm` does not remove it
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 4)
        self.assertIn("not confirmed gone", self.err)
        self.assertTrue((folder / "a.session").is_file())                                         # the state is kept
        self.assertTrue((self.run_dir / "telegram/user/accounts.json").is_file())
        self.assertIn(RUN, json.loads(secrets_scrub.tg_registry_path(self.root).read_text())["runs"])
        self.docker.leftover = False
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0)
        self.assertFalse(folder.exists())

    def test_a_container_that_is_not_this_runs_is_never_removed(self):
        def foreign(argv, env=None, cwd=None, timeout=None):
            self.docker.calls.append({"argv": list(argv), "env": {}, "timeout": timeout})
            if argv[1] == "inspect" and argv[2] == provision.tguser_name(RUN):
                return 0, json.dumps([{"Config": {"Labels": {provision.RUN_LABEL: "20261214-130000-ffff"}}}]), ""
            return 0, "", ""
        with mock.patch.object(tg_user, "RUNNER", foreign):
            self.assertFalse(tg_user.container_gone(self.root, RUN, os.environ))
        self.assertFalse([c for c in self.docker.calls if c["argv"][1] == "rm"])

    def test_the_botfather_dialogue_parses_the_token_and_falls_back_to_the_supplied_one(self):
        replies = {"/newbot": "Alright, a new bot. How are we going to call it?", tg_accounts.BOT_NAME: "Good. Now let's choose a username for your bot.",
                   tg_accounts.bot_username(RUN): "Done! Use this token to access the HTTP API:\n%s\nKeep it secure." % TOKEN}
        state = {"last": None, "ids": 200}

        def handler(op, role, args, mounts):
            if op == "signup":
                return self.driver(op, role, args, mounts)
            if op == "send_text":
                state["ids"] += 1
                state["last"] = args["text"]
                return {"message_id": state["ids"]}
            return {"messages": [{"message_id": state["ids"] + 1, "from_bot": True, "text": replies[state["last"]]}], "timed_out": False}
        self.docker.handler = handler
        self.assertEqual(self.provision(), 0, self.err)
        self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 0, self.err)
        token_file = Path(self.state()["session_dir"]) / "bot.token"
        self.assertEqual(token_file.read_text(), TOKEN)
        self.assertEqual(stat.S_IMODE(os.stat(token_file).st_mode), 0o600)
        self.assertEqual(self.state()["bot"], {"source": "botfather", "username": tg_accounts.bot_username(RUN), "token_file": "bot.token"})
        self.assertNotIn(TOKEN, self.everything())                                                # the token is in the private file only
        bound = self.run_dir / "telegram/relay-bind/allowed-bot.json"                              # final fix wave B1: the forward relay is told this bot, by its id and the token's digest
        document = json.loads(bound.read_text())
        self.assertEqual((document["schema"], document["bot_id"], document["token_sha256"]), ("deep-qa/tg-relay-bot@1", TOKEN.partition(":")[0], hashlib.sha256(TOKEN.encode()).hexdigest()))
        self.assertEqual(stat.S_IMODE(os.stat(bound).st_mode), 0o600)
        self.assertNotIn(TOKEN.partition(":")[2], bound.read_text())
        self.assertRegex(tg_accounts.bot_username(RUN), r"^[a-z][a-z0-9_]{2,28}bot$")
        self.assertTrue(5 <= len(tg_accounts.bot_username(RUN)) <= 32)
        # the dialogue fails (BotFather says no): the supplied token is the fallback
        self.docker.handler = lambda op, role, args, mounts: self.driver(op, role, args, mounts) if op == "signup" else ({"message_id": 1} if op == "send_text" else {"messages": [], "timed_out": True})
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0)
        self.assertEqual(self.provision(), 0, self.err)
        self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 4)                          # neither: ask the owner once
        self.assertIn("ask the owner once", self.err)
        with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": TOKEN}):
            self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 0, self.err)
            self.assertEqual(self.state()["bot"]["source"], "supplied")
            self.assertEqual((Path(self.state()["session_dir"]) / "bot.token").read_text(), TOKEN)
            self.assertNotIn(TOKEN, self.everything())

    def test_the_dialogue_function_names_the_failed_step_and_never_a_reply(self):
        def ask(op, args):
            return {"error": "flood_wait"} if op == "send_text" else {}
        token, why = tg_accounts.botfather_dialogue(ask, RUN)
        self.assertIsNone(token)
        self.assertIn("newbot message was not sent", why)
        self.assertEqual(tg_accounts.token_in(["no token here", "x %s y" % TOKEN]), TOKEN)
        self.assertIsNone(tg_accounts.token_in(["12345:short", "not 424242:" + "a" * 10]))

    def test_provision_stops_without_the_relay_the_credentials_or_the_site(self):
        with mock.patch.object(tg_user, "RUNNER", lambda argv, **kw: (1, "", "")):
            self.assertEqual(self.provision(), 4)
        self.assertIn("relay is not up", self.err)
        with mock.patch.dict(os.environ, {"TG_TEST_API_HASH": ""}):
            self.assertEqual(self.provision(), 4)
        self.assertIn("TG_TEST_API_HASH is not set", self.err)
        self.assertEqual(self.docker.driver_runs(), [])

    def test_the_canary_profile_names_the_account_with_this_runs_canary(self):
        seen = []
        self.docker.handler = lambda op, role, args, mounts: (seen.append(args), self.driver(op, role, args, mounts))[1]
        self.assertEqual(self.call(tg_accounts, "provision", "--run", RUN, "--role", "b", "--profile", "canary"), 0, self.err)
        self.assertIn("QA" + tg_user.nonce_of(RUN), seen[0]["first_name"])
        self.assertNotIn("QA" + tg_user.nonce_of(RUN), self.everything())                          # the name travels in the args file only, which is removed


class Operations(Base):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.provision("a"), 0, self.err)
        self.assertEqual(self.provision("b"), 0, self.err)
        self.seen = []

        def handler(op, role, args, mounts):
            self.seen.append((op, role, args, mounts))
            if op == "signup":
                return self.driver(op, role, args, mounts)
            if op == "send_text":
                return {"message_id": 41}
            if op == "wait_reply":
                return {"messages": [{"message_id": 42, "from_bot": True, "text": "echo: " + TEXT_VALUE + "\x1b]52;c;ZGVtbw==\x07 " + BIDI + "end", "buttons": [], "edited": False}], "timed_out": False}
            if op == "press_button":
                return json.loads((FIXTURES / "telegram/callback-answer.json").read_text())
            return {"error": "unsupported"}
        self.docker.handler = handler

    def test_a_production_bot_target_is_refused_by_the_public_driver(self):                       # Review Focus 2
        for env in ("production", "staging"):
            (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(env=env))
            self.docker.calls.clear()
            self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4, env)
            self.assertIn("production is blocked by the public core", self.err)
            self.assertEqual(self.docker.guard_calls, [])                                          # not even the guard was asked
            self.assertEqual(self.docker.driver_runs(), [])
            self.assertFalse((self.run_dir / "telegram/user/io/args.json").exists())
        for env in ("production", "staging"):                                                      # a hand start of the child is refused too
            (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(env=env))
            code = self.call(tg_user, "exec", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text")
            self.assertEqual(code, 4)
            self.assertIn("production is blocked by the public core", self.err)

    def test_every_send_goes_through_the_guard_as_mutate_for_the_one_bot(self):
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)
        self.assertEqual(len(self.docker.guard_calls), 1)
        call = self.docker.guard_calls[0]
        self.assertEqual((call["target"], call["class"]), ("bot:" + BOT, "mutate"))
        self.assertIn("--surface", call["argv"])
        self.assertEqual(call["argv"][call["argv"].index("--surface") + 1], "telegram")
        self.assertNotIn("refusal", call)
        self.assertEqual(tools.required_class(call["inner"]), "mutate")                            # the gate reads the child at the class the guard run carries
        for lower in ("observe",):
            self.assertEqual(qa_guard._gate(self.judge, call["inner"], "bot:" + BOT, lower)[0]["reason"], "class-too-low")
        self.assertIsNone(qa_guard._gate(self.judge, call["inner"], "bot:" + BOT, "mutate")[0])
        # the order: the guard first, the container inside it
        kinds = [c["argv"][0] if c["argv"][0] != "docker" else c["argv"][1] for c in self.docker.calls]
        self.assertLess(kinds.index("python3" if "python3" in kinds else kinds[0]), kinds.index("run"))
        self.assertEqual(len(self.docker.driver_runs()), 1)

    def test_a_scope_without_mutate_refuses_before_anything_is_sent(self):
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(bot_classes=["observe"]))
        confirm_scope(self.root, RUN)
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 125)              # the guard refuses
        self.assertEqual(self.docker.driver_runs(), [])
        code = self.call(tg_user, "exec", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text")      # and a hand start asks the same judge and stops
        self.assertEqual(code, 4)
        self.assertIn("does not allow `mutate`", self.err)
        self.assertEqual(self.docker.driver_runs(), [])

    def test_a_hand_start_with_an_unconfirmed_scope_does_not_send(self):
        shutil_rmtree = __import__("shutil").rmtree
        shutil_rmtree(str(self.root / ".deep-qa/approvals"), ignore_errors=True)
        write = tg_user.write_args_file
        write(self.root, RUN, json.dumps({"chat": BOT, "text": "hi"}).encode())
        os.chmod(str(self.run_dir / "telegram/user/io/args.json"), 0o600)
        self.docker.calls.clear()
        code = self.call(tg_user, "exec", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text")
        self.assertEqual(code, 4)
        self.assertEqual(self.docker.driver_runs(), [])

    def test_op_arguments_travel_through_a_private_file_and_never_argv(self):                    # PF-17
        self.docker.calls.clear()
        text = "%s %s" % (TEXT_VALUE, "99966" + "2" + "4711")                                      # message text and a test number
        phone = "99966" + "2" + "4711"
        tg_accounts.register(self.root, RUN, phone=phone)
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": text}), 0, self.err)
        for call in self.docker.calls:
            joined = " ".join(call["argv"])
            self.assertNotIn(TEXT_VALUE, joined)
            self.assertNotIn(phone, joined)
        self.assertNotIn(TEXT_VALUE, json.dumps(self.notes))
        self.assertNotIn(phone, json.dumps(self.notes))
        guard = self.docker.guard_calls[0]["argv"]
        child = guard[guard.index("--") + 1:]
        self.assertEqual([w for w in child if w in tg_user.OPS], ["send_text"])                    # argv carries the operation and the role
        self.assertEqual(child[child.index("--role") + 1], "a")
        self.assertEqual(self.seen[-1][2], {"chat": BOT, "text": text})                             # the driver got them through the mounted file
        self.assertFalse((self.run_dir / "telegram/user/io/args.json").exists())                   # removed when the operation is over
        self.assertFalse((self.run_dir / "telegram/user/io/result.json").exists())
        self.assertNotIn(phone, self.everything())                                                  # masked (the number is registered for the scrub) in every kept file

    def test_the_args_file_must_be_private_and_plain(self):
        folder = self.run_dir / "telegram/user/io"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "args.json"
        path.write_text(json.dumps({"chat": BOT, "text": "hi"}))
        os.chmod(str(path), 0o644)
        out = io.StringIO()
        code = self.call(tg_user, "op", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text")
        self.assertEqual(code, 2)
        self.assertIn("mode must be 0600", self.err)
        os.chmod(str(path), 0o600)
        self.assertEqual(self.call(tg_user, "op", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text"), 0, self.err)
        self.assertFalse(path.exists())
        outside = self.root / "elsewhere.json"
        outside.write_text("{}")
        os.symlink(str(outside), str(path))
        self.assertEqual(self.call(tg_user, "op", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text"), 2)
        del out

    def test_json_never_takes_a_value_on_the_command_line(self):
        self.assertEqual(self.call(tg_user, "op", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text", "--json", json.dumps({"chat": BOT, "text": "x"})), 2)
        self.assertIn("never stand on a command line", self.err)
        self.assertEqual(self.docker.guard_calls, [])

    def test_the_result_is_hostile_text_cleaned_masked_and_kept_in_the_transcript(self):
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi", "ctx": {"case": "c1", "step": "probe"}}), 0, self.err)
        self.assertEqual(self.op("a", "wait_reply", {"chat": BOT, "after_message_id": 41, "ctx": {"case": "c1", "step": "probe"}}), 0, self.err)
        printed = json.loads(self.out.strip().splitlines()[-1])
        text = printed["result"]["messages"][0]["text"]
        self.assertTrue(text.startswith("echo: %s" % TEXT_VALUE))
        for hostile in ("\x1b", "\x07", BIDI, "ZGVtbw"):
            self.assertNotIn(hostile, json.dumps(printed))
        lines = [json.loads(line) for line in (self.run_dir / "telegram/user/transcript.jsonl").read_text().splitlines()]
        self.assertEqual([(r["n"], r["role"], r["op"]) for r in lines], [(1, "a", "send_text"), (2, "a", "wait_reply")])
        self.assertEqual(lines[0]["ctx"], {"case": "c1", "step": "probe"})
        self.assertEqual(lines[1]["schema"], "deep-qa/tg-transcript@1")
        self.assertTrue((self.run_dir / "telegram/user/ops/1/result.json").is_file())
        self.assertEqual(stat.S_IMODE(os.stat(self.run_dir / "telegram/user/transcript.jsonl").st_mode), 0o600)
        self.assertEqual(self.notes[-1][1]["status"], "ran")

    def test_a_driver_error_is_a_result_a_failed_note_and_never_an_empty_success(self):
        self.docker.handler = lambda *a: json.loads((FIXTURES / "telegram/floodwait.json").read_text())
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)
        printed = json.loads(self.out.strip().splitlines()[-1])
        self.assertEqual(printed["result"], {"error": "flood_wait", "wait_seconds": 75})
        self.assertEqual((self.notes[-1][1]["status"], self.notes[-1][1]["error"]), ("failed", "flood_wait"))
        self.docker.handler = lambda *a: ["not", "an", "object"]
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0)
        self.assertEqual(json.loads(self.out.strip().splitlines()[-1])["result"]["error"], "driver_failed")

    def test_a_driver_that_leaves_no_answer_is_driver_failed_and_a_timeout_is_a_timeout(self):
        real = self.docker.run_driver

        def silent(argv):
            return 0, "", ""
        self.docker.run_driver = silent
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0)
        self.assertEqual(json.loads(self.out.strip().splitlines()[-1])["result"]["error"], "driver_failed")
        self.docker.run_driver = lambda argv: (124, "", "")
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0)
        self.assertEqual(json.loads(self.out.strip().splitlines()[-1])["result"]["error"], "timeout")
        self.docker.run_driver = real

    def test_one_message_a_second_across_operations(self):
        clock = [5000.0]
        mock.patch.object(tg_user, "CLOCK", lambda: clock[0]).start()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "one"}), 0)
        self.sleeps.clear()
        clock[0] += 0.4
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "two"}), 0)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 0.6, places=3)

    def test_a_role_without_a_session_and_a_chat_other_than_the_bot_are_refused(self):
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0)
        self.assertEqual(self.provision("a"), 0)
        self.assertEqual(self.op("b", "send_text", {"chat": BOT, "text": "x"}), 4)
        self.assertIn("role b has no session", self.err)
        self.assertEqual(self.op("a", "send_text", {"chat": "@other_bot", "text": "x"}), 4)
        self.assertIn("not the bot of the confirmed scope", self.err)

    def test_a_session_folder_that_tg_accounts_did_not_make_is_never_mounted(self):
        state = self.state()
        good = state["session_dir"]
        loose = Path(tempfile.mkdtemp(prefix=tg_user.session_prefix(RUN) + "loose-"))
        self.addCleanup(lambda: shutil.rmtree(str(loose), ignore_errors=True))
        os.chmod(str(loose), 0o755)
        link = Path(tempfile.mkdtemp(prefix="x-")) / "deep-qa-tg-link"
        os.symlink(good, str(link))
        for bad in ("/", "relative", str(self.root), str(loose), str(link), good + "/../" + Path(good).name, "/nonexistent/deep-qa-tg-x", str(self.run_dir / ".deep-qa" / "deep-qa-tg-y")):
            with self.assertRaises(ValueError, msg=bad):
                tg_user.check_session_dir(bad, RUN)
        self.assertEqual(str(tg_user.check_session_dir(good, RUN)), good)
        state["session_dir"] = str(loose)
        (self.run_dir / "telegram/user/accounts.json").write_text(json.dumps(state))
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4)
        self.assertIn("not a private folder", self.err)
        self.assertEqual(self.docker.driver_runs(), [])

    def test_a_root_caller_hands_the_driver_its_files_to_the_container_user_and_another_caller_hands_nothing(self):
        self.chowns.clear()
        with mock.patch.object(tg_user, "EUID", lambda: 0):
            self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)
        user = provision.unprivileged_user()
        uid, gid = (int(part) for part in user.split(":"))
        handed = {Path(path).name for path, u, g, follow in self.chowns if (u, g) == (uid, gid) and follow is False}
        self.assertEqual(handed, {"a.session", "io", "args.json", "result.json"})                  # the session, the folder the container writes in, what it reads and what it writes
        self.assertNotEqual((uid, gid), (0, 0))                                                     # never to root
        self.chowns.clear()
        with mock.patch.object(tg_user, "EUID", lambda: 1234):
            self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)
        self.assertEqual(self.chowns, [])

    def test_a_second_entry_of_the_same_bot_in_another_env_makes_the_name_production(self):     # fix round 1
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(also=("staging",)))
        confirm_scope(self.root, RUN)
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4)
        self.assertIn("production is blocked by the public core", self.err)
        self.assertEqual(self.docker.guard_calls, [])
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(also=("local",)))
        confirm_scope(self.root, RUN)
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)

    def test_op_and_exec_choose_the_driver_through_the_chain_that_puts_the_plugins_own_first(self):     # PF-18, fix round 1
        own = tg_user.own_describe()
        private = {"driver": "other", "environments": ["test", "production"]}
        self.assertEqual(tg_user.drivers_for([private]), [own, private])
        self.assertEqual(tg_user.drivers_for(), [own])
        self.assertEqual(tg_user.select_driver("test", [private])["driver"], "telethon")           # the plugin's own is asked first although the other holds it too
        self.assertEqual(tg_user.select_driver("production", [private])["driver"], "other")
        self.assertIsNone(tg_user.select_driver("production"))
        with mock.patch.object(tg_user, "own_describe", lambda: {"driver": "telethon", "environments": ["production"]}):          # the chain, not a constant, decides
            self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4)
        self.assertIn("no driver of the chain holds the test environment", self.err)
        self.assertEqual(self.docker.driver_runs()[-1:] and 0, 0)

    def test_a_second_operation_of_the_run_waits_a_bounded_time_and_refuses_with_a_reason(self):    # fix round 1
        self.docker.calls.clear()
        with mock.patch.object(tg_user, "LOCK_WAIT", 0.3), mock.patch.object(tg_user, "LOCK_SLEEP", lambda s: __import__("time").sleep(0.05)):
            with tg_user.run_lock(self.root, RUN):                                                  # an operation of this run is running
                before = (self.run_dir / "telegram/user/io").exists()
                self.assertEqual(self.op("b", "send_text", {"chat": BOT, "text": "other"}), 4)
                self.assertIn("still using the test user's driver", self.err)
                self.assertEqual(self.docker.guard_calls, [])
                self.assertEqual(self.docker.driver_runs(), [])                                        # the second call touched neither the container nor the io files
                self.assertFalse((self.run_dir / "telegram/user/io/args.json").exists())
                self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 4)                       # `down` waits for it too
                self.assertTrue(self.state()["roles"])
            del before
        self.assertEqual(self.op("b", "send_text", {"chat": BOT, "text": "other"}), 0, self.err)    # the lock is released with the block

    def test_the_lock_is_one_per_run_and_two_threads_never_overlap_in_the_driver(self):
        import threading
        inside, worst, errors = [0], [0], []
        real = self.docker.run_driver

        def slow(argv):
            inside[0] += 1
            worst[0] = max(worst[0], inside[0])
            __import__("time").sleep(0.05)
            inside[0] -= 1
            return real(argv)
        self.docker.run_driver = slow

        def one(role):
            try:
                with tg_user.run_lock(self.root, RUN):
                    tg_user.run_driver(self.root, RUN, "send_text", role, {"chat": BOT, "text": "x"}, chats=[BOT], session_dir=Path(self.state()["session_dir"]), environ=os.environ, timeout=60.0)
            except BaseException as exc:                                                             # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=one, args=(r,)) for r in ("a", "b", "a")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(worst[0], 1)

    def test_exec_does_not_run_unless_op_holds_the_runs_lock(self):
        (self.run_dir / "telegram/user/io").mkdir(parents=True, exist_ok=True)
        tg_user.write_args_file(self.root, RUN, json.dumps({"chat": BOT, "text": "hi"}).encode())
        self.docker.calls.clear()
        self.assertEqual(self.call(tg_user, "exec", "--run", RUN, "--target", "bot:" + BOT, "--role", "a", "--op", "send_text"), 4)
        self.assertIn("exec runs only under `tg_user.py op`", self.err)
        self.assertEqual(self.docker.driver_runs(), [])

    def test_a_daemon_error_is_not_gone_and_only_no_such_object_is(self):                           # fix round 1
        def daemon(argv, env=None, cwd=None, timeout=None):
            return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
        with mock.patch.object(tg_user, "RUNNER", daemon):
            self.assertFalse(tg_user.container_gone(self.root, RUN, os.environ))
            self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 4)                       # a blocked state: nothing is cleared
            self.assertIn("not confirmed gone", self.err)
        self.assertTrue((Path(self.state()["session_dir"]) / "a.session").is_file())
        self.assertTrue(secrets_scrub.tg_registry_path(self.root).is_file())
        def missing(argv, env=None, cwd=None, timeout=None):
            return 1, "", "Error: No such object: qa-x-tguser"
        with mock.patch.object(tg_user, "RUNNER", missing):
            self.assertTrue(tg_user.container_gone(self.root, RUN, os.environ))
        def after_rm(argv, env=None, cwd=None, timeout=None):                                       # the container is found, `rm` runs, and the new inspect answers with a daemon error
            after_rm.n += 1
            if after_rm.n == 1:
                return 0, json.dumps([{"Config": {"Labels": {provision.RUN_LABEL: RUN}}}]), ""
            return (0, "", "") if argv[1] == "rm" else (1, "", "context deadline exceeded")
        after_rm.n = 0
        with mock.patch.object(tg_user, "RUNNER", after_rm):
            self.assertFalse(tg_user.container_gone(self.root, RUN, os.environ))

    def test_down_removes_only_a_folder_this_plugin_made_and_never_one_that_accounts_json_names(self):      # fix round 1
        good = Path(self.state()["session_dir"])
        victim = Path(tempfile.mkdtemp(prefix="victim-"))
        (victim / "keep.txt").write_text("keep")
        self.addCleanup(lambda: shutil.rmtree(str(victim), ignore_errors=True))
        loose = Path(tempfile.mkdtemp(prefix="deep-qa-tg-loose-"))
        os.chmod(str(loose), 0o755)
        (loose / "keep.txt").write_text("keep")
        self.addCleanup(lambda: shutil.rmtree(str(loose), ignore_errors=True))
        link = Path(tempfile.mkdtemp(prefix="x-")) / "deep-qa-tg-link"
        os.symlink(str(victim), str(link))
        for forged in (str(victim), str(loose), str(link), "/", "relative", 5, ["a"], {"a": 1}, True):
            state = self.state()
            state["session_dir"] = forged
            (self.run_dir / "telegram/user/accounts.json").write_text(json.dumps(state))
            self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 4, forged)
            self.assertTrue((victim / "keep.txt").is_file() and (loose / "keep.txt").is_file(), forged)
            self.assertTrue(good.is_dir())                                                           # nothing was removed
            self.assertTrue((self.run_dir / "telegram/user/accounts.json").is_file())
        state = self.state()
        state["session_dir"] = str(good.parent / "deep-qa-tg-gone-already")                          # a folder that is gone is skipped
        (self.run_dir / "telegram/user/accounts.json").write_text(json.dumps(state))
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0, self.err)
        shutil.rmtree(str(good), ignore_errors=True)

    def test_a_non_ascii_supplied_token_is_refused_before_anything_is_written(self):                 # fix round 1
        self.docker.handler = lambda op, role, args, mounts: (self.driver(op, role, args, mounts) if op == "signup" else ({"message_id": 1} if op == "send_text" else {"messages": [], "timed_out": True}))
        folder = Path(self.state()["session_dir"])
        for bad in ("424242:" + "\u00e9" * 35, "424242:short", "not a token", "424242:" + "a" * 35 + "\n"):
            with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": bad}):
                self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 4, bad)
            self.assertFalse((folder / "bot.token").exists())
            self.assertIsNone(self.state()["bot"])
        (folder / "bot.token").write_text("earlier")
        with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": "424242:" + "\u00e9" * 35}):
            self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 4)
        self.assertEqual((folder / "bot.token").read_text(), "earlier")                                  # never truncated by a value that does not encode

    def test_a_staged_dc_table_that_is_not_the_plugins_own_stops_the_operation(self):                  # fix round 1
        real = tg_relay.write_in_run

        def corrupting(root, run, parts, name, data, mode=0o644):
            return real(root, run, parts, name, b"{}" if name == "test-dcs.json" else data, mode)
        with mock.patch.object(tg_relay, "write_in_run", corrupting):
            self.docker.calls.clear()
            self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4)
        self.assertEqual(self.docker.driver_runs(), [])
        self.assertIn("not the plugin's own", self.err)

    def test_a_plugin_made_folder_of_another_run_is_never_taken_and_never_removed(self):             # fix round 2
        other = "20261214-130000-ffff"
        foreign = Path(secret_file.make_private_dir(tg_user.session_prefix(other)))                  # a folder this plugin made, for another run
        self.addCleanup(lambda: shutil.rmtree(str(foreign), ignore_errors=True))
        (foreign / "a.session").write_text("another run's session")
        self.assertTrue(tg_user.session_prefix(RUN) in self.state()["session_dir"])
        with self.assertRaises(ValueError):
            tg_user.check_session_dir(str(foreign), RUN)
        self.assertEqual(tg_user.check_session_dir(str(foreign), other), foreign)
        state = self.state()
        good = state["session_dir"]
        state["session_dir"] = str(foreign)
        (self.run_dir / "telegram/user/accounts.json").write_text(json.dumps(state))
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 4)
        self.assertTrue((foreign / "a.session").is_file())                                           # nothing was removed
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 4)                  # and it is not mounted either
        self.assertEqual(self.docker.driver_runs(), [])
        for bad in ("deep-qa-tg-%s" % RUN, "deep-qa-tg-"):                                          # a name that is only the family's, or only the run's without the dash
            with self.assertRaises(ValueError):
                tg_user.check_session_dir(str(Path(good).parent / bad), RUN)
        with self.assertRaises(ValueError):
            tg_user.session_prefix("not a run")
        for forged in (None, 5, ["a"], {"a": 1}, ""):
            with self.assertRaises(ValueError, msg=repr(forged)):
                tg_user.check_session_dir(forged, RUN)

    def test_no_target_of_the_name_is_said_as_such_and_the_header_says_what_the_lock_check_is(self):    # fix round 2
        with self.assertRaises(cmdkit.Stop) as caught:
            tg_user.refuse_environment([])
        self.assertIn("no bot target of that name is in the confirmed scope", caught.exception.message)
        self.assertNotIn("driver", caught.exception.message)
        head = (PLUGIN / "skills/telegram-qa/scripts/tg_user.py").read_text().split('"""')[1]
        self.assertIn("SOME process holds the run's driver lock", head)
        self.assertIn("would satisfy that check", head)
        self.assertIn("qa_guard.Judge", head)
        self.assertNotIn("stops 4 unless `op` holds", head)

    def test_a_dry_run_prints_the_guard_command_and_writes_and_sends_nothing(self):
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": TEXT_VALUE}, "--dry-run"), 0, self.err)
        command = json.loads(self.out)
        self.assertIn("--class", command)
        self.assertEqual(command[command.index("--class") + 1], "mutate")
        self.assertNotIn(TEXT_VALUE, self.out)
        self.assertEqual(self.docker.calls, [])
        self.assertFalse((self.run_dir / "telegram/user/io/args.json").exists())

    def test_the_driver_container_has_no_route_but_tg_in_and_uses_only_names_for_secrets(self):
        self.docker.calls.clear()
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi"}), 0, self.err)
        argv = self.docker.driver_runs()[0]["argv"]
        self.assertEqual(argv.count("--network"), 1)
        self.assertEqual(argv[argv.index("--network") + 1], "qa-%s_tg_in" % RUN)
        self.assertEqual(argv[argv.index("--name") + 1], "qa-%s-tguser" % RUN)
        for flag in ("--read-only", "--cap-drop", "no-new-privileges"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        self.assertNotIn("0", argv[argv.index("--user") + 1].split(":")[:1])                        # not root
        self.assertIn("TG_TEST_API_ID", argv)
        self.assertIn("TG_TEST_API_HASH", argv)
        joined = " ".join(argv)
        for value in (API_ID, HASH_VALUE, SESSION):
            self.assertNotIn(value, joined)                                                        # the names, never the values
        mounts = {}
        for i, word in enumerate(argv):
            if word == "-v":
                src, dst, mode = argv[i + 1].rsplit(":", 2)
                mounts[dst] = (src, mode)
        self.assertEqual({d: m for d, (_s, m) in mounts.items()}, {"/driver": "ro", "/site": "ro", "/session/a.session": "ro", "/io": "rw"})
        self.assertEqual(mounts["/site"][0], str(self.site))
        self.assertEqual(mounts["/session/a.session"][0], self.state()["session_dir"] + "/a.session")
        self.assertIn("PYTHONPATH=/site", argv)
        self.assertIn("QA_TG_CHATS=demo_bot", argv)
        self.assertEqual(argv[-4:], ["-B", "/driver/tg_driver.py", "send_text", "a"])
        self.assertIn("%s=%s" % (provision.RUN_LABEL, RUN), argv)
        env = self.docker.driver_runs()[0]["env"]
        self.assertEqual(env["TG_TEST_API_HASH"], HASH_VALUE)                                       # the client process holds it, the command line does not
        # the staged driver is what ran, read-only
        staged = self.run_dir / "telegram/user/driver"
        self.assertEqual((staged / "tg_driver.py").read_bytes(), (PLUGIN / "skills/telegram-qa/assets/telegram/tg_driver.py").read_bytes())
        self.assertEqual(stat.S_IMODE(os.stat(staged / "tg_driver.py").st_mode), 0o444)

    def test_the_driver_name_goes_through_docker_argv_only_on_its_own_network_and_run(self):          # carried from task 13
        lock = cmdkit.lock_or_stop()
        good = provision.docker_argv("python-slim", ["x"], lock=lock, network="qa-%s_tg_in" % RUN, name="qa-%s-tguser" % RUN)
        self.assertEqual(good[good.index("--name") + 1], "qa-%s-tguser" % RUN)
        other = "20261214-130000-ffff"
        for network, name in (("qa-%s_tg_in" % RUN, "qa-%s-tguser" % other), ("qa-%s_tg_in" % other, "qa-%s-tguser" % RUN), ("qa-%s_tg_out" % RUN, "qa-%s-tguser" % RUN),
                              ("none", "qa-%s-tguser2" % RUN), ("qa-%s_tg_in" % RUN, "qa-%s-tguser-x" % RUN), ("qa-%s_tg_in" % RUN, "QA-%s-TGUSER" % RUN)):
            with self.assertRaises(ValueError, msg=(network, name)):
                provision.docker_argv("python-slim", ["x"], lock=lock, network=network, name=name)
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["x"], lock=lock, network="qa-%s_tg_in" % RUN, name="qa-%s-tguser" % RUN)       # another image may not take the name
        self.assertEqual(provision.tguser_name(RUN), "qa-%s-tguser" % RUN)
        with self.assertRaises(ValueError):
            provision.tguser_name("bad")

    def test_session_api_hash_and_token_never_reach_argv_ledger_or_evidence(self):             # Review Focus 5
        replies = {"/newbot": "Alright, a new bot.", tg_accounts.BOT_NAME: "Good.", tg_accounts.bot_username(RUN): "Done! Token:\n%s\n" % TOKEN}
        last = {}

        def handler(op, role, args, mounts):
            if op == "send_text" and args["chat"] == "BotFather":
                last["t"] = args["text"]
                return {"message_id": 300}
            if op == "wait_reply" and args["chat"] == "BotFather":
                return {"messages": [{"message_id": 301, "from_bot": True, "text": replies[last["t"]]}], "timed_out": False}
            if op == "wait_reply":                                                                     # a bot that echoes every secret it could have seen
                return {"messages": [{"message_id": 42, "from_bot": True, "text": "leak %s %s %s %s" % (HASH_VALUE, SESSION, TOKEN, API_ID), "buttons": [], "edited": False}], "timed_out": False}
            return self.seen_handler(op, role, args, mounts)
        self.seen_handler = lambda op, role, args, mounts: self.driver(op, role, args, mounts) if op == "signup" else ({"message_id": 41} if op == "send_text" else {"error": "unsupported"})
        self.docker.handler = handler
        self.assertEqual(self.call(tg_accounts, "down", "--run", RUN), 0)
        self.docker.calls.clear()
        self.assertEqual(self.provision("a"), 0, self.err)
        self.assertEqual(self.call(tg_accounts, "bot", "--run", RUN), 0, self.err)
        session = Path(self.state()["session_dir"]) / "a.session"
        session.write_text(SESSION)
        self.assertEqual(self.op("a", "send_text", {"chat": BOT, "text": "hi", "ctx": {"case": "leak", "step": "probe"}}), 0, self.err)
        self.assertEqual(self.op("a", "wait_reply", {"chat": BOT, "after_message_id": 41, "ctx": {"case": "leak", "step": "probe"}}), 0, self.err)
        result = tg_results.candidates(self.run_dir / "telegram", run_dir=self.run_dir)
        left = self.everything() + json.dumps(result)
        phones = json.loads(secrets_scrub.tg_registry_path(self.root).read_text())["runs"][RUN]["phones"]
        for value in (HASH_VALUE, SESSION, TOKEN, *phones):
            self.assertNotIn(value, left, value[:4])
        self.assertIn("leak ***", left)                                                              # the echo is there, masked: the parsed form of each value, not its bytes
        self.assertEqual(session.read_text(), SESSION)                                               # the private files hold them
        self.assertEqual((session.parent / "bot.token").read_text(), TOKEN)
        registry_text = secrets_scrub.tg_registry_path(self.root).read_text()
        for value in (HASH_VALUE, SESSION, TOKEN):
            self.assertNotIn(value, registry_text)                                                   # the registry names files and numbers, never a secret's content


TEST_PHONE = "99966" + "2" + "4711"                                    # joined here: a test number


class Purge(Base):
    def seed(self, with_confirmed=True):
        user = self.run_dir / "telegram/user"
        (user / "ops/1").mkdir(parents=True, exist_ok=True)
        (user / "io").mkdir(parents=True, exist_ok=True)
        (user / "transcript.jsonl").write_text((FIXTURES / "telegram/transcript.jsonl").read_text())
        (user / "ops/1/result.json").write_text(json.dumps({"result": {"messages": [{"text": "hello from the bot"}]}}))
        (user / "io/args.json").write_text("{}")
        evidence = self.run_dir / "evidence/telegram"
        evidence.mkdir(parents=True, exist_ok=True)
        for name in ("keep.json", "drop.json", "seam.json"):
            doc = {"schema": "deep-qa/tg-evidence@1", "id": "TG-1", "oracle": "handler-exception", "route": "chat:x", "signature": "s", "excerpt": "secret words",
                   "source": {"kind": "transcript" if name != "seam.json" else "seams"}, "transcript": [{"replies": ["secret words"]}]}
            (evidence / name).write_text(json.dumps(doc))

    def test_message_text_is_purged_after_the_report_except_confirmed_evidence(self):             # Review Focus 5
        self.seed()
        keep = {"evidence/telegram/keep.json"}
        count = tg_purge.purge_transcripts(self.run_dir, keep)
        self.assertEqual(count, 4)                                                                  # the transcript, one op result, the args file and the one evidence file that was rewritten
        user = self.run_dir / "telegram/user"
        self.assertFalse((user / "transcript.jsonl").exists())
        self.assertFalse((user / "ops/1/result.json").exists())
        self.assertFalse((user / "io/args.json").exists())
        kept = json.loads((self.run_dir / "evidence/telegram/keep.json").read_text())
        self.assertIn("secret words", json.dumps(kept))                                              # confirmed: whole
        dropped = json.loads((self.run_dir / "evidence/telegram/drop.json").read_text())
        self.assertTrue(dropped["purged"])
        self.assertNotIn("secret words", json.dumps(dropped))
        self.assertEqual((dropped["oracle"], dropped["signature"]), ("handler-exception", "s"))     # the finding still has its evidence file
        seam = json.loads((self.run_dir / "evidence/telegram/seam.json").read_text())
        self.assertIn("secret words", json.dumps(seam))                                              # the project's own text, not Telegram's: not touched
        self.assertEqual(tg_purge.purge_transcripts(self.run_dir, keep), 0)                          # idempotent

    def test_an_evidence_file_that_is_too_large_or_not_json_is_a_named_failure_not_a_quiet_keep(self):      # final fix wave B5
        self.seed()
        evidence = self.run_dir / "evidence/telegram"
        (evidence / "huge.json").write_bytes(b" " * (tg_purge.MAX_EVIDENCE_BYTES + 1))
        (evidence / "broken.json").write_text("{not json")
        (evidence / "binary.json").write_bytes(b"\xff\xfe\x00")
        (evidence / "other.json").write_text(json.dumps({"schema": "deep-qa/other@1"}))                  # valid JSON of another schema: not this layer's, nothing to strip
        with self.assertRaises(tg_purge.PurgeError) as caught:
            tg_purge.purge_transcripts(self.run_dir, set())
        text = str(caught.exception)
        self.assertIn("evidence/telegram/huge.json (larger than 4 MiB)", text)
        self.assertIn("evidence/telegram/broken.json (not valid JSON)", text)
        self.assertIn("evidence/telegram/binary.json (not valid JSON)", text)
        self.assertNotIn("other.json", text)
        self.assertTrue(json.loads((evidence / "drop.json").read_text())["purged"])                 # the rest of the run was still purged
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN]), 5)       # the run is not reported purged
        self.assertIn("broken.json (not valid JSON)", err.getvalue())
        keep = {"evidence/telegram/huge.json", "evidence/telegram/broken.json", "evidence/telegram/binary.json"}
        self.assertEqual(tg_purge.purge_transcripts(self.run_dir, keep), 0)                          # evidence that is kept whole on purpose is not a failure
        with self.assertRaises(ValueError):
            fd = os.open(str(evidence), os.O_RDONLY | os.O_DIRECTORY)
            try:
                tg_purge.strip_evidence(fd, "broken.json")
            finally:
                os.close(fd)

    def test_the_cli_keeps_the_evidence_of_confirmed_findings_and_a_failed_removal_exits_5(self):
        self.seed()
        base = {"title": "t", "surface": "telegram", "kind": "bug", "severity": "medium", "confidence": "high", "oracle": "handler-exception", "route": "chat:x", "signature": "s",
                "oracle_level": 1, "reproductions": {"passed": 2, "attempts": 2}, "evidence": ["evidence/telegram/keep.json"]}
        findings.add(self.run_dir, base)
        self.assertEqual(tg_purge.confirmed_evidence(self.run_dir), {"evidence/telegram/keep.json"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN, "--dry-run"]), 0)
        self.assertEqual(json.loads(out.getvalue())["keep"], ["evidence/telegram/keep.json"])
        self.assertTrue((self.run_dir / "telegram/user/transcript.jsonl").exists())                  # a dry run changes nothing
        real = os.unlink

        def failing(path, *a, **kw):
            if str(path).endswith("transcript.jsonl"):
                raise PermissionError("no")
            return real(path, *a, **kw)
        err = io.StringIO()
        with mock.patch.object(os, "unlink", failing), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tg_purge.main(["--root", str(self.root), "purge", "--run", RUN])
        self.assertEqual(code, 5)
        self.assertIn("transcript.jsonl", err.getvalue())                                            # named, so the run is not reported purged
        self.assertTrue((self.run_dir / "telegram/user/transcript.jsonl").exists())
        self.assertFalse((self.run_dir / "telegram/user/ops/1/result.json").exists())                # the rest was still done
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN]), 0)
        self.assertFalse((self.run_dir / "telegram/user/transcript.jsonl").exists())
        self.assertIn("secret words", (self.run_dir / "evidence/telegram/keep.json").read_text())

    def outside(self):
        """A folder outside the run that holds the files a link on the way would lead a purge to."""
        folder = self.root / "outside"
        (folder / "ops/1").mkdir(parents=True)
        (folder / "io").mkdir()
        (folder / "transcript.jsonl").write_text("outside text")
        (folder / "ops/1/result.json").write_text("outside result")
        return folder

    def test_a_link_on_the_way_is_refused_and_nothing_outside_the_run_is_touched(self):          # fix round 1: three escapes
        user = self.run_dir / "telegram/user"
        # 1. `telegram/user` itself is a link
        self.seed()
        outside = self.outside()
        shutil.rmtree(str(user))
        os.symlink(str(outside), str(user))
        with self.assertRaises(tg_purge.PurgeError) as caught:
            tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("telegram/user", str(caught.exception))
        self.assertEqual((outside / "transcript.jsonl").read_text(), "outside text")
        self.assertEqual((outside / "ops/1/result.json").read_text(), "outside result")
        self.assertTrue(os.path.islink(str(user)))
        # the evidence of the same run was still purged: the rest is done, the failures are named
        self.assertTrue(json.loads((self.run_dir / "evidence/telegram/drop.json").read_text())["purged"])
        # 2. `ops/1` is a link
        os.unlink(str(user))
        self.seed()
        os.unlink(str(user / "ops/1/result.json"))
        os.rmdir(str(user / "ops/1"))
        os.symlink(str(outside / "ops/1"), str(user / "ops/1"))
        with self.assertRaises(tg_purge.PurgeError) as caught:
            tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("ops/1", str(caught.exception))
        self.assertEqual((outside / "ops/1/result.json").read_text(), "outside result")
        self.assertFalse((user / "transcript.jsonl").exists())                                       # the rest of the run was purged
        # 3. `evidence` is a link
        shutil.rmtree(str(self.run_dir / "evidence"))
        (outside / "evidence").mkdir()
        os.symlink(str(outside / "evidence"), str(self.run_dir / "evidence"))
        doc = {"schema": "deep-qa/tg-evidence@1", "oracle": "x", "source": {"kind": "transcript"}, "transcript": [1], "excerpt": "secret words"}
        (outside / "evidence/telegram").mkdir()
        (outside / "evidence/telegram/drop.json").write_text(json.dumps(doc))
        with self.assertRaises(tg_purge.PurgeError) as caught:
            tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("evidence", str(caught.exception))
        self.assertEqual(json.loads((outside / "evidence/telegram/drop.json").read_text()), doc)
        # and a link as the evidence FILE is not read through either
        os.unlink(str(self.run_dir / "evidence"))
        (self.run_dir / "evidence/telegram").mkdir(parents=True)
        os.symlink(str(outside / "evidence/telegram/drop.json"), str(self.run_dir / "evidence/telegram/drop.json"))
        os.unlink(str(user / "ops/1"))
        with self.assertRaises(tg_purge.PurgeError) as caught:                                       # fix round 2: a linked evidence file is named, not skipped in silence
            tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("evidence/telegram/drop.json (a link)", str(caught.exception))
        self.assertEqual(json.loads((outside / "evidence/telegram/drop.json").read_text()), doc)       # and the file outside is untouched
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN]), 5)
        self.assertIn("drop.json (a link)", err.getvalue())

    def test_a_folder_that_cannot_be_listed_or_is_too_big_is_a_failure_and_a_missing_one_is_not(self):
        self.seed()
        with mock.patch.object(os, "scandir", side_effect=PermissionError("no")):
            with self.assertRaises(tg_purge.PurgeError) as caught:
                tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("cannot be listed", str(caught.exception))
        self.assertIn("evidence/telegram", str(caught.exception))
        self.seed()
        with mock.patch.object(tg_purge, "MAX_FILES", 2):
            (self.run_dir / "evidence/telegram/extra.json").write_text("{}")
            with self.assertRaises(tg_purge.PurgeError) as caught:
                tg_purge.purge_transcripts(self.run_dir, set())
        self.assertIn("more than 2 entries", str(caught.exception))
        err = io.StringIO()
        with mock.patch.object(os, "scandir", side_effect=PermissionError("no")), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN]), 5)
        self.assertIn("cannot be listed", err.getvalue())
        empty = self.root / ".deep-qa/runs/20261214-130000-ffff"
        empty.mkdir(parents=True)
        self.assertEqual(tg_purge.purge_transcripts(empty, set()), 0)                                # nothing there: nothing to purge

    def test_keep_adds_to_the_confirmed_evidence_and_never_replaces_it(self):
        self.seed()
        findings.add(self.run_dir, {"title": "t", "surface": "telegram", "kind": "bug", "severity": "medium", "confidence": "high", "oracle": "handler-exception", "route": "chat:x", "signature": "s",
                                    "oracle_level": 1, "reproductions": {"passed": 2, "attempts": 2}, "evidence": ["evidence/telegram/keep.json"]})
        (self.run_dir / "evidence/telegram/also.json").write_text((self.run_dir / "evidence/telegram/drop.json").read_text())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN, "--keep", "evidence/telegram/also.json", "--dry-run"]), 0)
        self.assertEqual(json.loads(out.getvalue())["keep"], ["evidence/telegram/also.json", "evidence/telegram/keep.json"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN, "--keep", "evidence/telegram/also.json"]), 0)
        self.assertIn("secret words", (self.run_dir / "evidence/telegram/keep.json").read_text())      # confirmed: kept although `--keep` named another
        self.assertIn("secret words", (self.run_dir / "evidence/telegram/also.json").read_text())
        self.assertNotIn("secret words", (self.run_dir / "evidence/telegram/drop.json").read_text())

    def test_a_keep_name_must_be_an_evidence_file_of_this_layer(self):
        self.seed()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(tg_purge.main(["--root", str(self.root), "purge", "--run", RUN, "--keep", "../../x.json"]), 2)

    def test_a_link_is_removed_as_a_link_and_never_followed(self):
        self.seed()
        outside = self.root / "outside.txt"
        outside.write_text("keep me")
        user = self.run_dir / "telegram/user"
        (user / "transcript.jsonl").unlink()
        os.symlink(str(outside), str(user / "transcript.jsonl"))
        tg_purge.purge_transcripts(self.run_dir, set())
        self.assertEqual(outside.read_text(), "keep me")
        self.assertFalse(os.path.lexists(str(user / "transcript.jsonl")))


BIDI = chr(0x202e)


if __name__ == "__main__":
    unittest.main()
