"""Plan 5, task 17: `tg_results.py`, the read-only importer of what the Telegram layers left in `runs/<run>/telegram/`.

The folders are written by hand in the shapes the wrappers write (`tg_user.py` transcripts, `tg_cmd.py` seams, `tg_http.py` cases, `tg_rules.py`, `tg_miniapp.py`, the relay's record log). Every test of a
finding states what it is a finding AGAINST: the control that worked, the plain reply, the clean-state repeat."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import time
from unittest import mock

from helpers import *  # noqa: F401,F403
import findings
import importkit
import paths
import secrets_scrub
import tg_purge
import tg_relay
import tg_results

RUN = "20261214-130000-abcd"
FIX = FIXTURES / "telegram"
HASH_VALUE = "hash" + "value" + "-" + "qrstu" + "123"                 # joined here: a planted api_hash that has no token shape
PHONE = "99966" + "2" + "4711"                                          # joined here: a test number
BIDI = chr(0x202e)
ZERO_WIDTH = chr(0x200b)


def message(i, text, bot=True, **extra):
    base = {"message_id": i, "from_bot": bot, "text": text, "buttons": [], "edited": False, "date": "2026-12-14T13:00:00Z", "entities": [], "sha": importkit.sha16(text)}
    base.update(extra)
    return base


def record(n, role, op, ctx, sent=None, result=None):
    return {"schema": "deep-qa/tg-transcript@1", "n": n, "role": role, "op": op, "bot": "@demo_bot", "ctx": ctx, "sent": sent or {}, "result": result or {}, "t": "2026-12-14T13:00:00Z"}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.tg = self.run_dir / "telegram"
        (self.tg / "user").mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def write(self, relative, document):
        path = self.tg / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
        return path

    def transcript(self, records):
        self.write("user/transcript.jsonl", "".join(json.dumps(r) + "\n" for r in records))

    def fixture_transcript(self):
        return [json.loads(line) for line in (FIX / "transcript.jsonl").read_text().splitlines()]

    def run_candidates(self):
        return tg_results.candidates(self.tg, run_dir=self.run_dir)

    def oracles(self, result):
        return sorted(c["oracle"] for c in result["candidates"])


class Transcript(Base):
    def test_the_fixture_transcript_gives_one_candidate_of_every_transcript_oracle(self):
        self.write("user/transcript.jsonl", (FIX / "transcript.jsonl").read_text())
        result = self.run_candidates()
        self.assertEqual(self.oracles(result), ["callback-idor", "handler-exception", "injection-canary", "no-reply", "start-param-abuse"])
        for item in result["candidates"]:
            self.assertRegex(item["id"], r"^TG-[0-9a-f]{8}$")
            self.assertEqual(item["surface"], "telegram")
            self.assertTrue((self.run_dir / item["evidence"][0]).is_file())
            findings.normalize({k: v for k, v in item.items() if k in findings.FIELDS})      # each is a finding the core accepts as it stands
        self.assertTrue(result["complete"])
        by = {c["oracle"]: c for c in result["candidates"]}
        self.assertEqual(by["no-reply"]["oracle_level"], 2)                                  # level 2: only after a clean-state repeat
        self.assertEqual(by["no-reply"]["confidence"], "low")
        self.assertEqual(by["callback-idor"]["kind"], "security")
        self.assertEqual(by["injection-canary"]["severity"], "high")

    def test_no_signature_holds_message_text(self):
        self.write("user/transcript.jsonl", (FIX / "transcript.jsonl").read_text())
        for item in self.run_candidates()["candidates"]:
            for field in ("signature", "title", "route"):
                for word in ("ZETA-ORDER-7", "Order 7", "Gift unlocked", "Zero", "hello"):
                    self.assertNotIn(word, item[field], (item["oracle"], field))

    def test_a_step_that_stands_twice_is_one_candidate(self):
        records = self.fixture_transcript()
        again = copy.deepcopy(records)
        for r in again:
            r["n"] += 100
        self.transcript(records + again)
        result = self.run_candidates()
        self.assertEqual(len(result["candidates"]), 5)
        self.assertEqual(len({c["id"] for c in result["candidates"]}), 5)

    def test_idor_needs_a_control_that_succeeds(self):
        records = self.fixture_transcript()
        without = [r for r in records if r["n"] != 2]
        self.transcript(without)
        result = self.run_candidates()
        self.assertNotIn("callback-idor", self.oracles(result))                              # no control: no finding
        self.assertFalse(result["complete"])                                                  # and not clean
        self.assertIn("no control that succeeded", json.dumps(result["failed_runs"]))
        failing = copy.deepcopy(records)
        failing[1]["result"] = {"error": "rpc_error", "detail": "x"}                         # a control that errored is no control
        self.transcript(failing)
        result = self.run_candidates()
        self.assertNotIn("callback-idor", self.oracles(result))
        self.assertFalse(result["complete"])
        self.transcript(records)                                                              # the same probe WITH its control is a finding
        self.assertIn("callback-idor", self.oracles(self.run_candidates()))

    def test_a_control_of_another_account_does_not_count_for_the_one_that_probes(self):              # fix round 1
        records = self.fixture_transcript()
        records[1]["role"] = "a"                                                                       # the control was pressed by account A, the probe by account B
        self.transcript(records)
        result = self.run_candidates()
        self.assertNotIn("callback-idor", self.oracles(result))
        self.assertFalse(result["complete"])
        self.assertIn("no control that succeeded for account b", json.dumps(result["failed_runs"]))
        records = self.fixture_transcript()
        records[1]["ctx"]["owner"] = "a"                                                               # a control that names the other account's object is no control on its own
        self.transcript(records)
        self.assertNotIn("callback-idor", self.oracles(self.run_candidates()))

    def test_idor_is_not_a_finding_when_the_reply_does_not_hold_the_owners_marker(self):
        records = self.fixture_transcript()
        records[2]["result"] = {"new_messages": [message(201, "Not found")]}
        self.transcript(records)
        result = self.run_candidates()
        self.assertNotIn("callback-idor", self.oracles(result))
        self.assertTrue(result["complete"])                                                   # a refusal with a working control is a clean case
        records[2]["result"] = {"new_messages": [message(201, "Order 11: ZETA-ORDER-7")]}
        records[1]["result"] = {"new_messages": [message(201, "Order 11: ZETA-ORDER-7")]}     # the control itself holds the marker: it cannot tell the owner's object from the user's
        self.transcript(records)
        self.assertNotIn("callback-idor", self.oracles(self.run_candidates()))

    def test_idor_also_reads_a_changed_object_of_the_owner(self):
        records = self.fixture_transcript()
        records[2]["result"] = {"answer_text": "done"}                                       # nothing revealed...
        records.append(record(20, "a", "read_last", {"case": "idor-1", "step": "recheck", "before_sha": importkit.sha16("Order 7: three items")}, {}, {"messages": [message(301, "Order 7: deleted")]}))
        self.transcript(records)
        result = self.run_candidates()
        self.assertIn("callback-idor", self.oracles(result))                                  # ...but the owner's object is not what it was
        item = [c for c in result["candidates"] if c["oracle"] == "callback-idor"][0]
        self.assertIn("changes", item["signature"])
        records[-1]["result"] = {"messages": [message(301, "Order 7: three items")]}         # unchanged
        self.transcript(records)
        self.assertNotIn("callback-idor", self.oracles(self.run_candidates()))

    def test_a_no_reply_is_a_candidate_only_after_a_clean_state_repeat(self):
        records = self.fixture_transcript()
        self.transcript([r for r in records if r["n"] != 8])                                 # no repeat
        result = self.run_candidates()
        self.assertNotIn("no-reply", self.oracles(result))
        self.assertIn("no clean-state repeat was run", json.dumps(result["other"]))
        again = copy.deepcopy(records)
        again[7]["result"] = {"messages": [message(900, "pong")], "timed_out": False}        # the repeat is answered: flaky
        self.transcript(again)
        result = self.run_candidates()
        self.assertNotIn("no-reply", self.oracles(result))
        self.assertIn("flaky", json.dumps(result["other"]))
        notclean = copy.deepcopy(records)
        notclean[7]["ctx"] = {"case": "silent-1", "step": "probe", "repeat_of": 7}           # a repeat that is not from a clean state is not one
        self.transcript(notclean)
        self.assertNotIn("no-reply", self.oracles(self.run_candidates()))
        self.transcript(records)
        self.assertIn("no-reply", self.oracles(self.run_candidates()))

    def test_a_canary_is_judged_against_its_control_and_never_by_an_error_alone(self):
        records = self.fixture_transcript()
        same = copy.deepcopy(records)
        same[9]["result"] = {"messages": [message(106, "You said 49QAdeadbeef")], "timed_out": False}   # the control gets the same evaluated text: no differential
        self.transcript(same)
        self.assertNotIn("injection-canary", self.oracles(self.run_candidates()))
        echoed = copy.deepcopy(records)
        echoed[11]["result"] = {"messages": [message(108, "You said " + "{" + "{7*7}" + "}QAdeadbeef")], "timed_out": False}   # the literal echo is no evaluation
        self.transcript(echoed)
        self.assertNotIn("injection-canary", self.oracles(self.run_candidates()))
        server_error = copy.deepcopy(records)
        server_error[11]["result"] = {"messages": [message(108, "Internal Server Error 500")], "timed_out": False}
        self.transcript(server_error)
        self.assertNotIn("injection-canary", self.oracles(self.run_candidates()))             # an error status on its own is no finding
        nocontrol = [r for r in records if r["n"] not in (9, 10)]
        self.transcript(nocontrol)
        result = self.run_candidates()
        self.assertNotIn("injection-canary", self.oracles(result))
        self.assertIn("has no control", json.dumps(result["failed_runs"]))

    def test_a_database_error_text_is_a_differential_and_silence_needs_a_repeat(self):
        records = self.fixture_transcript()
        err = copy.deepcopy(records)
        err[10]["ctx"]["canary"] = {"kind": "text", "id": "quote", "expect": "error"}
        err[11]["result"] = {"messages": [message(108, "ERROR: syntax error at or near \"'\"")], "timed_out": False}
        self.transcript(err)
        item = [c for c in self.run_candidates()["candidates"] if c["oracle"] == "injection-canary"][0]
        self.assertEqual(item["severity"], "medium")
        silent = copy.deepcopy(records)
        silent[10]["ctx"]["canary"] = {"kind": "text", "id": "html", "expect": "silent"}
        silent[11]["result"] = {"messages": [], "timed_out": True}
        self.transcript(silent)
        result = self.run_candidates()
        self.assertNotIn("injection-canary", self.oracles(result))
        self.assertIn("not repeated from a clean state", json.dumps(result["other"]))
        silent.append(record(30, "a", "wait_reply", {"case": "can-1", "step": "probe", "repeat_of": 12, "clean_state": True}, {}, {"messages": [], "timed_out": True}))
        self.transcript(silent)
        self.assertIn("injection-canary", self.oracles(self.run_candidates()))

    def test_a_stack_trace_in_a_reply_is_a_handler_exception_and_a_plain_reply_is_not(self):
        records = self.fixture_transcript()
        self.transcript(records)
        found = [c for c in self.run_candidates()["candidates"] if c["oracle"] == "handler-exception"]
        self.assertEqual(len(found), 1)
        self.assertIn("python-traceback", found[0]["signature"])
        records[4]["result"] = {"messages": [message(103, "Sorry, something went wrong. Try again later.")], "timed_out": False}
        self.transcript(records)
        self.assertNotIn("handler-exception", self.oracles(self.run_candidates()))

    def test_start_parameters_a_foreign_id_a_spent_token_and_a_trace(self):
        records = self.fixture_transcript()
        spent_once = copy.deepcopy(records)
        spent_once[15]["result"] = {"messages": [message(112, "This link was already used")], "timed_out": False}
        self.transcript(spent_once)
        self.assertNotIn("start-param-abuse", self.oracles(self.run_candidates()))              # refused the second time: the bot is right
        foreign = [record(40, "b", "open_dialog", {"case": "start-2", "step": "probe", "start_param_kind": "foreign-id", "marker": "REFERRAL-OF-A"}, {"start_param": "736027664"}, {"message_id": 5}),
                   record(41, "b", "wait_reply", {"case": "start-2", "step": "probe"}, {}, {"messages": [message(6, "Welcome back, REFERRAL-OF-A")], "timed_out": False})]
        self.transcript(foreign)
        found = self.run_candidates()["candidates"]
        self.assertEqual([c["oracle"] for c in found], ["start-param-abuse"])
        self.assertEqual(found[0]["severity"], "high")
        crash = [record(50, "a", "open_dialog", {"case": "start-3", "step": "probe", "start_param_kind": "len65"}, {}, {"message_id": 5}),
                 record(51, "a", "wait_reply", {"case": "start-3", "step": "probe"}, {}, {"messages": [message(6, "KeyError: 'x'\nTraceback (most recent call last):")], "timed_out": False})]
        self.transcript(crash)
        self.assertEqual(self.oracles(self.run_candidates()), ["start-param-abuse"])            # judged by its own oracle, not twice

    def test_unreadable_lines_make_the_run_incomplete_never_clean(self):
        text = (FIX / "transcript.jsonl").read_text() + "this is not json\n" + json.dumps({"schema": "other", "n": 99}) + "\n" + json.dumps({"schema": "deep-qa/tg-transcript@1", "n": 100, "role": "z"}) + "\n"
        self.write("user/transcript.jsonl", text)
        result = self.run_candidates()
        self.assertEqual(result["skipped"], 3)
        self.assertFalse(result["complete"])
        self.assertIn("3 lines of the transcript could not be read", json.dumps(result["failed_runs"]))
        self.assertEqual(len(result["candidates"]), 5)                                           # the readable steps still count

    def test_a_transcript_over_its_cap_reports_that_only_its_start_was_read(self):
        with mock.patch.dict(tg_results.LIMITS, {"transcript_bytes": 2000}):
            self.write("user/transcript.jsonl", (FIX / "transcript.jsonl").read_text())
            result = self.run_candidates()
        self.assertFalse(result["complete"])
        self.assertIn("larger than 2000 bytes", json.dumps(result["failed_runs"]))

    def test_a_hand_edited_step_with_a_list_or_a_dict_in_its_bookkeeping_is_an_unreadable_line_and_never_a_crash(self):    # fix round 2
        good = self.fixture_transcript()
        for key, value in (("case", ["x"]), ("case", {"a": 1}), ("step", ["probe"]), ("start_param_kind", ["len65"]), ("start_param_kind", {"a": 1}), ("owner", ["a"]), ("repeat_of", [7]),
                           ("repeat_of", "7"), ("repeat_of", True), ("clean_state", "yes"), ("case", 5)):
            records = copy.deepcopy(good)
            records[7]["ctx"][key] = value                                                           # the clean-state repeat of the silent step
            records.append(record(77, "a", "open_dialog", {key: value}, {}, {"message_id": 1}))
            self.transcript(records)
            result = self.run_candidates()
            self.assertFalse(result["complete"], (key, value))
            self.assertIn("could not be read", json.dumps(result["failed_runs"]), (key, value))
            self.assertGreaterEqual(result["skipped"], 1)
        records = copy.deepcopy(good)
        records[0]["ctx"] = ["not", "a", "dict"]                                                     # a bookkeeping that is no object at all
        self.transcript(records)
        self.assertFalse(self.run_candidates()["complete"])
        self.transcript(good)
        self.assertTrue(self.run_candidates()["complete"])

    def test_an_unreadable_surface_folder_is_a_failed_read_and_not_an_empty_one(self):                # fix round 2
        (self.tg / "http").mkdir()
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("no")):
            result = self.run_candidates()
        self.assertFalse(result["complete"])
        self.assertIn("http cannot be listed", json.dumps(result["failed_runs"]))
        self.assertTrue(self.run_candidates()["complete"])                                          # the same folder, readable and empty

    def test_a_link_is_not_followed(self):
        outside = self.root / "outside.jsonl"
        outside.write_text((FIX / "transcript.jsonl").read_text())
        os.symlink(str(outside), str(self.tg / "user" / "transcript.jsonl"))
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertFalse(result["complete"])


def mega_transcript(groups):
    """`groups` groups of steps that all belong to ONE case (the worst shape for a reader that looks for a step's partner by scanning): a silent probe with its clean-state repeat, a control and a forged
    callback with a recheck, and a spent start token. Each group is 11 records."""
    out, n = [], 0
    for g in range(groups):
        def add(role, op, ctx, result=None, sent=None):
            nonlocal n
            n += 1
            out.append(record(n, role, op, dict(ctx, case="mega"), sent or {}, result or {}))
            return n
        add("a", "send_text", {"step": "probe"}, {"message_id": g})
        wait = add("a", "wait_reply", {"step": "probe"}, {"messages": [], "timed_out": True})
        add("a", "wait_reply", {"step": "probe", "repeat_of": wait, "clean_state": True}, {"messages": [], "timed_out": True})
        add("b", "press_button", {"step": "control"}, {"new_messages": [message(g, "own %d" % g)]})
        add("b", "press_button", {"step": "probe", "owner": "a", "marker": "MARK-%d" % g}, {"new_messages": [message(g, "other MARK-%d" % g)]})
        add("a", "read_last", {"step": "recheck", "before_sha": importkit.sha16("before %d" % g)}, {"messages": [message(g, "after %d" % g)]})
        add("a", "open_dialog", {"step": "control", "start_param_kind": "spent-token", "marker": "Gift"}, {"message_id": g})
        add("a", "wait_reply", {"step": "control"}, {"messages": [message(g, "Gift unlocked")], "timed_out": False})
        add("a", "open_dialog", {"step": "probe", "start_param_kind": "spent-token", "marker": "Gift"}, {"message_id": g})
        add("a", "wait_reply", {"step": "probe"}, {"messages": [message(g, "Gift unlocked")], "timed_out": False})
        add("a", "send_text", {"step": "probe", "canary": {"kind": "text", "id": "curly", "expect": "eval", "evaluated": "49QAx"}}, {"message_id": g})
    return out


class Linear(Base):
    """A reader that looks for a step's partner by scanning the case is quadratic: 20,000 lines of one case took minutes. The case is indexed once, so the time is linear in the lines."""

    def timed(self, groups, masked=False):
        self.transcript(mega_transcript(groups))
        began = time.process_time()
        if masked:
            result = self.run_candidates()
        else:                                                                                           # the masking is linear by itself and costs milliseconds a line: leave it out, so that the case analysis is what is timed
            with mock.patch.object(tg_results.importkit, "mask_parsed", lambda value, scope=None: value):
                result = self.run_candidates()
        return time.process_time() - began, result

    # 250 against 1000 groups: four times the lines, so 4x when linear and 16x when quadratic; the limit of 9x sits between them with room for a machine at load 10, and the floor of 0.2 s keeps a
    # reading of a few milliseconds from deciding (a ratio of 2.6 against 500 groups failed about one run in eight at that load).
    RATIO, FLOOR = 9.0, 0.2

    @classmethod
    def linear_enough(cls, small, large):
        return large <= cls.RATIO * max(small, cls.FLOOR)

    def test_a_transcript_of_one_case_is_read_in_time_linear_in_its_lines(self):
        self.timed(60)                                                                                # warm the lazy parts
        one, first = min((self.timed(250) for _ in range(3)), key=lambda pair: pair[0])               # the best of three: a noisy run is not the reader's time
        two, second = min((self.timed(1000) for _ in range(3)), key=lambda pair: pair[0])
        self.assertGreater(len(first["candidates"]), 0)
        self.assertEqual(self.oracles(first), self.oracles(second))                                  # the same findings at both sizes
        self.assertTrue(self.linear_enough(one, two), "%.3fs at 2750 lines, %.3fs at 11000" % (one, two))

    def test_the_same_limit_fails_for_a_reader_that_scans_the_case_for_every_line(self):
        def quadratic(lines):                                                                         # a stand-in that does what the old reader did: look at every line again for each line
            count = 0
            for _ in range(lines):
                for _ in range(lines):
                    count += 1
            return count
        lines = 500
        while True:                                                                                   # a size at which the small reading takes at least the floor, whatever this machine is
            began = time.process_time()
            quadratic(lines)
            one = time.process_time() - began
            if one >= self.FLOOR * 1.25:
                break
            lines = int(lines * 1.5)
        began = time.process_time()
        quadratic(lines * 4)
        two = time.process_time() - began
        self.assertFalse(self.linear_enough(one, two), (one, two))
        self.assertTrue(self.linear_enough(one, one * 4.2))                                           # and linear time passes with the noise of a loaded machine
        self.assertTrue(self.linear_enough(0.01, 0.05))                                               # a few milliseconds are below the floor: no ratio of them decides

    @slow_only
    def test_the_full_size_transcript_is_read_inside_four_minutes_masking_included(self):          # DEEP_QA_SLOW=1: the 20,000-line cap
        took, result = self.timed(tg_results.LIMITS["transcript_lines"] // 11, masked=True)
        self.assertLess(took, 240.0)
        self.assertTrue(result["candidates"])


class Masking(Base):
    def test_candidates_and_evidence_are_masked_on_the_parsed_form_and_hold_no_planted_value(self):
        env = mock.patch.dict(os.environ, {"TG_TEST_API_HASH": HASH_VALUE})
        env.start()
        self.addCleanup(env.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)
        records = self.fixture_transcript()
        split = HASH_VALUE[:6] + ZERO_WIDTH + HASH_VALUE[6:]                                        # the value, with a hidden character in it
        records[4]["result"]["messages"][0]["text"] += "\nkey %s and %s and %s end" % (HASH_VALUE, split, PHONE) + BIDI + "\x1b]52;c;ZGVtbw==\x07"
        records[2]["result"]["new_messages"][0]["text"] += " %s" % HASH_VALUE
        (self.root / ".deep-qa/cache").mkdir(parents=True, exist_ok=True)
        (self.root / ".deep-qa/cache/tg-secrets.json").write_text(json.dumps({"schema": "deep-qa/tg-secrets@1", "runs": {RUN: {"phones": [PHONE], "files": []}}}))
        self.transcript(records)
        result = self.run_candidates()
        left = json.dumps(result) + "".join(p.read_text() for p in (self.run_dir / "evidence/telegram").iterdir())
        for planted in (HASH_VALUE, split, PHONE, "\x1b", BIDI, "ZGVtbw=="):
            self.assertNotIn(planted, left)
        self.assertIn("***", left)

    def test_a_cli_run_with_no_result_exits_5_and_a_run_with_one_exits_0(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.tg)])
        self.assertEqual(code, 5)
        self.assertIn("a run that left no report is not a pass", err.getvalue())
        self.write("user/transcript.jsonl", (FIX / "transcript.jsonl").read_text())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.tg)])
        self.assertEqual(code, 0)
        written = json.loads((self.run_dir / "candidates/telegram-results.json").read_text())
        self.assertEqual(len(written["candidates"]), 5)
        self.assertEqual(json.loads(out.getvalue())["candidates"], 5)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tg_results.main(["--root", str(self.root), "candidates", "--run", RUN, "--dir", str(self.root)]), 2)     # only the run's own folder


