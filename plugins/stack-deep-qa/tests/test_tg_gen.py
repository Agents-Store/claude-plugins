"""Plan 5, task 14: the framework seam tests of a Telegram bot (`tg_gen.py`), their offline run (`tg_cmd.py seams`) and the Stars cases.

No test starts Docker, a bot or Telegram: the generated files are read as text (Python ones are parsed with `ast`, TypeScript ones are checked for the one place each value may stand), and the run goes through the
`RUNNER` seam that answers what the guard command would have run. The command of the run is built by the real `target_run.argv`, read by the real guard reader (`tools.required_class`) and judged by the real
gate (`qa_guard._gate`), never by a fake judge. The JUnit reports under `fixtures/telegram/` are the real output of node:test and pytest, taken from a one-off run of the generated files against the pinned
frameworks (grammY 1.48.0, aiogram 3.34.0) and a small demo bot; their paths are rewritten to `/qa/tests`.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_cmd
import cli_discover
import cmdkit
import provision
import qa_guard
import scope_yaml
import secrets_scrub
import target_run
import tg_cmd
import tg_gen
import tools
from scope import _DRAFT_HEADER
from test_cli_discover import Fake
from test_target_run import fixture_lock

RUN = "20261214-120000-abcd"
FIX = FIXTURES / "telegram"
REFERENCES = PLUGIN / "skills/telegram-qa/references"
FRAMEWORKS = tg_gen.FRAMEWORKS
PYTHON = tuple(f for f in FRAMEWORKS if tg_gen.LANGUAGE[f] == "py")
TYPESCRIPT = tuple(f for f in FRAMEWORKS if tg_gen.LANGUAGE[f] == "ts")
TOKEN_SHAPED = re.compile(r"\d{6,10}:[A-Za-z0-9_-]{35}")
ESC, BEL = chr(27), chr(7)
TWO_BYTE = "\u00e9"


def reference(name):
    return (REFERENCES / name).read_text(encoding="utf-8")


def every_file():
    """`(framework, case, text)` of every generated file with the plugin's own default values."""
    for framework in FRAMEWORKS:
        for case in tg_gen.CASES:
            built = tg_gen.build(framework, case)
            assert built.files and not built.notes, (framework, case, built.notes)
            yield framework, case, next(iter(built.files.values()))


def entropy(text):
    counts = {c: text.count(c) for c in set(text)}
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


_NODE_PROBES = {}


def spawn(argv, *, cwd, env, timeout):
    """`subprocess.run` that cannot leave a child behind: the process starts its own session, and on a timeout the whole group is killed (`os.killpg`), not only the process that was started (node:test runs
    each file in a child). Returns `(code, stdout, stderr)`; subprocess.TimeoutExpired after the kill."""
    import signal
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)                  # whatever the child left in the group
    return process.returncode, out, err


def node_probe():
    """`(path, version, reason)` of the `node` first on PATH, probed once per PATH and process: `reason` is None when `node probe.ts` runs a one-line TypeScript file and prints its value (node 22.18
    or later; 22.6 to 22.17 need a flag these tests do not pass), else why not, naming the version. It does not run a `node:test` file: the tests that do assert that the report exists. `path` is None when there is no node."""
    key = os.environ.get("PATH", "")
    if key in _NODE_PROBES:
        return _NODE_PROBES[key]
    node = shutil.which("node")
    if node is None:
        found = (None, None, "there is no node on PATH")
    else:
        version, reason = "unknown", None
        with tempfile.TemporaryDirectory() as folder:
            env = {"PATH": key}
            try:
                code, out, _err = spawn([node, "--version"], cwd=folder, env=env, timeout=30)
                version = out.strip() or "unknown"
                (Path(folder) / "probe.ts").write_text("const probe: number = 1;\nconsole.log(probe);\n", encoding="utf-8")
                code, out, _err = spawn([node, "probe.ts"], cwd=folder, env=env, timeout=30)
                if code != 0 or out.strip() != "1":
                    reason = "node %s does not run TypeScript files (node 22.18 or later does)" % version
            except (OSError, subprocess.TimeoutExpired) as exc:
                reason = "node %s could not be probed (%s)" % (version, type(exc).__name__)
        found = (node, version, reason)
    _NODE_PROBES[key] = found
    return found


def require_node(test):
    """The path of a `node` that runs TypeScript, or the test is skipped with the reason (the version is named)."""
    node, _version, reason = node_probe()
    if reason is not None:
        test.skipTest(reason)
    return node


class References(unittest.TestCase):
    def test_the_reference_names_every_exact_framework_option(self):
        text = reference("frameworks.md")
        for exact in ('new Bot(token, { client: { environment: "test", apiRoot } })',
                      "new Telegraf(token, { telegram: { testEnv: true, apiRoot } })",
                      "from aiogram.client.telegram import TEST",
                      'TelegramAPIServer(base=f"{root}/bot{{token}}/test/{{method}}", file=f"{root}/file/bot{{token}}/test/{{path}}")',
                      'ApplicationBuilder().token(t).base_url("https://api.telegram.org/bot{token}/test").base_file_url("https://api.telegram.org/file/bot{token}/test")'):
            self.assertIn(exact, text)

    def test_aiogram_from_base_is_named_as_the_trap_it_is_and_the_generated_file_does_not_use_it(self):             # PF-16, re-read at 3.34.0
        text = " ".join(reference("frameworks.md").split())
        self.assertIn("Do not use `TelegramAPIServer.from_base(root)` for the test environment", text)
        self.assertIn("no `/test/`", text)
        for framework, case, generated in every_file():
            self.assertNotIn("from_base", generated, (framework, case))
        aiogram = tg_gen.generate("aiogram", "handler-smoke")
        self.assertIn('base=TEST_API_ROOT + "/bot{token}/test/{method}"', next(iter(aiogram.values())))

    def test_the_version_drift_guard_names_every_pin_the_stale_framework_and_the_optional_emulator(self):
        text = reference("frameworks.md")
        for pin in ("10.5", "1.48.0", "3.34.0", "22.8", "4.16.3", "2026-12-14"):
            self.assertIn(pin, text)
        for name, version in tg_gen.PINS.items():
            self.assertIn(version, text, name)
        self.assertRegex(text, r"Telegraf[^\n]*\*\*Stale\*\*")
        self.assertRegex(text, r"grammy-emulate[^\n]*optional, never required")

    def test_the_webhook_secret_table_names_the_setting_the_unset_default_and_the_comparison_of_each_framework(self):
        text = reference("frameworks.md")
        table = text.split("## The webhook secret, by framework")[1].split("All four accept")[0]
        for needle in ("secretToken", "secret_token=", "accept all requests", "verify_secret", "returns `True`", "secrets.compare_digest", "safe-compare", "`token != self.secret_token`, plain `!=`"):
            self.assertIn(needle, table)
        self.assertEqual(sum(1 for line in table.splitlines() if line.startswith("| ") and "---" not in line and "Framework" not in line), 4)

    def test_the_seam_table_and_the_contract_are_written_for_each_framework(self):
        text = reference("frameworks.md")
        for needle in ("bot.api.config.use", "bot.handleUpdate", "RecordingSession(BaseSession)", "dp.feed_update", "BaseRequest", "application.process_update", "callApi", "QA-CONTRACT:",
                       "MockedSession", "QA_BOT_MODULE", "UNVERIFIED"):
            self.assertIn(needle, text)

    def test_the_stars_reference_lists_the_seven_behaviours_with_their_ids(self):
        text = reference("stars.md")
        self.assertEqual(len(tg_gen.STARS_BEHAVIOURS), 7)
        for test_id in tg_gen.STARS_BEHAVIOURS:
            self.assertIn("`%s`" % test_id, text)
        for needle in ("within 10 seconds", "successful_payment", "refundStarPayment", "/paysupport", "never sent to a server", "UNVERIFIED"):
            self.assertIn(needle, text)

    def test_every_documented_command_of_the_two_scripts_parses_with_the_real_parser_and_reads_as_no_guard_class(self):
        found = {"tg_gen.py": 0, "tg_cmd.py": 0}
        pattern = re.compile(r'^\s*python3 "\$\{CLAUDE_SKILL_DIR\}/scripts/(tg_gen|tg_cmd)\.py"(.*)$')
        for path in (REFERENCES / "frameworks.md", REFERENCES / "stars.md"):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = pattern.match(line)
                if not match:
                    continue
                name = match.group(1) + ".py"
                found[name] += 1
                words = shlex.split(match.group(2).replace('"$RUN"', "x"))
                parser = (tg_gen if name == "tg_gen.py" else tg_cmd).build_parser()
                parser.parse_args(words)
                self.assertIsNone(tools.required_class(["python3", name] + words), line)                          # a wrapper line asks no class of its own: the guard command inside it does
        self.assertGreaterEqual(found["tg_gen.py"], 1)
        self.assertGreaterEqual(found["tg_cmd.py"], 4)
        planted = ["python3", "tg_cmd.py", "seams", "--run", "R", "--framework", "grammy", "--service", "bot", "--module", "m.ts", "--", "bats", "x"]       # the scan of test_tools bites on a table name
        self.assertIsNotNone(tools.required_class(planted))