def seams_doc(tests, complete=True, delivery_marker=None, klass="bot", status="ok", why="", summary=None):
    tally = {key: sum(1 for t in tests.values() if t.get("outcome") == key) for key in ("pass", "fail", "skip", "error", "missing")}
    return {"schema": "deep-qa/tg-seams@1", "target": "bot:@demo_bot", "framework": "aiogram", "n": 1, "status": status, "why": why, "complete": complete,
            "files": {"test_tg_aio_x.py": {"case": "stars-successful-payment", "class": klass, "sha256": "0" * 64, "passed": False, "tests": tests}},
            "summary": tally if summary is None else summary, "values": {"delivery_marker": delivery_marker}, "notes": []}


def test_row(outcome, oracle, message="assert 2 == 1", contract=False):
    return {"outcome": outcome, "oracle": oracle, "message": message, "contract": contract}


class Seams(Base):
    def test_a_failed_stars_delivery_check_without_a_marker_is_heuristic_and_low(self):
        self.write("seams/1/result.json", seams_doc({"stars-idempotent-charge": test_row("fail", "stars-idempotent-charge", "the second feed delivered"),
                                                      "stars-paysupport": test_row("fail", "stars-paysupport", "no answer"),
                                                      "stars-refund-pair": test_row("pass", "stars-refund-pair", "")}))
        result = self.run_candidates()
        by = {c["oracle"]: c for c in result["candidates"]}
        self.assertEqual(sorted(by), ["stars-idempotent-charge", "stars-paysupport"])
        self.assertEqual(by["stars-idempotent-charge"]["confidence"], "low")
        self.assertIn("heuristic", by["stars-idempotent-charge"]["title"])
        self.assertEqual(by["stars-paysupport"]["confidence"], "medium")                          # not a delivery check
        self.assertNotIn("heuristic", by["stars-paysupport"]["title"])

    def test_with_a_delivery_marker_the_delivery_check_is_exact(self):
        self.write("seams/1/result.json", seams_doc({"stars-idempotent-charge": test_row("fail", "stars-idempotent-charge")}, delivery_marker="Gift sent"))
        result = self.run_candidates()
        item = result["candidates"][0]
        self.assertEqual(item["confidence"], "medium")
        self.assertNotIn("heuristic", item["title"])
        self.assertTrue(result["complete"])                                                         # a consistent document of a run that finished

    def test_a_seam_failure_is_a_bug_with_the_oracle_the_wrapper_named(self):
        doc = seams_doc({"handler-answers": test_row("fail", "tg-seam-failure", "the handler threw")})
        doc["files"]["test_tg_aio_x.py"]["case"] = "handler-smoke"
        self.write("seams/1/result.json", doc)
        item = self.run_candidates()["candidates"][0]
        self.assertEqual((item["oracle"], item["kind"]), ("tg-seam-failure", "bug"))

    def test_a_reference_failure_a_contract_problem_and_an_unknown_oracle_are_no_finding(self):
        self.write("seams/1/result.json", seams_doc({"webhook-secret-enforced": test_row("fail", "tg-seam-failure")}, klass="reference"))
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertIn("pinned framework changed", json.dumps(result["other"]))
        self.write("seams/1/result.json", seams_doc({"handler-answers": test_row("error", "tg-seam-failure", "QA-CONTRACT: no seam", contract=True)}))
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertIn("contract problem", json.dumps(result["other"]))
        self.write("seams/1/result.json", seams_doc({"x": test_row("fail", "made-up-oracle")}))
        self.assertEqual(self.run_candidates()["candidates"], [])

    def test_an_incomplete_run_a_skipped_test_and_a_missing_one_are_never_clean(self):
        self.write("seams/1/result.json", seams_doc({"handler-answers": test_row("skip", "tg-seam-failure"), "x": test_row("missing", "tg-seam-failure")}, complete=False, status="failed",
                                                     why="the runner wrote no JUnit report"))
        result = self.run_candidates()
        self.assertFalse(result["complete"])
        text = json.dumps(result["failed_runs"])
        self.assertIn("the seam run is incomplete", text)
        self.assertIn("is skip", text)
        self.assertIn("is missing", text)

    def test_a_forged_or_inconsistent_seams_file_is_never_read_as_complete(self):                    # fix round 1
        self.write("seams/1/result.json", {"schema": "deep-qa/tg-seams@1", "status": "timeout", "complete": True, "files": {}, "summary": {}, "values": {}})
        result = self.run_candidates()
        self.assertFalse(result["complete"])
        self.assertIn("status is timeout", json.dumps(result["failed_runs"]))
        self.assertIn("holds no test", json.dumps(result["failed_runs"]))
        ok = seams_doc({"handler-answers": test_row("pass", "tg-seam-failure", "")})
        self.write("seams/1/result.json", ok)
        self.assertTrue(self.run_candidates()["complete"])                                         # the same document, consistent, is complete
        unknown = seams_doc({"handler-answers": test_row("passed", "tg-seam-failure", "")}, summary={"pass": 1, "fail": 0, "skip": 0, "error": 0, "missing": 0})
        self.write("seams/1/result.json", unknown)
        result = self.run_candidates()
        self.assertFalse(result["complete"])                                                        # an outcome nobody defined is no pass
        self.assertIn("none of pass, fail, skip, error or missing", json.dumps(result["failed_runs"]))
        nooutcome = seams_doc({"handler-answers": {"oracle": "tg-seam-failure", "message": ""}}, summary={"pass": 1, "fail": 0, "skip": 0, "error": 0, "missing": 0})
        self.write("seams/1/result.json", nooutcome)
        self.assertFalse(self.run_candidates()["complete"])
        lying = seams_doc({"handler-answers": test_row("fail", "tg-seam-failure", "boom")}, summary={"pass": 1, "fail": 0, "skip": 0, "error": 0, "missing": 0})
        self.write("seams/1/result.json", lying)
        result = self.run_candidates()
        self.assertFalse(result["complete"])
        self.assertIn("summary is not the tally", json.dumps(result["failed_runs"]))
        self.assertEqual(self.oracles(result), ["tg-seam-failure"])                                 # the failure it does name is still reported

    def test_a_surface_folder_that_is_a_link_or_a_file_is_a_failed_read_and_an_absent_one_is_not(self):      # fix round 1
        self.assertTrue(self.run_candidates()["complete"])                                          # nothing there: nothing to read
        outside = self.root / "elsewhere"
        outside.mkdir()
        (outside / "1").mkdir()
        (outside / "1/result.json").write_text(json.dumps(http_doc([HTTP_FINDING])))
        for name in ("http", "seams", "rules", "miniapp"):
            link = self.tg / name
            os.symlink(str(outside), str(link))
            result = self.run_candidates()
            self.assertFalse(result["complete"], name)
            self.assertEqual(result["candidates"], [], name)                                         # a link is never followed
            self.assertIn("%s is a link or not a folder" % name, json.dumps(result["failed_runs"]))
            os.unlink(str(link))
            link.write_text("not a folder")
            result = self.run_candidates()
            self.assertFalse(result["complete"], name)
            link.unlink()
        self.assertTrue(self.run_candidates()["complete"])

    def test_a_seams_outcome_that_is_a_list_or_a_dict_is_a_failed_read_and_never_a_crash(self):       # fix round 2
        for outcome in (["pass"], {"a": 1}, 1, None, True, 1.5):
            doc = seams_doc({"handler-answers": test_row("pass", "tg-seam-failure", "")})
            doc["files"]["test_tg_aio_x.py"]["tests"]["handler-answers"]["outcome"] = outcome
            self.write("seams/1/result.json", doc)
            result = self.run_candidates()
            self.assertFalse(result["complete"], outcome)
            self.assertIn("none of pass, fail, skip, error or missing", json.dumps(result["failed_runs"]), outcome)

    def test_a_file_that_is_not_a_seams_document_is_a_failed_read(self):
        self.write("seams/1/result.json", {"schema": "something-else"})
        result = self.run_candidates()
        self.assertEqual((result["skipped"], result["complete"]), (1, False))