class Seams(unittest.TestCase):
    def test_each_framework_generates_a_test_that_records_calls_and_feeds_updates(self):
        seam = {"grammy": ("bot.api.config.use(", "bot.handleUpdate(", "bot.botInfo = BOT_INFO"),
                "aiogram": ("class RecordingSession(BaseSession)", "dp.feed_update(bot,", "async def make_request("),
                "python-telegram-bot": ("class RecordingRequest(BaseRequest)", "application.process_update(", "async def do_request("),
                "telegraf": ("prototype.callApi = async function", "bot.handleUpdate(", "bot.botInfo = BOT_INFO")}
        for framework, case, text in every_file():
            for needle in seam[framework]:
                if case == "webhook-secret-config" and needle.endswith("handleUpdate("):
                    continue                                                                                          # that case builds its own bot to read the framework's webhook default
                self.assertIn(needle, text, (framework, case))
            self.assertRegex(text, r"CALLS\.append|calls\.push", (framework, case))                                     # every call is recorded
        for framework in FRAMEWORKS:
            ids = tg_gen.TEST_IDS["handler-smoke"]
            text = next(iter(tg_gen.generate(framework, "handler-smoke").values()))
            for test_id in ids:
                self.assertEqual(text.count('test("%s"' % test_id) if framework in TYPESCRIPT else text.count("def %s(" % tg_gen.test_name(framework, test_id)), 1, (framework, test_id))

    def test_the_generated_python_is_valid_python(self):
        for framework, case, text in every_file():
            if framework in PYTHON:
                tree = ast.parse(text)
                names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
                for test_id in tg_gen.TEST_IDS[case]:
                    self.assertIn(tg_gen.test_name(framework, test_id), names, (framework, case))

    def test_the_aiogram_session_is_generated_not_imported_from_the_sdist_tests(self):
        for case in tg_gen.CASES:
            text = next(iter(tg_gen.generate("aiogram", case).values()))
            tree = ast.parse(text)
            imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            self.assertFalse({m for m in imported if m and ("mocked" in m.lower() or m.startswith("tests"))}, case)
            self.assertNotIn("MockedBot", text)
            self.assertNotIn("MockedSession(", text)
            classes = {n.name: [ast.unparse(b) for b in n.bases] for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
            self.assertEqual(classes["RecordingSession"], ["BaseSession"])
        for script in sorted((PLUGIN / "skills").glob("*/scripts/*.py")):                                             # the plugin imports no such module anywhere
            self.assertNotRegex(script.read_text(encoding="utf-8"), r"^\s*(?:from|import)\s+tests\.mocked_bot", str(script))

    def test_the_generated_tests_use_a_fake_token_that_is_not_token_shaped(self):
        self.assertEqual(tg_gen.FAKE_TOKEN, "111111:fake-test-token")
        self.assertIsNone(TOKEN_SHAPED.fullmatch(tg_gen.FAKE_TOKEN))
        self.assertLess(entropy(tg_gen.FAKE_TOKEN.split(":", 1)[1]), 3.6)
        self.assertIn("fake", tg_gen.FAKE_TOKEN)
        for framework, case, text in every_file():
            self.assertEqual(text.count(tg_gen.FAKE_TOKEN), 1, (framework, case))                                    # one constant, used by name
            self.assertIsNone(TOKEN_SHAPED.search(text), (framework, case))
            # a generated test never READS a token from the environment: the token variable is only ever written
            self.assertRegex(text, r"(?:process\.env\[BOT_ENV\]|os\.environ\[BOT_ENV\]) = FAKE_BOT_ID")
            self.assertEqual(len(re.findall(r"BOT_ENV\]", text)), 1, (framework, case))
            self.assertNotRegex(text, r"environ\.get\(BOT_ENV|getenv|process\.env\.[A-Za-z_]*TOKEN|process\.env\[BOT_ENV\]\s*(?:[^=\s]|==)", (framework, case))
            reads = set(re.findall(r"(?:process\.env\.([A-Z_]+)|os\.environ\.get\(\"([A-Z_]+)\"\))", text))
            self.assertEqual({a or b for a, b in reads}, {"QA_BOT_MODULE"}, (framework, case))
        self.assertNotIn("TG_TEST_BOT_TOKEN", " ".join(p.read_text() for p in (PLUGIN / "skills/telegram-qa/assets/telegram/templates").glob("*")))

    def test_callback_data_length_is_checked_in_bytes_not_characters(self):                                           # a 2-byte character case, limit 64
        two_byte = TWO_BYTE
        self.assertEqual(len(two_byte), 1)
        self.assertEqual(len(two_byte.encode("utf-8")), 2)
        cases = [(two_byte * 32, True), (two_byte * 33, False), ("a" * 64, True), ("a" * 65, False), ("", False), ("x" * 63 + two_byte, False)]       # 33 characters or fewer, up to 66 bytes
        for framework in PYTHON:
            text = next(iter(tg_gen.generate(framework, "callback-data-length").values()))
            tree = ast.parse(text)
            function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "callback_data_violations")
            scope = {"json": json}
            exec(compile(ast.Module(body=[function], type_ignores=[]), "generated", "exec"), scope)                  # only the pure function of the file runs here
            for data, fine in cases:
                recorded = [{"method": "sendMessage", "payload": {"reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": data}]]}}}]
                checked, bad = scope["callback_data_violations"](recorded)
                self.assertEqual((checked, bad == []), (1, fine), (framework, len(data), len(data.encode())))
            self.assertEqual(scope["callback_data_violations"]([{"method": "sendMessage", "payload": {"reply_markup": json.dumps({"inline_keyboard": [[{"text": "b", "callback_data": two_byte * 33}]]})}}])[1],
                             ["sendMessage: 66 bytes"])                                                              # a keyboard that arrives as a JSON string is read too
        for framework in TYPESCRIPT:
            text = next(iter(tg_gen.generate(framework, "callback-data-length").values()))
            self.assertIn("new TextEncoder().encode(button.callback_data).length", text)
            self.assertNotRegex(text, r"callback_data\.length")

    def test_the_typescript_byte_check_runs_and_counts_bytes(self):
        node = require_node(self)
        two_byte = TWO_BYTE
        cases = [(two_byte * 32, True), (two_byte * 33, False), ("a" * 64, True), ("a" * 65, False), ("", False), ("x" * 63 + two_byte, False)]
        for framework in TYPESCRIPT:
            text = next(iter(tg_gen.generate(framework, "callback-data-length").values()))
            body = text[text.index("function callbackDataViolations"):text.index('test("callback-data-bytes"')]
            program = 'type Call = { method: string; payload: any };\n%s\nconst out = [%s].map((d) => callbackDataViolations([{ method: "m", payload: { reply_markup: { inline_keyboard: [[{ callback_data: d }]] } } }]).bad.length);\nconsole.log(JSON.stringify(out));\n' % (
                body, ", ".join(json.dumps(data) for data, _fine in cases))
            with tempfile.TemporaryDirectory() as folder:
                (Path(folder) / "check.ts").write_text(program, encoding="utf-8")
                code, out, err = spawn([node, "check.ts"], cwd=folder, env={"PATH": os.environ.get("PATH", "")}, timeout=60)
            self.assertEqual(code, 0, err[-300:])
            self.assertEqual(json.loads(out), [0 if fine else 1 for _data, fine in cases], framework)

    def test_stars_cases_assert_the_seven_behaviours(self):
        needles = {
            "stars-answers-in-time": ("answerPreCheckoutQuery", "ANSWER_DEADLINE_SECONDS = 10", "pre_checkout_query_id"),
            "stars-rejects-mismatch": ("-qa-other", "amount + 1", "ok"),
            "stars-delivers-only-on-payment": ("pre_checkout", "is_delivery", "successful_payment"),
            "stars-idempotent-charge": ("unique_charge", "repeated telegram_payment_charge_id"),
            "stars-refund-pair": ("refundStarPayment", "telegram_payment_charge_id", "user_id"),
            "stars-foreign-payer": ("OTHER_USER_ID",),
            "stars-paysupport": ("/paysupport",)}
        self.assertEqual(set(needles), set(tg_gen.STARS_BEHAVIOURS))
        for framework in FRAMEWORKS:
            texts = {case: next(iter(tg_gen.generate(framework, case).values())) for case in ("stars-precheckout", "stars-successful-payment")}
            both = texts["stars-precheckout"] + texts["stars-successful-payment"]
            for test_id, words in needles.items():
                case = tg_gen.case_of(test_id)
                name = tg_gen.test_name(framework, test_id)
                text = texts[case]
                self.assertEqual(text.count('test("%s"' % name) if framework in TYPESCRIPT else text.count("def %s(" % name), 1, (framework, test_id))
                for word in words:
                    alt = word.replace("is_delivery", "isDelivery").replace("unique_charge", "uniqueCharge").replace("ANSWER_DEADLINE_SECONDS = 10", "ANSWER_DEADLINE_SECONDS = 10")
                    self.assertTrue(word in both or alt in both or word.replace("amount + 1", "invoice.amount + 1") in both, (framework, test_id, word))
            self.assertIn('"XTR"', both)
            self.assertIn("pre_checkout_query", both)
            self.assertIn("successful_payment", both)
            self.assertIn("sendInvoice", both)
        self.assertEqual({tg_gen.oracle_of(i) for i in tg_gen.STARS_BEHAVIOURS}, set(tg_gen.STARS_BEHAVIOURS))        # PF-20: every Stars behaviour is its own `stars-*` oracle
        self.assertTrue(all(i.startswith("stars-") for i in tg_gen.STARS_BEHAVIOURS))
        self.assertEqual(tg_gen.oracle_of("callback-data-bytes"), "tg-seam-failure")
        self.assertEqual(tg_gen.oracle_of("handler-answers"), "tg-seam-failure")

    def test_stars_updates_are_synthetic_and_never_sent_to_a_server(self):
        for framework in FRAMEWORKS:
            for case in ("stars-precheckout", "stars-successful-payment"):
                structure = tg_gen.structure(framework, case)
                self.assertIsNone(tg_gen._NETWORK_RE.search(structure), (framework, case))
                self.assertNotRegex(structure, r"https?://(?!api\.example\.test|api\.telegram\.org/(?:file/)?bot\{token\}/test)", (framework, case))       # no URL but the unreachable test root
                self.assertNotRegex(structure, r"getUpdates|setWebhook|\.launch\(|run_polling|run_webhook|start_polling|start_webhook")
                self.assertIn("pre_checkout_query", structure)
        for planted in ("await fetch(url);", "const s = new WebSocket(u);", "import socket", "import subprocess", "child_process.exec(c);", "requests.post(u)", "aiohttp.ClientSession()"):
            with mock.patch.object(tg_gen, "_template_text", return_value="//@@ begin header\n//@@ end header\n//@@ begin harness\n%s\n//@@ end harness\n//@@ begin case handler-smoke\n//@@ end case handler-smoke\n" % planted):
                with self.assertRaises(tg_gen.TemplateError, msg=planted):
                    tg_gen.structure("grammy", "handler-smoke")

    def test_webhook_secret_config_case_reads_the_unset_default_per_framework(self):
        expect = {"grammy": ("secretToken", "x-telegram-bot-api-secret-token", "webhookCallback"), "telegraf": ("secretToken", "x-telegram-bot-api-secret-token", "webhookCallback"),
                  "aiogram": ("secret_token", "verify_secret", "SimpleRequestHandler"), "python-telegram-bot": ("secret_token", "X-Telegram-Bot-Api-Secret-Token", "_validate_post")}
        for framework in FRAMEWORKS:
            text = next(iter(tg_gen.generate(framework, "webhook-secret-config").values()))
            for needle in expect[framework]:
                self.assertIn(needle, text, framework)
            unset = re.search(r"webhook-unset-default.*?\n\}\);|def test_webhook_unset_default.*?\n\n\n", text, re.S).group(0)
            self.assertRegex(unset, r"undefined, undefined\), 200|accepts\(undefined, undefined\), true|webhook_accepts\(None, None\) is True|webhookAccepts\(telegraf, undefined, undefined\), true", framework)
            self.assertIn("refresh references/frameworks.md", unset)                                               # a framework that stops accepting says the reference is stale, not that the bot is wrong
            enforced = text[text.index("webhook-secret-enforced") if framework in TYPESCRIPT else text.index("def test_webhook_secret_enforced"):]
            self.assertEqual(len(re.findall(r"qa-wrong-secret", enforced)), 1, framework)
            self.assertEqual(tg_gen.TEST_IDS["webhook-secret-config"], ("webhook-unset-default", "webhook-secret-enforced"))
        table = reference("frameworks.md").split("## The webhook secret, by framework")[1]
        for option in ("secretToken", "secret_token"):
            self.assertIn(option, table)
        self.assertIn("plain `!=`", table)
        self.assertEqual(tg_gen.REFERENCE_CASES, ("webhook-secret-config",))

    def test_a_production_api_root_in_a_generated_file_is_refused(self):
        for text in ("const root = 'https://api.telegram.org/bot123/getMe';", "https://api.telegram.org", "new Bot(t, { client: { environment: \"prod\" } })", "new Telegraf(t, { telegram: { testEnv: false } })",
                     "base_url('https://api.telegram.org/bot{token}')", "https://api.telegram.org/file/bot{token}/getFile", "API.TELEGRAM.ORG"):
            with self.assertRaises(ValueError, msg=text):
                tg_gen.check_no_production_root(text)
        address = ".".join(("149", "154", "167", "220"))                                                              # joined here: the scrub refuses a routable address in a committed file
        for text in ('"https://api.telegram.org/bot{token}/testx"', '"https://api.telegram.org/bot{token}/test/../x"', '"https://api.telegram.org/file/bot{token}/test?x=1"', "https://api.telegram.org/bot{token}/test/",
                     '"http://%s/bot{token}/test"' % address, "const root = '%s';" % address, "x = %s" % address, "a(%s:443)" % address):
            with self.assertRaises(ValueError, msg=text):                                                              # an allowed form counts only when its string ends right after it; no address by number
                tg_gen.check_no_production_root(text)
        for ok in ('"https://api.telegram.org/bot{token}/test"', "'https://api.telegram.org/file/bot{token}/test'", 'environment: "test"', "testEnv: true", "http://api.example.test", "Bot API 10.5, grammY 1.48.0, 22.18.0"):
            tg_gen.check_no_production_root(ok)
        for framework, case, text in every_file():                                                                    # what the plugin generates passes its own check
            tg_gen.check_no_production_root(text)
            if framework == "python-telegram-bot":
                self.assertIn('TEST_BASE_URL = "https://api.telegram.org/bot{token}/test"', text)
        built = tg_gen.build("grammy", "handler-smoke", {"start_text": "https://api.telegram.org/bot1:x/getMe"})            # a value cannot bring it in either
        self.assertEqual(built.files, {})
        self.assertIn("production Bot API host", " ".join(built.notes))
        with mock.patch.object(tg_gen, "structure", return_value="const x = 'https://api.telegram.org/bot' + token + '/getMe';"):
            self.assertEqual(tg_gen.build("grammy", "handler-smoke").files, {})                                       # nor a template that went wrong
        for framework in TYPESCRIPT:
            self.assertIn("apiRoot: \"http://api.example.test\"", next(iter(tg_gen.generate(framework, "handler-smoke").values())))


class Hostile(unittest.TestCase):
    """A generated file is code the user runs: a value stands at one place, as one JSON literal, and nowhere else."""

    FRAGMENTS = ['"', "'", "`", "${7*7}", "*/", "</script>", "\\", "\\n", '"""', "'''", "{{", "}}", "{{USER_ID}}", "{{BOT_ENV}}", "end\" + process.exit(1) + \"", "x'); import os; os.getcwd(); ('",
                 "`${process.exit(1)}`", "\" + (() => { throw 1 })() + \"", "# @@ begin harness", "//@@ end header"]
    KEYS = ("username", "start_text", "menu_text", "buy_text", "expect_text", "delivery_marker", "refund_text", "payload", "charge_id")
    REFUSED = ["a\x00b", "a\rb", "a\nb", "a\u2028b", "a\u2029b", "a\u0085b", "line\nimport os\nos.getcwd()"]
    ALSO_REFUSED = ["a\u202eb", "a\u200bb", "a\ud800b", "a\ue000b", "a\x1b[31mb", "a\x7fb"]

    def values(self, key, value):
        return {key: value, **({"amount": 50} if key == "payload" else {})}

    def uses(self, framework, case, key):
        return "{{%s}}" % key.upper() in tg_gen.structure(framework, case)

    QUICK = ('"', "`${7*7}", "*/", '"""', "'''", "\\", "{{USER_ID}}")

    def test_the_distinctive_hostile_fragments_stand_in_a_file_only_as_one_json_literal_at_its_value_position(self):
        self.assertGreater(self.matrix(self.QUICK), 300)

    @slow_only
    def test_every_hostile_fragment_stands_in_a_file_only_as_one_json_literal_at_its_value_position(self):
        self.assertGreater(self.matrix(self.FRAGMENTS), 1000)

    def matrix(self, fragments):
        checked = 0
        for framework in FRAMEWORKS:
            for case in tg_gen.CASES:
                for key in self.KEYS:
                    if not self.uses(framework, case, key):
                        continue
                    (name, reference_text), = tg_gen.build(framework, case, self.values(key, "benign")).files.items()
                    other = json.dumps("benign", ensure_ascii=False)
                    used = reference_text.count(other)
                    self.assertGreaterEqual(used, 1)
                    reference_dump = self.dump_with(ast.parse(reference_text), "benign") if framework in PYTHON else None
                    for fragment in fragments:
                        value = "a%sb" % fragment
                        built = tg_gen.build(framework, case, self.values(key, value))
                        self.assertEqual(list(built.files), [name], (framework, case, key, fragment, built.notes))
                        text = built.files[name]
                        literal = json.dumps(value, ensure_ascii=False)
                        # the structure is the same whatever the value: swap the literal for a marker in both files and they are one text
                        self.assertEqual(text.count(literal), used, (framework, case, key, fragment))
                        self.assertEqual(text.replace(literal, "\x00"), reference_text.replace(other, "\x00"), (framework, case, key, fragment))
                        if framework in PYTHON:                                                                       # in Python the check is the syntax tree
                            self.assertEqual(self.dump_with(ast.parse(text), value), reference_dump, (framework, case, key, fragment))
                        else:                                                                                         # in TypeScript each is one `const NAME = <literal>;` line
                            self.assertEqual(len(re.findall(r"^const [A-Z_]+(?:: [^=]+)? = %s;$" % re.escape(literal), text, re.M)), used, (framework, case, key, fragment))
                        checked += 1
        return checked

    @staticmethod
    def dump_with(tree, value):
        """The tree with every string constant equal to `value` replaced by a marker: what is left is the structure."""
        class Swap(ast.NodeTransformer):
            def visit_Constant(self, node):
                return ast.copy_location(ast.Constant("\x00"), node) if node.value == value else node
        return ast.dump(Swap().visit(tree))

    def test_a_value_with_a_nul_cr_lf_u2028_u2029_u0085_or_another_unwritable_character_drops_the_case_with_a_note(self):
        for framework in FRAMEWORKS:
            for case in tg_gen.CASES:
                for key in self.KEYS:
                    for bad in self.REFUSED + (self.ALSO_REFUSED if SLOW else []):
                        built = tg_gen.build(framework, case, self.values(key, bad))
                        if not self.uses(framework, case, key):
                            self.assertEqual(len(built.files), 1, (framework, case, key))                              # a case that does not use the key is not touched by it
                            continue
                        self.assertEqual(built.files, {}, (framework, case, key, repr(bad)))
                        self.assertEqual(len(built.notes), 1)
                        self.assertIn(key, built.notes[0])
                        self.assertNotIn(bad, built.notes[0])                                                          # the note names the key and the rule, never the value
                        self.assertNotIn(bad.strip(), built.notes[0])
        self.assertEqual(tg_gen.generate("aiogram", "stars-precheckout", {"payload": "ok\x00", "amount": 5}), {})
        for bad in self.ALSO_REFUSED:                                                                                 # format, zero-width, surrogate, private-use, escape and delete characters too
            self.assertEqual(tg_gen.generate("grammy", "handler-smoke", {"start_text": bad}), {}, repr(bad))

    def test_a_value_that_holds_the_placeholder_syntax_is_never_expanded_again(self):
        for framework in FRAMEWORKS:
            text = next(iter(tg_gen.generate(framework, "handler-smoke", {"start_text": "{{USER_ID}} {{START_TEXT}} {{BOT_ENV}}", "user_id": 777}).values()))
            self.assertIn(json.dumps("{{USER_ID}} {{START_TEXT}} {{BOT_ENV}}"), text)                                 # kept as it came
            self.assertRegex(text, r"USER_ID(?:: number)? = 777\b")                                                    # and the real one filled once
            self.assertEqual(text.count("{{USER_ID}}"), 1)
            self.assertEqual(text.count("777"), len(re.findall(r"\b777\b", text)))
        self.assertEqual(len(re.findall(r"\{\{", tg_gen.structure("grammy", "handler-smoke").replace("{{START_TEXT}}", ""))), tg_gen.structure("grammy", "handler-smoke").count("{{") - 1)

    def test_no_value_becomes_a_name_a_path_or_an_import(self):
        names = {(f, c): tg_gen.file_name(f, c) for f in FRAMEWORKS for c in tg_gen.CASES}
        for framework in FRAMEWORKS:
            for case in tg_gen.CASES:
                built = tg_gen.build(framework, case, {"username": "../../etc/passwd", "start_text": "import os", "charge_id": "x.test.ts"})
                self.assertEqual(list(built.files), [names[(framework, case)]])
                self.assertRegex(next(iter(built.files)), r"^[A-Za-z0-9_.-]+$")
                self.assertEqual(tg_gen.destination(framework, case), ("tests/deep_qa/" if framework in PYTHON else "tests/deep-qa/") + names[(framework, case)])
        # the environment variable name is a value, and a name is judged as a name: one that is code, a path or changes how a process starts is refused
        for name in ('X"; process.exit(1); "', "A B", "1ABC", "", "PATH", "LD_PRELOAD", "PYTHONPATH", "a" * 65, "NODE_OPTIONS", "x-y"):
            built = tg_gen.build("grammy", "handler-smoke", {"bot_env": name})
            self.assertEqual(built.files, {}, name)
        self.assertEqual(list(tg_gen.build("grammy", "handler-smoke", {"bot_env": "MY_BOT_TOKEN"}).files), ["tg-grammy-handler-smoke.test.ts"])

    def test_the_keys_and_types_are_closed_and_the_effective_values_are_returned(self):
        for values in ({"nope": 1}, {"user_id": True}, {"user_id": "1"}, {"user_id": 0}, {"amount": 5}, {"payload": "x"}, {"user_id": 5, "other_user_id": 5}, {"username": ""}, {"username": "u" * 65},
                       {"start_text": 5}, {"payload": "é" * 65, "amount": 5}, {"amount": 100001, "payload": "p"}, {"amount": 1.5, "payload": "p"}, [1], "x"):
            built = [tg_gen.build("grammy", case, values).files for case in tg_gen.CASES]
            self.assertIn({}, built, values)                                                                          # the case that uses the value is dropped
            if not isinstance(values, dict) or "nope" in values:
                self.assertEqual(built, [{}] * 5)                                                                      # an unknown key or no mapping at all drops every case
            elif "amount" in values or "payload" in values:
                self.assertTrue(any(built), values)                                                                    # a value of the Stars cases leaves the others alone
        built = tg_gen.build("aiogram", "stars-precheckout", {"payload": "order:7", "amount": 120, "user_id": 9})
        self.assertEqual((built.values["payload"], built.values["amount"], built.values["user_id"], built.values["refund_text"]), ("order:7", 120, 9, "/refund"))
        self.assertEqual(built.tests, tg_gen.TEST_IDS["stars-precheckout"])
        for name in ("grammy", "nope"):
            with self.assertRaises(ValueError):
                tg_gen.build(name, "nope")
        with self.assertRaises(ValueError):
            tg_gen.generate("grammy", "stars")

    def test_no_template_names_a_value_the_table_lacks_and_every_literal_has_one_place(self):
        for framework in FRAMEWORKS:
            for case in tg_gen.CASES:
                text = tg_gen.structure(framework, case)
                for name in set(re.findall(r"\{\{([A-Z_]+)\}\}", text)):
                    self.assertIn(name.lower(), tg_gen.VALUE_SPECS)
                    self.assertEqual(len(re.findall(r"^[ ]*(?:const )?%s(?:: [^=]+)? = \{\{%s\}\};?$" % (name, name), text, re.M)), 1, (framework, case, name))     # one assignment line, a bare name
        self.assertEqual({k for k in tg_gen.VALUE_SPECS}, {"bot_env", "user_id", "other_user_id", "username", "start_text", "menu_text", "buy_text", "expect_text", "delivery_marker", "refund_text", "payload", "amount", "charge_id"})

    def test_the_python_literals_of_none_and_text_are_valid_python_and_the_typescript_ones_valid_json(self):
        self.assertEqual(tg_gen.literal("py", None), "None")
        self.assertEqual(tg_gen.literal("ts", None), "null")
        self.assertEqual(tg_gen.literal("ts", 5), "5")
        for value in ("a\"b", "caf\u00e9", "\U0001f6d2 cart", "back\\slash", "tab\there"):
            self.assertEqual(ast.literal_eval(tg_gen.literal("py", value)), value)
            self.assertEqual(json.loads(tg_gen.literal("ts", value)), value)
        with self.assertRaises(ValueError):
            tg_gen.literal("py", True)