def http_doc(findings_list, status="findings", complete=True, case="initdata-forgery", why=""):
    return {"schema": "deep-qa/tg-http@1", "target": "bot:@demo_bot", "url": "http://shop.example.test/", "case": case, "n": 1, "status": status, "complete": complete, "why": why,
            "control": {"label": "control", "status": 200, "verdict": "accepted"}, "baseline": {"label": "no-init-data", "status": 401}, "variants": [{"label": "hash-dropped", "status": 200, "verdict": "accepted"}],
            "findings": findings_list, "notes": []}


HTTP_FINDING = {"oracle": "initdata-forgery-accepted", "confidence": "high", "title": "initData variant hash-dropped is accepted", "route": "POST /api/me", "expected": "a forged initData is rejected (4xx)",
                "actual": "variant hash-dropped answered 200", "signature": "initdata-forgery-accepted hash-dropped", "variants": ["hash-dropped"], "control": "control", "evidence": {"control_status": 200}}


class HttpCases(Base):
    def test_an_accepted_forgery_is_a_security_candidate_with_its_control(self):
        self.write("http/1/result.json", http_doc([HTTP_FINDING]))
        result = self.run_candidates()
        item = result["candidates"][0]
        self.assertEqual((item["oracle"], item["kind"], item["severity"], item["confidence"]), ("initdata-forgery-accepted", "security", "high", "high"))
        evidence = json.loads((self.run_dir / item["evidence"][0]).read_text())
        self.assertEqual(evidence["control"]["verdict"], "accepted")                                # what the finding is against
        self.assertTrue(result["complete"])

    def test_a_case_that_ended_incomplete_still_reports_its_finding_and_its_incompleteness(self):
        self.write("http/1/result.json", http_doc([HTTP_FINDING], status="incomplete", complete=False, why="a request got no answer: the case is incomplete"))
        result = self.run_candidates()
        self.assertEqual(self.oracles(result), ["initdata-forgery-accepted"])                      # the accepted forgery is real
        self.assertFalse(result["complete"])
        self.assertIn("is incomplete", json.dumps(result["failed_runs"]))                           # and the case is not clean
        self.assertTrue(result["candidates"][0]["evidence"])

    def test_pending_log_refused_and_clean_results(self):
        self.write("http/1/result.json", http_doc([], status="pending_log", complete=False, case="webhook-secret", why="recorded.jsonl is incomplete"))
        result = self.run_candidates()
        self.assertEqual((result["candidates"], result["complete"]), ([], False))
        self.write("http/1/result.json", http_doc([], status="clean"))
        result = self.run_candidates()
        self.assertEqual((result["candidates"], result["complete"]), ([], True))

    def test_an_oracle_the_wrapper_does_not_name_is_not_believed(self):
        bad = dict(HTTP_FINDING, oracle="rce-everywhere")
        self.write("http/1/result.json", http_doc([bad]))
        self.assertEqual(self.run_candidates()["candidates"], [])