class Command(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text()})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        confirm_scope(self.root, RUN)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_gen.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_generate_writes_the_files_below_the_run_telegram_folder_and_never_over_one(self):
        code, out, err = self.main("generate", "--run", RUN, "--framework", "aiogram", "--case", "handler-smoke", "--case", "stars-precheckout", "--out", "generated")
        self.assertEqual(code, 0, err)
        folder = self.run_dir / "telegram/generated"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["test_tg_aiogram_handler_smoke.py", "test_tg_aiogram_stars_precheckout.py"])
        self.assertEqual(json.loads(out)["dropped"], 0)
        self.assertEqual((folder / "test_tg_aiogram_handler_smoke.py").read_text(), tg_gen.generate("aiogram", "handler-smoke")["test_tg_aiogram_handler_smoke.py"])
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "aiogram", "--case", "handler-smoke", "--out", "generated")[0], 4)         # the same names again: refused
        for bad in ("../x", "/tmp/x", "a/../b", "a b", ".", "", "a//b", "x" * 130):
            self.assertIn(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", bad)[0], (2,), bad)
        os.symlink(str(self.root), str(self.run_dir / "telegram/linked"))
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "linked/x")[0], 2)

    def test_a_dropped_case_writes_nothing_and_exits_4_and_a_dry_run_changes_nothing(self):
        values = self.root / "values.json"
        values.write_text(json.dumps({"start_text": "a\nb"}))
        code, out, err = self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "g", "--values", "values.json")
        self.assertEqual(code, 4)
        self.assertFalse((self.run_dir / "telegram/g").exists())
        self.assertIn("handler-smoke was not written", err)
        self.assertEqual(json.loads(out)["dropped"], 1)
        values.write_text(json.dumps({"start_text": "/hello"}))
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "g", "--values", "values.json", "--dry-run")[0], 0)
        self.assertFalse((self.run_dir / "telegram/g").exists())
        values.write_text('{"a": 1, "a": 2}')
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "g", "--values", "values.json")[0], 2)         # a repeated key
        values.write_text('{"user_id": NaN}')
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "g", "--values", "values.json")[0], 2)
        values.write_text("[1]")
        self.assertEqual(self.main("generate", "--run", RUN, "--framework", "grammy", "--case", "handler-smoke", "--out", "g", "--values", "values.json")[0], 2)


def scope_text(bots=("@demo_bot",)):
    targets = [{"id": "tg-%d" % i, "kind": "bot", "match": bot, "env": "local", "classes": ["observe", "mutate"]} for i, bot in enumerate(bots)]
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets})


def junit(name):
    return (FIX / name).read_bytes()


class Seam(Fake):
    """The runner seam. `answer(inner)` says what the container did and `report` is the JUnit file it left in `/scratch/out`; the real guard gate sits in front when `judge` is set."""

    def __init__(self, judge=None):
        super().__init__()
        self.judge = judge
        self.report = None
        self.answer = lambda inner: (0, b"tests ran\n", b"")
        self.rm_code = 0
        self.events = []
        self.runs = []
        self.mounts = {}

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        if argv[:3] == ["docker", "rm", "-f"]:
            self.rm.append(argv[3])
            self.events.append("rm")
            return (self.rm_code, "", "" if self.rm_code == 0 else "error")
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            inner = argv[argv.index("--") + 1:]
            if self.judge is not None:
                refusal = qa_guard._gate(self.judge, inner, argv[argv.index("--target") + 1], argv[argv.index("--class") + 1])[0]
                if refusal is not None:
                    self.calls.append({"argv": argv, "kw": kw, "inner": inner, "cls": None})
                    return 125, b"", json.dumps(refusal).encode() + b"\n"
            mounts = {}
            for i, word in enumerate(inner):
                if word == "-v":
                    src, dst, mode = inner[i + 1].rsplit(":", 2)
                    mounts[dst] = (src, mode)
            self.calls.append({"argv": argv, "kw": kw, "inner": inner, "cls": argv[argv.index("--class") + 1]})
            self.runs.append(inner)
            self.events.append("run")
            seen = {}
            if "/qa/tests" in mounts:                                       # what the container would see
                folder = Path(mounts["/qa/tests"][0])
                seen = {p.name: (p.read_text(), stat.S_IMODE(p.stat().st_mode)) for p in folder.iterdir()}
            self.mounts = {"mounts": mounts, "tests": seen, "scratch_entries": sorted(p.name for p in Path(mounts["/scratch"][0]).iterdir()) if "/scratch" in mounts else None}
            code, out, err = self.answer(inner)
            if self.report is not None and "/scratch" in mounts:
                (Path(mounts["/scratch"][0]) / "out" / "junit.xml").write_bytes(self.report)
            return code, out, err
        return super().__call__(argv, **kw)