class Rules(Base):
    def test_a_rule_hit_is_a_static_candidate_with_a_location_and_the_rules_confidence(self):
        doc = {"schema": "deep-qa/tg-rules@1", "n": 1, "source": ".", "complete": True, "problems": [], "rules": [],
               "findings": [{"rule": "R7", "rule_id": "token-literal-py", "oracle": "tg-rule-token", "confidence": "medium", "file": "bot/config.py", "line": 12, "message": "verify: a string literal has the shape of a Telegram bot token"},
                            {"rule": "R2", "rule_id": "initdata-compare-js", "oracle": "not-a-rule", "confidence": "high", "file": "a.js", "line": 3, "message": "x"}]}
        self.write("rules/1/result.json", doc)
        result = self.run_candidates()
        self.assertEqual(self.oracles(result), ["tg-rule-token"])
        item = result["candidates"][0]
        self.assertEqual((item["severity"], item["confidence"], item["location"]), ("high", "medium", {"file": "bot/config.py", "line": 12}))
        doc["complete"], doc["problems"] = False, ["token-literal (exit 2)"]
        self.write("rules/1/result.json", doc)
        self.assertFalse(self.run_candidates()["complete"])


def miniapp_doc(**extra):
    base = {"schema": "deep-qa/tg-miniapp@1", "tool": "tg-miniapp", "flow": "home", "attempt": 1, "mode": "direct-link", "status": "findings", "complete": True,
            "findings": [{"id": "TG-12345678", "surface": "telegram", "route": "GET /api/me", "oracle": "initdata-in-url", "signature": "initdata in a url GET /api/me", "title": "initData is sent in a URL",
                          "kind": "security", "severity": "medium", "oracle_level": 1, "confidence": "low", "expected": "initData is sent in a header", "actual": "found in the query", "steps": ["open the app"],
                          "where": "query", "name": "initData", "method": "GET", "path": "/api/me", "same_origin": True}],
            "manual": [{"oracle": "miniapp-foreign-origin-links", "title": "links to other origins", "origins": [{"origin": "https://other.example.test", "via": "a", "count": 1, "telegram_own": False}]}], "notes": []}
    base.update(extra)
    return base