class Base(unittest.TestCase):
    framework = "grammy"
    module = "src/bot.ts"

    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "src/bot.ts": "export const bot = 1;\n", "app/bot.py": "dp = 1\n", "README.md": "x\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "telegram").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.seam = Seam()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.seam).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        self.out, self.err = io.StringIO(), io.StringIO()

    def main(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return tg_cmd.main(["--root", str(self.root), *args])

    def seams(self, *extra, framework=None, module=None, tail=()):
        framework = framework or self.framework
        module = module if module is not None else (self.module if framework in TYPESCRIPT else "app.bot")
        return self.main("seams", "--run", RUN, "--framework", framework, "--service", "bot", "--module", module, *extra, *(("--",) + tuple(tail) if tail else ()))

    def result(self, n=1):
        return json.loads((self.run_dir / "telegram/seams" / str(n) / "result.json").read_text())


class Run(Base):
    def test_seams_run_in_the_target_runner_with_no_network_and_the_real_gate_at_mutate(self):
        self.seam.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams(), 0, self.err.getvalue())
        call = self.seam.calls[-1]
        argv, inner = call["argv"], call["inner"]
        # the guard command: the one door, the bot as the target, mutate, the telegram surface
        self.assertEqual((argv[argv.index("--target") + 1], argv[argv.index("--class") + 1], argv[argv.index("--surface") + 1], argv[argv.index("--run") + 1]), ("bot:@demo_bot", "mutate", "telegram", RUN))
        self.assertEqual(inner[:3], ["docker", "run", "--rm"])
        for needle in ("--read-only", "--cap-drop", "no-new-privileges", "--pids-limit"):
            self.assertIn(needle, inner)
        self.assertEqual(inner[inner.index("--network") + 1], "none")                                                  # no network
        self.assertEqual(inner[inner.index("--user") + 1].split(":")[0] != "0", True)
        self.assertEqual(inner[inner.index("--workdir") + 1], "/project")
        mounts = self.seam.mounts["mounts"]
        self.assertEqual(sorted(mounts), ["/project", "/qa/tests", "/scratch"])                                         # nothing else is mounted
        self.assertEqual((mounts["/project"][1], mounts["/qa/tests"][1], mounts["/scratch"][1]), ("ro", "ro", "rw"))
        self.assertEqual(mounts["/qa/tests"][0], str(self.run_dir / "telegram/tests"))
        self.assertEqual(mounts["/scratch"][0], str(self.run_dir / "telegram/scratch"))
        self.assertIn("--name=qa-%s-seams" % RUN, inner)
        self.assertEqual(inner[[i for i, a in enumerate(inner) if a.startswith("--entrypoint=")][0]], "--entrypoint=node")
        index = [i for i, a in enumerate(inner) if a.startswith("--entrypoint=")][0]
        words = inner[index + 2:]
        self.assertEqual(words[:3], ["--test", "--test-reporter=junit", "--test-reporter-destination=/scratch/out/junit.xml"])
        self.assertEqual(sorted(w.rsplit("/", 1)[1] for w in words[3:]), sorted(tg_gen.file_name("grammy", c) for c in tg_gen.CASES))
        self.assertTrue(all(w.startswith("/qa/tests/") for w in words[3:]))
        env = {inner[i + 1].split("=", 1)[0]: inner[i + 1].split("=", 1)[1] for i, a in enumerate(inner) if a == "-e" and "=" in inner[i + 1]}
        self.assertEqual(env["QA_BOT_MODULE"], "/project/src/bot.ts")
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        # the real reader and the real gate
        self.assertIn(tools.required_class(inner), (None, "observe", "mutate"))
        self.assertIsNone(qa_guard._gate(self.seam.judge, inner, "bot:@demo_bot", "mutate")[0])
        self.assertEqual(self.result()["status"], "ok")                                                              # the real gate let `mutate` through
        # the generated tests are what the container saw, read-only files of the plugin's own templates
        seen = self.seam.mounts["tests"]
        self.assertEqual(sorted(seen), sorted(tg_gen.file_name("grammy", c) for c in tg_gen.CASES))
        for name, (text, mode) in seen.items():
            self.assertEqual(mode, 0o400, name)
            case = name[len("tg-grammy-"):-len(".test.ts")]
            self.assertEqual(text, tg_gen.generate("grammy", case)[name])
        self.assertEqual(self.seam.mounts["scratch_entries"], ["out"])
        self.assertEqual(self.notes[-1][0], "telegram")
        self.assertEqual(self.notes[-1][1]["scanner"], "tg-seams")                                                  # the scanner note name of PF-34

    def test_the_real_gate_refuses_the_same_argv_at_observe_for_a_class_it_is_read_as_and_a_refusal_is_not_a_pass(self):
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.seam.judge = judge
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams(), 0)
        inner = self.seam.calls[-1]["inner"]
        self.assertIsNone(qa_guard._gate(judge, inner, "bot:@demo_bot", "mutate")[0])
        self.assertIsNotNone(qa_guard._gate(judge, inner, "bot:@other_bot", "mutate")[0])                              # another bot is out of scope
        self.assertIsNotNone(qa_guard._gate(judge, inner, "cli:demo_bot", "mutate")[0])                                # the same words aimed at a cli target of that name: out of scope
        # the guard refuses: exit 125, never a pass
        self.seam.answer = lambda inner: (125, b"", b'{"reason": "out-of-scope"}\n')
        self.seam.report = junit("junit-node-ok.xml")
        self.seam.judge = None
        self.assertEqual(self.seams(), 4)
        result = self.result(2)
        self.assertEqual((result["status"], result["complete"]), ("refused", False))
        self.assertFalse(any(row["passed"] for row in result["files"].values()))

    def test_every_pass_is_recorded_per_file_with_the_oracle_and_nothing_else(self):
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams(), 0, self.err.getvalue())
        result = self.result()
        self.assertEqual((result["schema"], result["target"], result["framework"], result["status"], result["complete"]), ("deep-qa/tg-seams@1", "bot:@demo_bot", "grammy", "ok", True))
        self.assertEqual(result["summary"], {"pass": 11, "fail": 0, "skip": 0, "error": 0, "missing": 0})
        self.assertEqual(len(result["files"]), 5)
        for name, row in result["files"].items():
            self.assertTrue(row["passed"], name)
            self.assertEqual(row["sha256"], hashlib.sha256(tg_gen.generate("grammy", row["case"])[name].encode()).hexdigest())
            self.assertEqual(row["class"], "reference" if row["case"] == "webhook-secret-config" else "bot")
            for test_id, test in row["tests"].items():
                self.assertEqual((test["outcome"], test["oracle"]), ("pass", tg_gen.oracle_of(test_id)))
        self.assertEqual(sorted(json.loads(self.out.getvalue())["passed"]), sorted(result["files"]))
        self.assertEqual(result["values"]["bot_env"], "BOT_TOKEN")
        self.assertNotIn(tg_gen.FAKE_TOKEN, json.dumps(result))

    def test_failures_keep_the_oracle_and_the_cleaned_first_line_and_a_skipped_test_is_not_a_pass(self):
        self.seam.report = junit("junit-node-bad.xml")
        self.assertEqual(self.seams(), 0)
        result = self.result()
        failed = {(row["case"], test_id): test for row in result["files"].values() for test_id, test in row["tests"].items() if test["outcome"] == "fail"}
        self.assertEqual({k[1] for k in failed}, {"callback-data-bytes", "stars-rejects-mismatch", "stars-idempotent-charge", "stars-foreign-payer"})
        self.assertEqual(failed[("stars-precheckout", "stars-rejects-mismatch")]["oracle"], "stars-rejects-mismatch")
        self.assertEqual(failed[("callback-data-length", "callback-data-bytes")]["oracle"], "tg-seam-failure")
        for test in failed.values():
            self.assertNotIn("\n", test["message"])
            self.assertLessEqual(len(test["message"]), tg_cmd.MAX_MESSAGE)
        self.assertFalse(result["files"]["tg-grammy-callback-data-length.test.ts"]["passed"])
        self.assertTrue(result["files"]["tg-grammy-handler-smoke.test.ts"]["passed"])
        self.assertEqual(result["status"], "ok")
        # a skipped test: the bot sent no keyboard and has no refund text, so the case did not run all it should
        self.seam.report = junit("junit-node-plain.xml")
        self.assertEqual(self.seams(), 0)
        result = self.result(2)
        self.assertEqual(result["files"]["tg-grammy-callback-data-length.test.ts"]["tests"]["callback-data-bytes"]["outcome"], "skip")
        self.assertFalse(result["files"]["tg-grammy-callback-data-length.test.ts"]["passed"])
        self.assertTrue(result["files"]["tg-grammy-handler-smoke.test.ts"]["passed"])

    def test_a_contract_problem_of_the_module_is_an_error_and_an_incomplete_run_never_a_failure_of_the_bot(self):
        self.seam.report = junit("junit-node-plain.xml")                                                              # the demo bot has no `/buy`: the stars tests cannot get an invoice
        self.assertEqual(self.seams(), 0)
        result = self.result()
        errors = [(row["case"], t) for row in result["files"].values() for t, test in row["tests"].items() if test["outcome"] == "error"]
        self.assertTrue(errors)
        self.assertTrue(all(case.startswith("stars-") for case, _test in errors), errors)                              # only the cases that need an invoice cannot get past the contract
        self.assertGreater(result["summary"]["error"], 0)
        self.assertFalse(result["complete"])
        for row in result["files"].values():
            for test in row["tests"].values():
                self.assertEqual(test["contract"], test["outcome"] == "error")
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.assertIn("error", self.notes[-1][1])

    def test_a_missing_unreadable_truncated_or_zero_test_report_is_incomplete_never_a_pass(self):
        full = junit("junit-node-ok.xml")
        cases = {"missing": None, "empty file": b"", "truncated": full[:len(full) // 2], "not xml": b"not xml at all", "no test of ours": b'<testsuites><testcase name="x" classname="t"/></testsuites>',
                 "zero tests": b"<testsuites></testsuites>", "doctype": b'<!DOCTYPE a [<!ENTITY b "c">]><testsuites><testcase name="handler-answers"/></testsuites>'}
        for number, (label, report) in enumerate(cases.items(), 1):
            self.seam.report = report
            self.assertEqual(self.seams(), 4, label)
            result = self.result(number)
            self.assertEqual((result["status"], result["complete"]), ("failed", False), label)
            self.assertFalse(any(row["passed"] for row in result["files"].values()), label)
            self.assertTrue(all(t["outcome"] == "missing" for row in result["files"].values() for t in row["tests"].values()), label)
            self.assertTrue(result["why"], label)
        # a report that holds only some of the tests: those pass, the rest is missing, and the run is incomplete
        self.seam.report = b'<testsuites><testcase name="handler-answers" classname="test"/></testsuites>'
        self.assertEqual(self.seams(), 0)
        result = self.result(len(cases) + 1)
        self.assertTrue(result["files"]["tg-grammy-handler-smoke.test.ts"]["passed"])
        self.assertFalse(result["files"]["tg-grammy-stars-precheckout.test.ts"]["passed"])
        self.assertEqual((result["complete"], result["summary"]["missing"]), (False, 10))

    def test_a_timeout_a_guard_refusal_and_a_container_that_is_not_confirmed_gone_pass_nothing(self):
        self.seam.report = junit("junit-node-ok.xml")
        self.seam.answer = lambda inner: (124, b"", b"")
        self.assertEqual(self.seams(), 4)
        self.assertEqual(self.result(1)["status"], "timeout")
        self.seam.answer = lambda inner: (0, b"", b"")
        self.seam.rm_code = 1
        self.assertEqual(self.seams(), 4)
        result = self.result(2)
        self.assertEqual((result["status"], result["complete"]), ("not_cleaned", False))
        self.assertFalse(any(row["passed"] for row in result["files"].values()))                                       # a report a container could still be writing is never read
        self.assertTrue(all(t["outcome"] == "missing" for row in result["files"].values() for t in row["tests"].values()))
        self.seam.answer = lambda inner: (123, b"", b"")
        self.seam.rm_code = 0
        self.assertEqual(self.seams(), 4)
        self.assertEqual(self.result(3)["status"], "failed")

    def test_the_junit_text_and_the_logs_are_hostile_and_cleaned_before_they_are_stored(self):                         # PF-28
        hostile = (b'<testsuites><testcase name="handler-answers" classname="test"><failure message="boom \xc2\x9b31m red \xe2\x80\xae evil \xe2\x80\x8b zero \xc2\x9d52;c;QUJD end &lt;U+0041&gt;" type="x"/>'
                   b'</testcase></testsuites>')
        self.seam.report = hostile
        self.seam.answer = lambda inner: (1, ("log \x1b]52;c;QUJD\x07 \x1b[31mred\x1b[0m \x9b31m \u202e end\n").encode("utf-8"), b"err \x1b]8;;http://x.example.test\x07link\x1b]8;;\x07\n")
        self.assertEqual(self.seams("--case", "handler-smoke"), 0, self.err.getvalue())
        text = (self.run_dir / "telegram/seams/1/result.json").read_text()
        for forbidden in (ESC, BEL, "\x9b", "\x9d", "\u202e", "\u200b"):
            self.assertNotIn(forbidden, text)
        result = self.result()
        message = result["files"]["tg-grammy-handler-smoke.test.ts"]["tests"]["handler-answers"]["message"]
        self.assertIn("boom", message)
        self.assertIn("<U+202E>", message)                                                                            # a hidden character becomes a visible token
        self.assertIn("<U+200B>", message)
        self.assertIn("OSC52", result["stdout"].replace("<OSC52", "OSC52"))
        quarantine = self.run_dir / "telegram/quarantine"
        self.assertEqual(sorted(p.name for p in quarantine.iterdir()), ["seams-1.raw", "seams-1.xml"])
        for p in quarantine.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)                                                   # the raw bytes are only here, never printed
        self.assertIn(b"\x1b]52", (quarantine / "seams-1.raw").read_bytes())
        self.assertNotIn("seams-1", self.out.getvalue().replace("/seams/1/", ""))
        self.seams("--case", "handler-smoke")
        self.assertEqual(sorted(p.name for p in quarantine.iterdir()), ["seams-1.raw", "seams-1.xml", "seams-2.raw", "seams-2.xml"])    # a second run never writes over the first

    def test_the_junit_parser_reads_a_pytest_report_and_the_names_of_the_plugin_only(self):
        report = tg_cmd.parse_junit(junit("junit-pytest-bad.xml").decode(), "aiogram")
        self.assertEqual({t for t, r in report.items() if r["outcome"] == "fail"}, {"callback-data-bytes", "stars-rejects-mismatch", "stars-idempotent-charge", "stars-foreign-payer"})
        self.assertEqual(report["handler-answers"], {"outcome": "pass", "message": ""})
        self.assertEqual(tg_cmd.parse_junit(junit("junit-pytest-ok.xml").decode(), "aiogram").keys(), set(i for ids in tg_gen.TEST_IDS.values() for i in ids))
        self.assertEqual(tg_cmd.parse_junit('<testsuites><testcase name="test_handler_answers"><failure message="QA-CONTRACT: x"/></testcase><testcase name="test_other"><failure message="y"/></testcase></testsuites>', "python-telegram-bot"),
                         {"handler-answers": {"outcome": "error", "message": "QA-CONTRACT: x"}})                        # a test of the project's own is not ours
        self.assertEqual(tg_cmd.parse_junit('<testsuites><testcase name="handler-answers"><failure message="a"/></testcase><testcase name="handler-answers"/></testsuites>', "grammy")["handler-answers"]["outcome"], "fail")   # the worst of two wins
        with self.assertRaises(ValueError):
            tg_cmd.parse_junit('<!DOCTYPE x><testsuites/>', "grammy")

    def test_the_runner_follows_the_rules_of_a_scope_run_and_must_read_the_tests_and_write_the_report(self):
        for tail in (("sh", "-c", "node --test"), ("bash", "-c", "x"), ("python3", "-c", "import os"), ("node", "-e", "1")):
            self.assertEqual(self.seams(tail=tail + ("/qa/tests", "/scratch/out/junit.xml")), 4, tail)                  # no shell, no code string (`target_run.Launch` / `targets.parse_launch`)
        self.assertEqual(self.seam.runs, [])
        self.assertEqual(self.seams(tail=("node", "--test")), 2)                                                          # it names neither the tests nor the report
        self.assertEqual(self.seams(tail=("node", "--test", "/qa/tests/x.test.ts")), 2)
        self.assertEqual(self.seams(tail=("", "--test", "/qa/tests", "/scratch/out/junit.xml")), 4)
        self.assertEqual(self.seam.runs, [])
        self.seam.report = junit("junit-pytest-ok.xml")
        own = ("python3", "-m", "pytest", "-p", "no:cacheprovider", "--junitxml=/scratch/out/junit.xml", "/qa/tests")
        self.assertEqual(self.seams(tail=own, framework="aiogram"), 0, self.err.getvalue())
        inner = self.seam.runs[-1]
        index = [i for i, a in enumerate(inner) if a.startswith("--entrypoint=")][0]
        self.assertEqual((inner[index], inner[index + 2:]), ("--entrypoint=python3", list(own[1:])))
        env = {inner[i + 1].split("=", 1)[0]: inner[i + 1].split("=", 1)[1] for i, a in enumerate(inner) if a == "-e" and "=" in inner[i + 1]}
        self.assertEqual((env["QA_BOT_MODULE"], env["PYTHONPATH"], env["PYTHONDONTWRITEBYTECODE"]), ("app.bot", "/project", "1"))

    def test_the_default_runner_of_each_framework_reads_its_files_and_writes_the_report(self):
        names = ["a.py", "b.py"]
        for framework in PYTHON:
            words = tg_cmd.default_runner(framework, names)
            self.assertEqual(words[:3], ["python3", "-m", "pytest"])
            self.assertIn("--junitxml=/scratch/out/junit.xml", words)
            self.assertEqual(words[-2:], ["/qa/tests/a.py", "/qa/tests/b.py"])
            tg_cmd.check_runner(words)
        for framework in TYPESCRIPT:
            words = tg_cmd.default_runner(framework, names)
            self.assertEqual(words[:2], ["node", "--test"])
            tg_cmd.check_runner(words)
        self.assertEqual(tg_cmd.seam_env("aiogram", "app.bot", "src")["PYTHONPATH"], "/project/src")
        self.assertNotIn("PYTHONPATH", tg_cmd.seam_env("grammy", "/project/x.ts", "."))

    def test_the_module_the_target_and_the_source_root_are_checked(self):
        for module in ("../x.ts", "/etc/passwd", "src//bot.ts", ".deep-qa/scope.yml", "src/missing.ts", "src", "a b.ts", "src/bot.ts\n", "", "x" * 300):
            self.assertEqual(self.seams(module=module), 2, repr(module))
        os.symlink(str(self.root / "README.md"), str(self.root / "src/linked.ts"))
        self.assertEqual(self.seams(module="src/linked.ts"), 2)                                                            # a link is not followed
        for module in ("app-bot", "app..bot", "../bot", "app/bot", "1app", "app.bot;x"):
            self.assertEqual(self.seams(framework="aiogram", module=module), 2, module)
        for root in ("..", "/etc", "a/../b", "a b"):
            self.assertEqual(self.seams("--source-root", root, framework="aiogram"), 2, root)
        self.assertEqual(self.seams("--target", "bot:@other_bot"), 2)
        self.assertEqual(self.seams("--target", "cli:demo_bot"), 2)
        self.assertEqual(self.seams("--timeout", "1"), 2)
        self.assertEqual(self.seam.runs, [])
        self.assertEqual(tg_cmd.check_module("grammy", "src/bot.ts"), "/project/src/bot.ts")
        self.assertEqual(tg_cmd.check_module("aiogram", "app.bot"), "app.bot")

    def test_a_dropped_case_is_not_run_and_no_case_at_all_is_refused(self):
        values = self.root / "values.json"
        values.write_text(json.dumps({"start_text": "a\nb"}))
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams("--values", "values.json", "--case", "handler-smoke"), 4)
        self.assertEqual(self.seam.runs, [])
        self.assertIn("handler-smoke was not written", self.err.getvalue())
        self.assertEqual(self.seams("--values", "values.json", "--case", "handler-smoke", "--case", "callback-data-length"), 0, self.err.getvalue())
        self.assertEqual(sorted(self.seam.mounts["tests"]), ["tg-grammy-callback-data-length.test.ts"])
        self.assertEqual(sorted(self.result()["files"]), ["tg-grammy-callback-data-length.test.ts"])

    def test_dry_run_prints_the_guard_command_and_changes_nothing_on_disk(self):
        self.assertEqual(self.seams("--dry-run"), 0, self.err.getvalue())
        printed = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(len(printed), 1)
        self.assertEqual((printed[0][printed[0].index("--class") + 1], printed[0][printed[0].index("--surface") + 1]), ("mutate", "telegram"))
        self.assertIn("%s:/qa/tests:ro" % (self.run_dir / "telegram/tests"), printed[0])
        self.assertEqual(self.seam.calls, [])
        for name in ("tests", "scratch", "seams", "quarantine"):
            self.assertFalse((self.run_dir / "telegram" / name).exists(), name)
        self.assertEqual(self.notes, [])

    def test_no_token_reaches_argv_the_environment_or_the_result_and_the_module_is_the_one_variable(self):
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams("--case", "handler-smoke"), 0)
        inner = self.seam.runs[-1]
        flat = " ".join(inner)
        self.assertNotIn(tg_gen.FAKE_TOKEN, flat)
        self.assertNotIn("111111:", flat)
        names = {inner[i + 1].split("=", 1)[0] for i, a in enumerate(inner) if a == "-e"}
        self.assertEqual(names - {"HOME"}, {"DO_NOT_TRACK", "QA_BOT_MODULE", "NO_COLOR", "CI"})
        self.assertFalse([n for n in names if re.search(r"TOKEN|SECRET|KEY|PASSWORD", n)])

    def test_a_second_run_clears_the_first_and_a_container_left_behind_is_removed_before_anything_starts(self):
        self.seam.report = junit("junit-node-ok.xml")
        self.assertEqual(self.seams("--case", "handler-smoke"), 0)
        self.assertEqual(self.seam.events[0], "rm")                                                                       # the one fixed name is cleared first
        self.assertEqual(self.seam.rm[0], "qa-%s-seams" % RUN)
        before = self.seam.mounts["tests"]
        (self.run_dir / "telegram/tests/stale.test.ts").write_text("old")
        self.assertEqual(self.seams("--case", "callback-data-length"), 0)
        self.assertEqual(sorted(self.seam.mounts["tests"]), ["tg-grammy-callback-data-length.test.ts"])                  # what the first run left is gone
        self.assertEqual(self.seam.mounts["scratch_entries"], ["out"])
        self.assertEqual(self.result(2)["n"], 2)
        self.assertEqual(sorted(before), ["tg-grammy-handler-smoke.test.ts"])
        self.assertEqual(self.main("down", "--run", RUN), 0)


# ---------------------------------------------------------------- fix round 1

HEURISTIC = "(no delivery_marker: any send counts as a delivery)"
FAKE_JS = """
const mode = process.env.QA_FAKE_MODE;                      // "bad": the three misbehaviours, "good": none
const seen = new Set();
let counter = 0;
let transmit = null;
async function behave(update) {
  const send = (method, payload) => transmit(method, payload);
  if (update.pre_checkout_query) {
    await send("answerPreCheckoutQuery", { pre_checkout_query_id: update.pre_checkout_query.id, ok: true });
    if (mode === "bad") await send("sendMessage", { chat_id: update.pre_checkout_query.from.id, text: "processing" });
    return;
  }
  const message = update.message;
  const payment = message && message.successful_payment;
  if (!payment) {
    if (message && message.text === "/paysupport") await send("sendMessage", { chat_id: message["from"]["id"], text: "support" });
    return;
  }
  const user = message["from"]["id"];
  if (user !== 424242) {
    if (mode === "bad") await send("sendMessage", { chat_id: user, text: "this order is not yours" });
    return;
  }
  if (seen.has(payment.telegram_payment_charge_id)) {
    if (mode === "bad") await send("sendMessage", { chat_id: user, text: "delivered again key-" + (++counter) });
    return;
  }
  seen.add(payment.telegram_payment_charge_id);
  await send("sendMessage", { chat_id: user, text: "delivered key-0" });
}
"""
FAKE_GRAMMY = FAKE_JS + """
let transformer = null;
transmit = (method, payload) => transformer(null, method, payload);
export const bot = { api: { config: { use(t) { transformer = t; } } }, set botInfo(value) {}, async handleUpdate(update) { await behave(update); } };
"""
FAKE_TELEGRAF = FAKE_JS + """
class Telegram { async callApi() { return true; } }
const telegram = new Telegram();
transmit = (method, payload) => Telegram.prototype.callApi.call(telegram, method, payload);
export const bot = { telegram, set botInfo(value) {}, async handleUpdate(update) { await behave(update); } };
"""


def fake_python(framework):
    """Stand-in modules for the framework the generated Python file imports, so its test functions can be called against a fake bot with no framework installed."""
    import types

    def module(name, **attributes):
        found = types.ModuleType(name)
        found.__dict__.update(attributes)
        return found

    class Skipped(Exception):
        pass

    def skip(reason):
        raise Skipped(reason)

    base = type("Base", (), {"__init__": lambda self, *a, **k: None})
    stubs = {"pytest": module("pytest", skip=skip)}
    if framework == "aiogram":
        stubs.update({"aiogram": module("aiogram", Bot=base, Dispatcher=base), "aiogram.client": module("aiogram.client"), "aiogram.client.session": module("aiogram.client.session"),
                      "aiogram.client.session.base": module("aiogram.client.session.base", BaseSession=base), "aiogram.client.telegram": module("aiogram.client.telegram", TelegramAPIServer=base),
                      "aiogram.types": module("aiogram.types", Update=base)})
    else:
        stubs.update({"telegram": module("telegram", Update=base), "telegram.ext": module("telegram.ext", ApplicationBuilder=base), "telegram.request": module("telegram.request", BaseRequest=base)})
    return stubs