class MiniApp(Base):
    def test_initdata_in_a_url_is_a_low_confidence_candidate_with_only_the_accepted_fields(self):
        self.write("miniapp/home-1.json", miniapp_doc())
        result = self.run_candidates()
        item = result["candidates"][0]
        self.assertEqual((item["oracle"], item["confidence"], item["kind"]), ("initdata-in-url", "low", "security"))
        for refused in ("where", "name", "method", "path", "same_origin"):
            self.assertNotIn(refused, item)
        self.assertTrue(item["evidence"])
        self.assertEqual(item["reproductions"], {"passed": 1, "attempts": 1})
        self.assertIn("links to other origins", json.dumps(result["other"]))                          # a manual item is a note, never a candidate

    def test_an_incomplete_flow_is_reported_and_its_findings_stay(self):
        self.write("miniapp/home-1.json", miniapp_doc(status="incomplete", complete=False))
        result = self.run_candidates()
        self.assertEqual(len(result["candidates"]), 1)
        self.assertFalse(result["complete"])


def recorded_line(method, body, **extra):
    return json.dumps(dict({"t": "2026-12-14T13:00:00Z", "http": "POST", "method": method, "path": "/bot***/test/" + method, "query": "", "content_type": "application/json", "body_bytes": len(body),
                            "body": body, "body_clipped": False}, **extra))