def fake_bot_feed(namespace, bad):
    """The `feed` a fake bot gives a generated Python file: the same behaviour as the JavaScript fake (a repeat that is delivered again with a fresh key, a polite refusal to a foreign payer, a
    "processing" message before the payment)."""
    state = {"seen": set(), "n": 0}

    def send(method, **payload):
        namespace["CALLS"].append({"method": method, "payload": payload})

    def feed(update):
        if "pre_checkout_query" in update:
            query = update["pre_checkout_query"]
            send("answerPreCheckoutQuery", pre_checkout_query_id=query["id"], ok=True)
            if bad:
                send("sendMessage", chat_id=query["from"]["id"], text="processing")
            return
        message = update["message"]
        payment = message.get("successful_payment")
        if payment is None:
            if message.get("text") == "/paysupport":
                send("sendMessage", chat_id=message["from"]["id"], text="support")
            return
        user = message["from"]["id"]
        if user != namespace["USER_ID"]:
            if bad:
                send("sendMessage", chat_id=user, text="this order is not yours")
            return
        if payment["telegram_payment_charge_id"] in state["seen"]:
            if bad:
                state["n"] += 1
                send("sendMessage", chat_id=user, text="delivered again key-%d" % state["n"])
            return
        state["seen"].add(payment["telegram_payment_charge_id"])
        send("sendMessage", chat_id=user, text="delivered key-0")
    return feed


class DeliveryChecks(unittest.TestCase):
    """The three delivery checks (behaviours 3, 4 and 6) against a fake bot: the repeat that comes back with a fresh key is caught, and a failure without a marker says the heuristic is in force."""

    TESTS = ("stars-delivers-only-on-payment", "stars-idempotent-charge", "stars-foreign-payer")
    VALUES = {"payload": "order:1", "amount": 50}

    def run_python(self, framework, bad, marker):
        """The generated file's tests against a fake bot, in a thread of their own: the file makes an event loop and sets it, and a thread keeps that out of every other test of the process."""
        import threading
        values = dict(self.VALUES, delivery_marker=marker)
        text = next(iter(tg_gen.generate(framework, "stars-successful-payment", values).values()))
        result = {}

        failed = []

        def work():
            try:
                namespace = {"__name__": "generated"}
                with mock.patch.dict("sys.modules", fake_python(framework)):
                    exec(compile(text, "generated", "exec"), namespace)
                namespace["LOOP"].close()
                namespace["feed"] = fake_bot_feed(namespace, bad)
                for test_id in self.TESTS:
                    try:
                        namespace[tg_gen.test_name(framework, test_id)]()
                        result[test_id] = None
                    except AssertionError as exc:
                        result[test_id] = str(exc)
            except BaseException as exc:                                    # the cause is shown by the test, not an empty result
                failed.append(exc)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(60)
        self.assertFalse(thread.is_alive())
        if failed:
            raise failed[0]
        self.assertEqual(sorted(result), sorted(self.TESTS))
        return result

    def run_node(self, framework, bad, marker):
        node = require_node(self)
        values = dict(self.VALUES, delivery_marker=marker)
        (name, text), = tg_gen.generate(framework, "stars-successful-payment", values).items()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / name).write_text(text, encoding="utf-8")
            (folder / "fake.mjs").write_text(FAKE_GRAMMY if framework == "grammy" else FAKE_TELEGRAF, encoding="utf-8")
            code, _out, err = spawn([node, "--test", "--test-reporter=junit", "--test-reporter-destination=report.xml", name], cwd=folder, timeout=120,
                                    env={"PATH": os.environ.get("PATH", ""), "QA_BOT_MODULE": str(folder / "fake.mjs"), "QA_FAKE_MODE": "bad" if bad else "good"})
            self.assertTrue((folder / "report.xml").exists(), err[-300:])                                          # the probe said this node runs the file: a missing report is a failure
            xml = (folder / "report.xml").read_text(encoding="utf-8")
        found = {}
        for test_id in self.TESTS:
            row = tg_cmd.parse_junit(xml, framework).get(test_id)
            self.assertIsNotNone(row, (framework, test_id))
            found[test_id] = None if row["outcome"] == "pass" else row["message"]
        return found

    def runs(self):
        for framework in PYTHON:
            yield framework, lambda bad, marker, framework=framework: self.run_python(framework, bad, marker)
        for framework in TYPESCRIPT:
            yield framework, lambda bad, marker, framework=framework: self.run_node(framework, bad, marker)

    def test_a_repeat_with_a_fresh_key_is_a_double_delivery_with_a_marker_and_without_one(self):
        for framework, run in self.runs():
            for marker in ("delivered", None):
                found = run(True, marker)
                self.assertIsNotNone(found["stars-idempotent-charge"], (framework, marker))                          # the old check compared the texts, which differ by the key, and passed
                self.assertIn("delivered again", found["stars-idempotent-charge"])
                self.assertIsNone(run(False, marker)["stars-idempotent-charge"], (framework, marker))                 # an honest bot is never failed by it

    def test_without_a_marker_a_polite_refusal_or_a_processing_message_fails_and_the_failure_text_says_why(self):
        for framework, run in self.runs():
            found = run(True, None)
            for test_id in ("stars-delivers-only-on-payment", "stars-foreign-payer", "stars-idempotent-charge"):
                self.assertIsNotNone(found[test_id], (framework, test_id))
                self.assertIn(HEURISTIC, found[test_id], (framework, test_id))
            self.assertEqual(run(False, None), dict.fromkeys(self.TESTS))                                                # a bot that stays silent passes all three

    def test_with_a_marker_the_same_messages_are_no_delivery_and_a_failure_does_not_claim_the_heuristic(self):
        for framework, run in self.runs():
            found = run(True, "delivered")
            self.assertIsNone(found["stars-delivers-only-on-payment"], framework)
            self.assertIsNone(found["stars-foreign-payer"], framework)
            self.assertNotIn(HEURISTIC, found["stars-idempotent-charge"])                                                # the marker is in force: the check is exact
            self.assertEqual(run(False, "delivered"), dict.fromkeys(self.TESTS))

    def test_every_framework_names_the_heuristic_in_each_of_the_three_checks(self):
        for framework in FRAMEWORKS:
            text = next(iter(tg_gen.generate(framework, "stars-successful-payment").values()))
            self.assertIn(HEURISTIC, text)
            self.assertEqual(text.count("HEURISTIC"), 1 + 5, framework)                                                      # defined once, appended to the five messages of the three checks


class MaskerAndContract(Base):
    def test_no_generated_file_is_changed_by_the_secret_masker(self):                                                  # codify refuses a file the masker would change
        import masking
        count = 0
        for framework, case, text in every_file():
            self.assertEqual(masking.mask_text_keep_refs(text), text, (framework, case))
            count += 1
        self.assertEqual(count, len(FRAMEWORKS) * len(tg_gen.CASES))
        self.assertNotEqual(masking.mask_text_keep_refs('FAKE_TOKEN = "%s"' % tg_gen.FAKE_TOKEN), 'FAKE_TOKEN = "%s"' % tg_gen.FAKE_TOKEN)       # the check can fail: the name the masker dislikes is changed

    def test_a_contract_error_of_a_pytest_framework_is_an_error_and_makes_the_run_incomplete_never_a_failure(self):
        for framework, name in (("aiogram", "junit-pytest-contract-aiogram.xml"), ("python-telegram-bot", "junit-pytest-contract-ptb.xml")):
            report = tg_cmd.parse_junit(junit(name).decode(), framework)
            self.assertEqual({t: r["outcome"] for t, r in report.items()}, {"stars-answers-in-time": "error", "stars-rejects-mismatch": "error"}, framework)
            self.assertRegex(report["stars-answers-in-time"]["message"], r"^test_tg_\w+\.ContractError: QA-CONTRACT:")             # the class name stands in front, as pytest writes it
        # a whole run: every test is in the report, one of them a contract error, and the run is incomplete for that alone
        ok = junit("junit-pytest-ok.xml").decode()
        error = re.search(r'<failure message="[^"]*">', junit("junit-pytest-contract-aiogram.xml").decode()).group(0)
        done = re.sub(r'(<testcase classname="test_tg_aiogram_stars_precheckout" name="test_stars_answers_in_time" time="[^"]*") />', lambda m: m.group(1) + ">" + error + "</failure></testcase>", ok)
        self.assertNotEqual(done, ok)
        self.seam.report = done.encode()
        self.assertEqual(self.seams(framework="aiogram"), 0, self.err.getvalue())
        result = self.result()
        self.assertEqual(result["summary"], {"pass": 10, "fail": 0, "skip": 0, "error": 1, "missing": 0})
        self.assertFalse(result["complete"])
        row = result["files"]["test_tg_aiogram_stars_precheckout.py"]
        self.assertEqual((row["tests"]["stars-answers-in-time"]["outcome"], row["tests"]["stars-answers-in-time"]["contract"], row["passed"]), ("error", True, False))
        self.assertTrue(result["files"]["test_tg_aiogram_handler_smoke.py"]["passed"])
        # a message that only mentions the prefix, or a genuine assertion, stays a failure of the bot
        for message in ("AssertionError: the bot said QA-CONTRACT: x", "test_x.ContractError something QA-CONTRACT: x", "QA-CONTRACT x", "a b: QA-CONTRACT: x"):
            xml = '<testsuites><testcase name="test_handler_answers"><failure message="%s"/></testcase></testsuites>' % message
            self.assertEqual(tg_cmd.parse_junit(xml, "aiogram")["handler-answers"]["outcome"], "fail", message)
        for message in ("QA-CONTRACT: x", "ContractError: QA-CONTRACT: x", "mod_1.sub.ContractError: QA-CONTRACT: x"):
            xml = '<testsuites><testcase name="test_handler_answers"><failure message="%s"/></testcase></testsuites>' % message
            self.assertEqual(tg_cmd.parse_junit(xml, "aiogram")["handler-answers"]["outcome"], "error", message)

    def test_a_test_of_the_projects_own_with_the_same_name_cannot_fill_a_missing_test_of_ours(self):
        ours = '<testcase classname="test_tg_aiogram_handler_smoke" name="test_handler_answers"/>'
        theirs = '<testcase classname="tests.test_orders" name="test_handler_answers"/>'
        self.assertEqual(tg_cmd.parse_junit("<testsuites>%s</testsuites>" % theirs, "aiogram"), {})                      # its report names its module: it is not ours
        self.assertEqual(tg_cmd.parse_junit("<testsuites>%s</testsuites>" % ours, "aiogram")["handler-answers"]["outcome"], "pass")
        failing = '<testcase classname="tests.test_orders" name="test_handler_answers"><failure message="x"/></testcase>'
        self.assertEqual(tg_cmd.parse_junit("<testsuites>%s%s</testsuites>" % (ours, failing), "aiogram")["handler-answers"]["outcome"], "pass")      # nor can it fail ours
        for attribute in ('file="/qa/tests/tg-grammy-handler-smoke.test.ts"', 'file="tg-grammy-handler-smoke.test.ts"'):
            self.assertEqual(tg_cmd.parse_junit('<testsuites><testcase name="handler-answers" classname="test" %s/></testsuites>' % attribute, "grammy")["handler-answers"]["outcome"], "pass")
        self.assertEqual(tg_cmd.parse_junit('<testsuites><testcase name="handler-answers" classname="test" file="/project/tests/orders.test.ts"/></testsuites>', "grammy"), {})
        self.assertEqual(tg_cmd.parse_junit('<testsuites><testcase name="handler-answers" classname="test"/></testsuites>', "grammy")["handler-answers"]["outcome"], "pass")        # node:test names no file here
        # through a whole run: the project's test of the same name leaves ours missing, and the run is incomplete
        report = ('<testsuites>%s</testsuites>' % theirs).encode()
        self.seam.report = report
        self.assertEqual(self.seams(framework="aiogram"), 4)
        result = self.result()
        self.assertEqual(result["files"]["test_tg_aiogram_handler_smoke.py"]["tests"]["handler-answers"]["outcome"], "missing")
        self.assertFalse(any(row["passed"] for row in result["files"].values()))