def keyboard(*data):
    return json.dumps({"chat_id": 1, "text": "menu", "reply_markup": {"inline_keyboard": [[{"text": "x", "callback_data": d} for d in data]]}})


class Recorded(Base):
    def log(self, lines, closed=True, records=None):
        text = "\n".join(lines) + "\n"
        if closed:
            text += json.dumps({"end": True, "records": records if records is not None else len(lines), "dropped": 0}, separators=(",", ":")) + "\n"
        self.write("recorded.jsonl", text)

    def test_a_callback_data_over_64_bytes_is_counted_in_bytes_not_characters(self):
        self.log([recorded_line("sendMessage", keyboard("a" * 64)), recorded_line("sendMessage", keyboard("é" * 33))])      # 64 characters; and 33 characters that are 66 bytes
        result = self.run_candidates()
        self.assertEqual(self.oracles(result), ["callback-data-over-64"])
        item = result["candidates"][0]
        self.assertIn("66 bytes", item["title"])
        self.assertTrue(result["complete"])
        self.log([recorded_line("sendMessage", keyboard("a" * 64))])
        self.assertEqual(self.run_candidates()["candidates"], [])                                   # exactly 64 is the limit, not over it

    def test_a_form_encoded_body_and_a_nested_markup_string_are_read_too(self):
        form = "chat_id=1&text=menu&reply_markup=" + json.dumps({"inline_keyboard": [[{"text": "x", "callback_data": "b" * 70}]]}).replace('"', "%22").replace(" ", "+")
        string_markup = json.dumps({"chat_id": 1, "reply_markup": json.dumps({"inline_keyboard": [[{"text": "x", "callback_data": "c" * 90}]]})})
        self.log([recorded_line("sendMessage", form, content_type="application/x-www-form-urlencoded"), recorded_line("editMessageText", string_markup)])
        self.assertEqual(sorted(c["route"] for c in self.run_candidates()["candidates"]), ["bot:editMessageText", "bot:sendMessage"])

    def test_a_violation_from_an_incomplete_log_is_reported_with_the_incompleteness(self):
        self.log([recorded_line("sendMessage", keyboard("a" * 80))], closed=False)
        result = self.run_candidates()
        self.assertEqual(self.oracles(result), ["callback-data-over-64"])
        self.assertFalse(result["complete"])
        self.assertIn("incomplete", json.dumps(result["failed_runs"]))
        self.log([recorded_line("sendMessage", keyboard("a" * 8))], closed=False)                   # a short button in a log that was never closed is not clean either
        result = self.run_candidates()
        self.assertEqual((result["candidates"], result["complete"]), ([], False))

    def test_a_log_that_is_a_link_is_not_read(self):
        outside = self.root / "recorded-outside.jsonl"
        outside.write_text(recorded_line("sendMessage", keyboard("a" * 80)) + "\n")
        os.symlink(str(outside), str(self.tg / "recorded.jsonl"))
        result = self.run_candidates()
        self.assertEqual(result["candidates"], [])
        self.assertFalse(result["complete"])

    def test_hostile_lines_do_not_stop_the_reader(self):
        self.log(["{not json", recorded_line("send Message", keyboard("a" * 80)), json.dumps(["list"]), recorded_line("sendMessage", "just text"), recorded_line("sendMessage", keyboard("a" * 80))])
        self.assertEqual(self.oracles(self.run_candidates()), ["callback-data-over-64"])


class Purge(Base):
    """The importer's evidence of a transcript oracle holds message text; `tg_purge.py` takes it out except for a confirmed finding (the full set of purge tests is in test_tg_user)."""

    def test_the_evidence_of_a_transcript_oracle_holds_the_steps_and_the_purge_takes_them_out(self):
        self.write("user/transcript.jsonl", (FIX / "transcript.jsonl").read_text())
        result = self.run_candidates()
        item = [c for c in result["candidates"] if c["oracle"] == "handler-exception"][0]
        path = self.run_dir / item["evidence"][0]
        before = json.loads(path.read_text())
        self.assertEqual(before["source"]["kind"], "transcript")
        self.assertIn("Traceback", json.dumps(before["transcript"]))
        count = tg_purge.purge_transcripts(self.run_dir, set())
        self.assertGreater(count, 0)
        after = json.loads(path.read_text())
        self.assertTrue(after["purged"])
        self.assertNotIn("transcript", after)
        self.assertNotIn("Traceback", path.read_text())
        self.assertFalse((self.tg / "user" / "transcript.jsonl").exists())
        self.assertEqual(after["oracle"], "handler-exception")                                      # the finding still points at an evidence file


if __name__ == "__main__":
    unittest.main()