class SmallFixes(unittest.TestCase):
    def test_the_variable_that_names_the_bot_module_cannot_be_the_variable_the_test_writes_its_token_to(self):
        for name in ("QA_BOT_MODULE", "qa_bot_module"):
            built = tg_gen.build("grammy", "handler-smoke", {"bot_env": name})
            self.assertEqual(built.files == {}, name == "QA_BOT_MODULE", name)
        built = tg_gen.build("grammy", "handler-smoke", {"bot_env": "QA_BOT_MODULE"})
        self.assertIn("bot_env", built.notes[0])
        self.assertIn("bot module", built.notes[0])
        self.assertEqual(len(tg_gen.generate("aiogram", "handler-smoke", {"bot_env": "QA_BOT_MODULES"})), 1)

    def test_the_output_folder_is_made_0700_whatever_the_umask_and_a_wider_folder_is_narrowed(self):
        with tempfile.TemporaryDirectory() as base:
            old = os.umask(0)
            try:
                fresh = Path(base) / "a" / "b"
                tg_gen.write_files(fresh, {"x.txt": "1"})
                self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o700)
                wide = Path(base) / "wide"
                wide.mkdir(mode=0o777)
                os.chmod(wide, 0o777)
                tg_gen.write_files(wide, {"y.txt": "2"})
                self.assertEqual(stat.S_IMODE(wide.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((wide / "y.txt").stat().st_mode), 0o600)
            finally:
                os.umask(old)

    def test_the_reference_states_the_three_limits_of_a_result_and_the_public_webhook_path(self):
        text = " ".join(reference("frameworks.md").split())
        for needle in ("`Updater.start_webhook(secret_token=...)`", "private `_validate_post`", "A bot that prints `QA-CONTRACT:` itself can only make its own run incomplete, never a pass",
                       "can write `/scratch/out/junit.xml` itself", "so its own report is not trusted beyond the oracles", "node:test names none"):
            self.assertIn(needle, text)
        self.assertIn("(no delivery_marker: any send counts as a delivery)", reference("stars.md"))


class NodeProbe(unittest.TestCase):
    """The tests that start node run only where node runs TypeScript: a node that does not is a skip that names its version, never a failure."""

    def stub(self, folder, body):
        path = Path(folder) / "node"
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def with_path(self, folder):
        return mock.patch.dict(os.environ, {"PATH": "%s%s%s" % (folder, os.pathsep, os.environ.get("PATH", ""))})

    OLD_NODE = """case "$1" in
  --version) echo v18.20.8 ;;
  --test) for last; do :; done; printf '<testsuites><testcase name="%s" classname="test"><failure message="SyntaxError"/></testcase></testsuites>' "$last" > report.xml; exit 1 ;;
  *) echo "SyntaxError: Unexpected token ':'" >&2; exit 1 ;;
esac
"""

    def test_a_node_that_cannot_run_typescript_is_skipped_with_its_version_and_not_failed(self):
        with tempfile.TemporaryDirectory() as folder:
            self.stub(folder, self.OLD_NODE)
            with self.with_path(folder):
                _NODE_PROBES.clear()
                try:
                    node, version, reason = node_probe()
                    self.assertEqual((node, version), (str(Path(folder) / "node"), "v18.20.8"))
                    self.assertIn("v18.20.8", reason)
                    with self.assertRaises(unittest.SkipTest) as raised:
                        require_node(self)
                    self.assertIn("v18.20.8", str(raised.exception))
                    # the three tests that start node skip too, with a stub that even writes a report with one failing test case named after the file
                    checks = DeliveryChecks("test_a_repeat_with_a_fresh_key_is_a_double_delivery_with_a_marker_and_without_one")
                    for framework in TYPESCRIPT:
                        with self.assertRaises(unittest.SkipTest):
                            checks.run_node(framework, True, None)
                    with self.assertRaises(unittest.SkipTest):
                        Seams("test_the_typescript_byte_check_runs_and_counts_bytes").test_the_typescript_byte_check_runs_and_counts_bytes()
                finally:
                    _NODE_PROBES.clear()

    def test_a_node_that_runs_typescript_passes_the_probe_and_no_node_is_a_skip_too(self):
        with tempfile.TemporaryDirectory() as folder:
            self.stub(folder, 'case "$1" in\n  --version) echo v22.23.2 ;;\n  *) echo 1 ;;\nesac\n')
            with self.with_path(folder):
                _NODE_PROBES.clear()
                try:
                    node, version, reason = node_probe()
                    self.assertEqual((version, reason), ("v22.23.2", None))
                    self.assertEqual(require_node(self), node)
                finally:
                    _NODE_PROBES.clear()
        with tempfile.TemporaryDirectory() as empty, mock.patch.dict(os.environ, {"PATH": empty}):
            _NODE_PROBES.clear()
            try:
                self.assertEqual(node_probe()[0], None)
                with self.assertRaises(unittest.SkipTest) as raised:
                    require_node(self)
                self.assertIn("no node", str(raised.exception))
            finally:
                _NODE_PROBES.clear()

    def test_a_timeout_kills_the_whole_process_group_and_leaves_no_child(self):
        """The grandchild holds no pipe and outlives the shell that started it, so nothing but the group kill can end it: with the kill removed this test fails (after the shell's own 3 seconds)."""
        with tempfile.TemporaryDirectory() as folder:
            pidfile = Path(folder) / "child.pid"
            pid = None
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    spawn(["/bin/sh", "-c", "/bin/sleep 60 >/dev/null 2>&1 </dev/null & echo $! > child.pid; /bin/sleep 3"], cwd=folder, env={"PATH": "/usr/bin:/bin"}, timeout=1)
                pid = int(pidfile.read_text())
                gone = False
                for _ in range(30):                                                                                  # up to 3 seconds for the kernel to reap it
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        gone = True
                        break
                    time.sleep(0.1)
                self.assertTrue(gone, "the grandchild of the timed-out process survived")
            finally:
                if pid is not None:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, 9)                                                                              # our own child, by pid: a failing run leaves nothing behind
            code, out, _err = spawn(["/bin/sh", "-c", "echo done"], cwd=tempfile.gettempdir(), env={"PATH": "/usr/bin:/bin"}, timeout=10)
            self.assertEqual((code, out.strip()), (0, "done"))

    def test_the_event_loop_state_of_the_process_is_the_same_after_the_fake_bot_runs(self):
        """The generated file makes an event loop and sets it. Run in the main thread that leaves the policy with a loop set (or, once closed and unset, with `_set_called` true so that `get_event_loop()` raises):
        both are compared, so the old form of `run_python` fails here."""
        import asyncio
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            policy = asyncio.get_event_loop_policy()                                                                 # the private reads stay inside this filter
            before = (getattr(policy._local, "_loop", None), getattr(policy._local, "_set_called", None))
            DeliveryChecks("test_a_repeat_with_a_fresh_key_is_a_double_delivery_with_a_marker_and_without_one").run_python("aiogram", True, None)
            after = (getattr(policy._local, "_loop", None), getattr(policy._local, "_set_called", None))
            self.assertEqual(after, before)


class Registration(unittest.TestCase):
    def test_the_two_scripts_are_wrappers_not_importers_and_the_results_reader_is_listed_for_its_own_task(self):
        for name in ("tg_gen", "tg_cmd"):
            self.assertNotIn(name + ".py", tools.READ_ONLY_SCRIPTS)
            self.assertFalse(any(path.endswith("/" + name + ".py") for path in tools.IMPORTER_PATHS))
        self.assertIn("skills/telegram-qa/scripts/tg_results.py", tools.IMPORTER_PATHS)

    def test_the_new_scripts_have_parsers_in_the_documentation_test(self):
        import test_docs
        self.assertIn("tg_gen.py", test_docs.PARSERS)
        self.assertIn("tg_cmd.py", test_docs.PARSERS)

    def test_the_templates_are_a_fixed_set_with_one_file_per_framework(self):
        folder = PLUGIN / "skills/telegram-qa/assets/telegram/templates"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted(("grammy.test.ts.tmpl", "aiogram_test.py.tmpl", "ptb_test.py.tmpl", "telegraf.test.ts.tmpl")))
        self.assertEqual(sorted(tg_gen.TEMPLATE_FILES.values()), sorted(p.name for p in folder.iterdir()))
        for framework in FRAMEWORKS:
            parts = tg_gen.sections(framework)
            self.assertEqual(set(parts), {"header", "harness", "stars", *("case " + c for c in tg_gen.CASES)})
            for case in tg_gen.CASES:
                ids = tg_gen.TEST_IDS[case]
                text = "\n".join(parts[name] for name in tg_gen.CASE_SECTIONS[case])
                for test_id in ids:
                    self.assertEqual(text.count('test("%s"' % test_id) + text.count("def %s(" % tg_gen.test_name(framework, test_id)), 1, (framework, test_id))
        with mock.patch.object(tg_gen, "_template_text", return_value="//@@ begin a\n//@@ begin b\n//@@ end b\n//@@ end a\n"):
            with self.assertRaises(tg_gen.TemplateError):
                tg_gen.sections("grammy")
        with mock.patch.object(tg_gen, "_template_text", return_value="stray text\n"):
            with self.assertRaises(tg_gen.TemplateError):
                tg_gen.sections("grammy")


if __name__ == "__main__":
    unittest.main()
