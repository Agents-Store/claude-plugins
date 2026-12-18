"""Plan 5, task 20: the Telegram surface of stack-deep-qa on this machine. Two classes.

**The offline class** always runs under `DEEP_QA_LIVE=1`: the relay in `record` mode (no outbound traffic, no SOCKS), a seeded pair of aiogram 3.34.0 bots as Compose services (`fixtures/tg_bot_clean`, `fixtures/tg_bot_buggy`)
that read their Bot API root from `TG_API_ROOT`, layer 1 (the framework seams, in the bot's own runner with no network), layer 2 (the HTTP cases, started in a labelled container on the run's internal network because
nothing here publishes a port) and the static rules R1 to R7 on all four frameworks' fixtures. Nothing opens a port on this machine: no `-p`, no host network, no listener, no publisher (`publish.py`).

**The forward relay's own refusals** (`ForwardRelay`, offline: no byte leaves the machine) run with the offline class: the relay in forward mode on its two networks, a probe container on the bot's network, one on the
driver's, and `docker exec` in the relay. It shows that the relay refuses a foreign bot token (and every token before a bot is bound), and that the SOCKS port is open on the driver's network and not on the bot's.

**The test-DC class** is parked (plan 6, task 4): Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026, so the public plugin cannot sign a test account up and every test of the class
skips with `PARKED_REASON`, whatever the environment holds. The bodies stay for a driver that can, and `LEARNINGS.md` records the checks as parked, never as passed. When the credential switches are not set the
skip says that first (`pending_reason`), then the parked reason.

With `DEEP_QA_LIVE_RECORD=1` the outputs that answer an UNVERIFIED item are written to `tests/fixtures/telegram/live/` through `record.py`.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import mcp_cli_live as L  # noqa: E402
import tg_live as T  # noqa: E402
from helpers import TGQA, DEEPQA, WEBQA  # noqa: E402
import provision  # noqa: E402

BOT_ID = re.compile(r"/bot\d+:")
STAMP = re.compile(r'"t": ?"[^"]+"')


def rec(name: str, text: str) -> None:
    harness.record("telegram", name, text)


def dumps(value: object) -> str:
    return json.dumps(value, indent=2) + "\n"


def read(path: Path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def stable_log(text: str) -> str:
    """A relay log as a fixture: the bot id of the run and the clock become fixed demo values (the token is masked by the relay itself)."""
    return STAMP.sub('"t":"2026-12-16T00:00:00Z"', BOT_ID.sub("/bot111111:", text))


def trimmed(doc: dict, *drop: str) -> dict:
    return {key: value for key, value in doc.items() if key not in drop}


PARKED = True                                                                                    # the one switch that resumes the class, when an account can be made again
PARKED_REASON = ("Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026; live checks go through a driver bound to `~~tg-user` "
                 "(parked 2026-12-17; sources: gotd/td `dcs/test.go`, mctl-telegram #854 and #987, the TDLib issue of 2026-10-26)")


def pending_reason() -> str:
    """Why the test-DC class does not run, with today's date; an empty string when it can run."""
    today = datetime.date.today().isoformat()
    if os.environ.get("DEEP_QA_LIVE_TELEGRAM") != "1":
        return "DEEP_QA_LIVE_TELEGRAM=1 is not set (the test-DC class is opt-in); recorded pending %s" % today
    missing = [name for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH") if not os.environ.get(name)]
    if missing:
        return "%s not supplied: the owner has not given the test application's api_id and api_hash; recorded pending %s" % (" and ".join(missing), today)
    return ""


# ---------------------------------------------------------------- the offline class

class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        for tool in ("python-slim", "debian-slim", "ast-grep"):
            harness.need_tool(tool)
        cls.images = {name: L.build_image(name, T.TAG) for name in ("tg_bot_clean", "tg_bot_buggy")}

    # ---- one bot, all three layers that can run here
    def drive(self, fixture: str, label: str) -> dict:
        s = T.Session(self, fixture).start()
        p = s.project
        run = p.run_id
        # the variable the fixture reads for its API root (PF-16): the override sets exactly that one, and the bot's own getMe arrived on the test path through the alias `tgrelay`
        override = (p.telegram() / "relay.override.yml").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'"(\w+)": "', override), [T.API_ROOT_VAR])
        self.assertEqual(s.attached["alias"], "tgrelay")
        getme = s.calls("getMe")
        self.assertRegex(getme[0]["path"], r"^/bot\d+:\*\*\*/test/getMe$")
        self.assertNotIn("get_me failed", s.bot_log())                      # the relay's fake getMe is a valid BotFullInfo for aiogram 3.34.0
        # the webhook, from inside the bot's own container: the harness's own probes
        none, _ = s.post_update(4001, None)
        wrong, _ = s.post_update(4002, "wrong-" + p.hook_secret[:6])
        right, _ = s.post_update(4003, p.hook_secret)
        s.wait_for_call("sendMessage", seconds=30.0)
        chats = sorted(re.search(r"chat_id=(\d+)", row["body"]).group(1) for row in s.calls("sendMessage"))
        out = {"s": s, "p": p, "status": (none, wrong, right), "chats": chats}
        # layer 1: the generated seam tests, in the bot's own image, no network
        done = p.script(TGQA / "tg_cmd.py", "seams", "--run", run, "--framework", "aiogram", "--service", "bot", "--module", "app.bot", "--source-root", ".", "--target", "bot:" + T.BOT_NAME,
                        "--case", "handler-smoke", "--case", "callback-data-length", "--case", "webhook-secret-config", timeout=900.0)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        out["seams"] = read(Path(p.json_line(done)["out"]))
        # layer 2: the plugin's own HTTP cases, started in a container on the run's network
        spec = {"schema": "deep-qa/tg-http-cases@1", "token_env": "TG_TEST_BOT_TOKEN", "user": {"id": 1001, "first_name": "Alice", "username": "alice_demo"},
                "request": {"method": "POST", "path": "/api/me", "init_data": {"in": "header", "name": "Authorization", "prefix": "tma "}, "success": {"status": [200], "contains": "\"ok\": true"}},
                "webhook": {"path": T.HOOK_PATH, "secret_env": "TG_TEST_HOOK_PHRASE", "settle_seconds": 2, "effect_methods": ["sendMessage"], "text": "/start"}}
        (p.telegram() / "http-cases.json").write_text(json.dumps(spec), encoding="utf-8")
        # a path that is not `/bot<id>:<token>/test/<method>` goes nowhere: the bot's container asks the relay for it (the production shape of getMe, a file path) and the log stays as it was
        before = len(s.records())
        refused = {}
        for name, path in (("no-test-segment", "/bot%s/getMe" % p.token), ("file-path", "/file/bot%s/test/x" % p.token)):
            code, said, err = T.exec_python(s.container(), "import urllib.request, urllib.error\ntry:\n    print(urllib.request.urlopen('http://tgrelay:%d%s', timeout=10).status)\n"
                                           "except urllib.error.HTTPError as e:\n    print(e.code)\n" % (8081, path))
            self.assertEqual(code, 0, err[-300:])
            refused[name] = int(said.strip().splitlines()[-1])
            self.assertGreaterEqual(refused[name], 400, name)
        self.assertEqual(len(s.records()), before)                                                           # nothing of it was recorded, so nothing would have gone upstream
        out["refused_paths"] = refused
        orders = dict(spec, request=dict(spec["request"], path="/api/orders"))
        (p.telegram() / "http-cases-orders.json").write_text(json.dumps(orders), encoding="utf-8")        # the hand-written check of `/api/orders` (the buggy bot's `checks.py`) gets its own case
        code, text, err = s.plugin_in_container("tg_http.py", "run", "--run", run, "--target", "bot:" + T.BOT_NAME, "--url", "http://%s:%d/" % (T.ALIAS, T.PORT), "--case", "initdata-replay",
                                               "--spec", ".deep-qa/runs/%s/telegram/http-cases-orders.json" % run)
        self.assertEqual(code, 0, err[-600:])
        out["orders_replay"] = json.loads(text.strip().splitlines()[-1])
        http = {}
        for case in ("initdata-forgery", "initdata-replay", "webhook-secret"):
            code, text, err = s.plugin_in_container("tg_http.py", "run", "--run", run, "--target", "bot:" + T.BOT_NAME, "--url", "http://%s:%d/" % (T.ALIAS, T.PORT), "--case", case)
            self.assertEqual(code, 0, (case, err[-600:]))
            http[case] = json.loads(text.strip().splitlines()[-1])
        out["http_first"] = http
        # take the relay down (a clean stop closes the log), then judge the webhook case from it
        done = s.down()
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        tail = s.log.read_text(encoding="utf-8").splitlines()[-1]
        out["log_end"] = json.loads(tail)
        judged = p.script(TGQA / "tg_http.py", "judge", "--run", run)
        self.assertEqual(judged.returncode, 0, judged.stderr[-400:])
        results = {}
        for path in sorted((p.telegram() / "http").glob("*/result.json"), key=lambda q: int(q.parent.name)):
            doc = read(path)
            if path.parent.name == str(out["orders_replay"]["n"]):
                out["orders"] = doc
                continue
            results[doc["case"]] = doc
        out["http"] = results
        done = p.script(TGQA / "tg_results.py", "candidates", "--run", run, "--dir", ".deep-qa/runs/%s/telegram" % run)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        out["candidates"] = read(Path(p.json_line(done)["out"]))
        # nothing planted is left in the run folder
        for value in p.planted:
            found = subprocess.run(["grep", "-r", "-l", "-F", "--", value, str(p.root / ".deep-qa")], capture_output=True, text=True)
            self.assertEqual(found.stdout.strip(), "", "a planted value is in the run folder (%s)" % label)
        out["log_text"] = s.log.read_text(encoding="utf-8")
        return out

    def test_offline_relay_records_the_bots_calls_and_the_seams_pass_on_the_clean_bot(self):
        out = self.drive("tg_bot_clean", "clean")
        self.assertEqual(out["status"], (401, 401, 200))                     # no header and a wrong one are refused; the right one is served
        self.assertEqual(out["chats"], ["4003"])                             # and only that update reached the Bot API: one sendMessage, for its chat
        seams = out["seams"]
        self.assertEqual((seams["status"], seams["complete"], seams["summary"]), ("ok", True, {"pass": 4, "fail": 0, "skip": 0, "error": 0, "missing": 0}))
        self.assertEqual(out["log_end"]["end"], True)                        # a clean `docker stop` of the relay closes the log
        self.assertEqual(out["log_end"]["dropped"], 0)
        for case, doc in out["http"].items():
            self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("clean", True, []), case)
        self.assertEqual((out["orders"]["status"], out["orders"]["findings"]), ("clean", []))               # `/api/orders` checks the age too
        self.assertEqual(out["candidates"]["candidates"], [])
        self.assertTrue(out["candidates"]["complete"])
        rec("relay-record-clean.jsonl", stable_log(out["log_text"]))
        rec("seams-aiogram-clean.json", dumps(trimmed(out["seams"], "stdout", "stderr", "seconds")))
        for case, doc in out["http"].items():
            rec("http-clean-%s.json" % case, dumps(doc))
        rec("http-clean-orders-replay.json", dumps(out["orders"]))
        rec("relay-refused-paths.json", dumps(out["refused_paths"]))

    def test_webhook_without_secret_and_auth_date_unchecked_are_found_on_the_buggy_bot_only(self):
        out = self.drive("tg_bot_buggy", "buggy")
        self.assertEqual(out["status"], (200, 200, 200))                     # the buggy webhook route takes any request
        self.assertEqual(out["chats"], ["4001", "4002", "4003"])
        http = out["http"]
        self.assertEqual([f["oracle"] for f in http["webhook-secret"]["findings"]], ["webhook-no-secret"])
        self.assertEqual([f["oracle"] for f in http["initdata-replay"]["findings"]], ["auth-date-unchecked"])
        self.assertEqual((http["initdata-forgery"]["status"], http["initdata-forgery"]["findings"]), ("clean", []))   # its hash check is right: only the age is missing
        for doc in http.values():
            self.assertTrue(doc["complete"])
        self.assertEqual([f["oracle"] for f in out["orders"]["findings"]], ["auth-date-unchecked"])         # the hand-written check with `!=` and no `auth_date` (`checks.py`, R2) is exercised too
        seams = out["seams"]
        self.assertEqual((seams["complete"], seams["summary"]), (True, {"pass": 3, "fail": 1, "skip": 0, "error": 0, "missing": 0}))
        self.assertEqual(seams["files"]["test_tg_aiogram_callback_data_length.py"]["tests"]["callback-data-bytes"]["outcome"], "fail")
        found = sorted({c["oracle"] for c in out["candidates"]["candidates"]})
        self.assertEqual(found, ["auth-date-unchecked", "callback-data-over-64", "tg-seam-failure", "webhook-no-secret"])
        self.assertGreaterEqual(len([c for c in out["candidates"]["candidates"] if c["oracle"] == "auth-date-unchecked"]), 2)       # one per endpoint: `/api/me` and `/api/orders`
        lengths = []
        for row in (json.loads(l) for l in out["log_text"].splitlines()):
            if row.get("method") == "sendMessage":
                markup = json.loads(parse_qs(row["body"])["reply_markup"][0])
                lengths += [len(b["callback_data"].encode("utf-8")) for r in markup["inline_keyboard"] for b in r]
        self.assertTrue(lengths and min(lengths) > 64, lengths)             # what the bot really sent, as the relay saw it: the limit is 64 bytes
        rec("relay-record-buggy.jsonl", stable_log(out["log_text"]))
        rec("seams-aiogram-buggy.json", dumps(trimmed(out["seams"], "stdout", "stderr", "seconds")))
        for case, doc in http.items():
            rec("http-buggy-%s.json" % case, dumps(doc))
        rec("http-buggy-orders-replay.json", dumps(out["orders"]))
        rec("candidates-buggy.json", dumps({"oracles": found, "count": len(out["candidates"]["candidates"]), "complete": out["candidates"]["complete"]}))

    # ---- what the pinned aiogram makes of the relay's fake answers
    def test_the_relays_fake_getme_is_a_valid_answer_for_the_pinned_aiogram_and_from_base_is_not_the_test_environment(self):
        sys.path.insert(0, str(TGQA.parent / "assets" / "telegram"))
        import relay_server
        code = (
            "import json, sys\n"
            "from aiogram import Bot\n"
            "from aiogram.client.telegram import TelegramAPIServer\n"
            "from aiogram.methods import GetMe\n"
            "returning = GetMe.__returning__\n"
            "required = [n for n, f in returning.model_fields.items() if f.is_required()]\n"
            "fake = json.loads(sys.argv[1])\n"
            "try:\n    returning.model_validate(fake); valid = True\n"
            "except Exception as error:\n    valid = [e['loc'][0] for e in error.errors()]\n"
            "root = 'http://tgrelay:8081'\n"
            "built = TelegramAPIServer(base=root + '/bot{token}/test/{method}', file=root + '/file/bot{token}/test/{path}')\n"
            "print(json.dumps({'returning': returning.__name__, 'required': required, 'fake_is_valid': valid,\n"
            "                  'explicit': built.api_url('TOKEN', 'getMe'), 'from_base': TelegramAPIServer.from_base(root).api_url('TOKEN', 'getMe')}))\n")
        status, out, err = harness.docker("run", "--rm", "--network", "none", "--label", "%s=p520-aiogram" % provision.RUN_LABEL, "--user", "65534:65534", "--read-only", "--cap-drop", "ALL",
                                          "--security-opt", "no-new-privileges", "--memory", "1g", "--cpus", "1", "--entrypoint", "python3", L.image_tag("tg_bot_clean", T.TAG), "-c", code, json.dumps(relay_server.FAKE_BOT), timeout=120.0)
        self.assertEqual(status, 0, err[-400:])
        facts = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((facts["returning"], facts["fake_is_valid"]), ("BotFullInfo", True), facts)                # task 20: with the first three flags only, aiogram's own get_me raised ClientDecodeError
        self.assertEqual(facts["explicit"], "http://tgrelay:8081/bot" + "TOKEN/test/getMe")
        self.assertNotIn("/test/", facts["from_base"])                                                          # PF-16: `from_base` builds the production shape of whatever root it is given
        rec("aiogram-getme-required.json", dumps({"aiogram": "3.34.0", "returning": facts["returning"], "required": facts["required"]}))
        rec("aiogram-api-server-urls.json", dumps({"explicit_base_and_file": facts["explicit"], "from_base": facts["from_base"]}))

    # ---- layer 4: the static rules, on all four frameworks, measured
    STATIC = {                                                   # fixture -> the rules a buggy member must hit (a clean member must hit none)
        "aiogram_clean": [], "aiogram_buggy": ["R1", "R2", "R3", "R4", "R5", "R6"],
        "grammy_clean": [], "grammy_buggy": ["R1", "R2", "R3", "R4", "R5", "R6"],
        "telegraf_clean": [], "telegraf_buggy": ["R1", "R4", "R5", "R6"],
        "ptb_clean": [], "ptb_buggy": ["R1", "R4", "R5", "R6"],
    }
    LABELS = {"R1": {"medium"}, "R2": {"medium"}, "R3": {"low", "medium", "high"}, "R4": {"low"}, "R5": {"low"}, "R6": {"low"}, "R7": {"medium"}}

    def test_static_rules_on_the_fixture_bots_report_their_confidence_labels(self):
        p = T.TgProject(self, "tg_bot_clean")                                           # a project and a run: the rule scan starts no bot
        for name in self.STATIC:
            source = L.FIXTURES / ("tg_static" if not name.startswith("aiogram") else "tg_bot_" + name.split("_")[1]) / ("" if not name.startswith("aiogram") else "app")
            shutil.copytree(str(source if name.startswith("aiogram") else source / name), str(p.root / "static" / name), ignore=shutil.ignore_patterns("__pycache__"))
        import secrets as _secrets
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
        (p.root / "static" / "token").mkdir(parents=True)
        literal = "%d:%s" % (100000 + _secrets.randbelow(899999), "".join(_secrets.choice(alphabet) for _ in range(35)))          # a token-shaped value made now, never committed
        (p.root / "static" / "token" / "config.py").write_text("BOT = %r\n" % literal, encoding="utf-8")
        matrix = {}
        for name in list(self.STATIC) + ["token"]:
            done = p.script(TGQA / "tg_rules.py", "scan", "--run", p.run_id, "--root", "static/" + name, timeout=600.0)
            self.assertEqual(done.returncode, 0, (name, done.stderr[-400:]))
            doc = read(Path(p.json_line(done)["out"]))
            self.assertTrue(doc["complete"], name)
            found = sorted({f["rule"] for f in doc["findings"]})
            for finding in doc["findings"]:
                self.assertIn(finding["confidence"], self.LABELS[finding["rule"]], (name, finding["rule"]))
                self.assertTrue(finding["message"].startswith("verify"), finding["message"])         # a heuristic says so
            if name == "token":
                self.assertEqual(found, ["R7"])
                self.assertNotIn(literal, json.dumps(doc))                                              # the literal is never kept
                self.assertNotIn(literal.split(":")[1], json.dumps(doc))
                matrix[name] = {"rules": found, "findings": len(doc["findings"])}
                continue
            self.assertEqual(found, self.STATIC[name], name)
            matrix[name] = {"rules": found, "findings": len(doc["findings"]), "files": sorted({f["file"] for f in doc["findings"]})}
        clean = [n for n in self.STATIC if n.endswith("_clean")]
        self.assertEqual(sum(matrix[n]["findings"] for n in clean), 0)                                   # measured false positives of 8 rule files on 4 clean bots: none
        rec("rules-matrix.json", dumps({"false_positives_on_clean_bots": 0, "clean_bots": len(clean), "seeded_flaws_missed": 0, "fixtures": matrix}))

    # ---- layer 3: the Mini App
    def test_mini_app_project_is_written_for_the_three_launch_modes_and_the_page_is_plain(self):
        harness.need_tool("tma-node")
        site = "http://%s:%d" % (T.MINIAPP_HOST, T.PORT)
        scope = "  - id: miniapp\n    kind: url\n    match: %s/\n    env: local\n    classes: [observe, mutate]\n    rate: {rps: 50, burst: 100}\n" % site
        p = T.TgProject(self, "tg_bot_clean", scope_extra=scope)
        page = (L.FIXTURES / "tg_miniapp" / "site" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="https://telegram.org/js/telegram-web-app.js"></script>', page)           # the real tag, which the generated spec answers with a stub
        self.assertNotRegex(page, r"(?i)\?[^\"']*initdata|tgWebAppData")                                       # initData goes in a header, never in a URL
        self.assertIn('"Authorization": "tma " + app.initData', page)
        wrote = {}
        for mode in ("direct-link", "attachment-menu", "keyboard-button"):
            done = p.script(TGQA / "tg_miniapp.py", "write-project", "--run", p.run_id, "--url", site, "--mode", mode, "--out", "web/project", "--sdk", timeout=300.0)
            self.assertEqual(done.returncode, 0, (mode, done.stderr[-400:]))
            wrote[mode] = p.json_line(done)
            self.assertEqual(wrote[mode]["dropped"], 0)
            spec = (p.run_dir / "web" / "project" / "specs" / ("tg-miniapp-%s.spec.ts" % mode)).read_text(encoding="utf-8")
            self.assertIn(mode, spec)
        self.assertEqual(wrote["keyboard-button"]["init_data"], "")                                          # a keyboard button launch gives the page no initData: only sendData works
        for mode in ("direct-link", "attachment-menu"):
            self.assertIn("hash=%2A%2A%2A", wrote[mode]["init_data"])                                       # the result keeps the signed string masked
        sdk = p.run_dir / "web" / "project" / "miniapp" / "tma-sdk.iife.js"
        entry = provision.load_lock()["tools"]["tma-node"]["files"]["node_modules/@tma.js/sdk/dist/index.iife.js"]
        import hashlib
        self.assertEqual((sdk.stat().st_size, hashlib.sha256(sdk.read_bytes()).hexdigest()), (entry["bytes"], entry["sha256"]))
        rec("miniapp-write-project.json", dumps({mode: {k: doc[k] for k in ("mode", "spec", "files", "sdk", "dropped")} for mode, doc in wrote.items()}))

    def test_mini_app_cases_in_three_launch_modes_run_against_the_fixture_page(self):
        harness.need_tool("web-node")                          # gated on what is installed: it runs as far as the installs allow and stops where a port would be needed
        harness.need_tool("playwright-chromium")
        harness.need_tool("tma-node")
        site = "http://%s:%d" % (T.MINIAPP_HOST, T.PORT)
        scope = "  - id: miniapp\n    kind: url\n    match: %s/\n    env: local\n    classes: [observe, mutate]\n    rate: {rps: 50, burst: 100}\n" % site
        p = T.TgProject(self, "tg_bot_clean", scope_extra=scope)
        done = p.script(WEBQA / "pw_project.py", "init", "--run", p.run_id, "--base", site, timeout=600.0)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        for mode in ("direct-link", "attachment-menu", "keyboard-button"):
            done = p.script(TGQA / "tg_miniapp.py", "write-project", "--run", p.run_id, "--url", site, "--mode", mode, "--out", "web/project", "--sdk", timeout=300.0)
            self.assertEqual(done.returncode, 0, (mode, done.stderr[-400:]))
        for mode in ("direct-link", "attachment-menu", "keyboard-button"):
            self.assertTrue((p.run_dir / "web" / "project" / "specs" / ("tg-miniapp-%s.spec.ts" % mode)).is_file(), mode)
        raise unittest.SkipTest("pending %s: the browser installs are present and the three projects are written, but the page is reached only through a published port, which the owner's rule 1 "
                                "forbids on this machine (no port, no publisher): the browser run itself stays pending until the owner allows one" % datetime.date.today().isoformat())

    # ---- the pinned libraries
    def test_the_pinned_init_data_library_agrees_with_the_committed_vector_and_signs_an_empty_signature_field(self):
        harness.need_tool("tma-node")
        harness.need_tool("node")
        harness.need_tool("debian-slim")
        import hmac as _hmac
        import hashlib
        import initdata
        vector = read(Path(L.HERE.parent / "fixtures" / "telegram" / "initdata-vector.json"))
        lock = provision.load_lock()
        Mount = provision.Mount
        opt = provision.OPT_DIR
        mounts = [Mount(Path(os.path.realpath(provision.release_path("node", lock, os.environ))), opt + "/node", "ro"),
                  Mount(Path(os.path.realpath(provision.install_dir("tma-node", lock, os.environ))), opt + "/tma-node", "ro")]
        code = ("import {sign, isValid, parse} from '@tma.js/init-data-node';\n"
                "const token = %s; const data = %s;\n"
                "const init = sign(data, token, new Date(%d * 1000));\n"
                "const out = {init, valid: isValid(init, token, {expiresIn: 0}), parsed: Object.keys(parse(init))};\n"
                "console.log(JSON.stringify(out));\n" % (json.dumps(vector["token"]), json.dumps(vector["fields"]), vector["auth_date"]))
        argv = provision.docker_argv("debian-slim", [opt + "/node/bin/node", "--input-type=module", "-e", code], lock=lock, network="none", mounts=mounts, labels={provision.RUN_LABEL: "p520-vector"},
                                     user=provision.unprivileged_user(), workdir=opt + "/tma-node", memory=provision.NODE_MEMORY, cpus=provision.NODE_CPUS, home=provision.NODE_HOME, env=provision.NODE_TELEMETRY_OFF)
        code_, out, err = provision.run_command(argv, timeout=120.0)
        self.assertEqual(code_, 0, err[-400:])
        answer = json.loads(out.strip().splitlines()[-1])
        library_hash = dict(initdata.parse(answer["init"]))["hash"]
        committed = "".join(vector["hash_parts"])
        self.assertEqual(library_hash, committed)                                                       # the pinned library still gives the committed known answer
        self.assertTrue(answer["valid"])
        ours = initdata.sign(vector["fields"], vector["token"], vector["auth_date"])
        self.assertEqual(dict(initdata.parse(ours))["hash"], committed)
        # the empty `signature=` field IS part of the data-check-string: the hash of the string without that line is another one
        secret = _hmac.new(b"WebAppData", vector["token"].encode(), hashlib.sha256).digest()
        without = "\n".join(line for line in vector["data_check_string"] if line != "signature=")
        self.assertNotEqual(_hmac.new(secret, without.encode(), hashlib.sha256).hexdigest(), committed)
        self.assertEqual(_hmac.new(secret, "\n".join(vector["data_check_string"]).encode(), hashlib.sha256).hexdigest(), committed)
        rec("tma-init-data-node-vector.json", dumps({"library": "@tma.js/init-data-node 2.0.8 (the tma-node pin)", "hash_equals_committed_vector": True, "is_valid": answer["valid"],
                                                       "fields_parsed": answer["parsed"], "empty_signature_field_is_in_the_data_check_string": True}))

    def test_the_pinned_telethon_has_the_names_the_driver_uses_and_reads_dc_addresses_from_getconfig(self):
        harness.need_tool("telethon")
        harness.need_tool("python-slim")
        lock = provision.load_lock()
        site = provision.site_dir("telethon", lock, os.environ)
        code = '''
import inspect, json
import telethon
from telethon import TelegramClient, errors, functions
from telethon.sessions import StringSession
from telethon.tl.custom import Message
import telethon.client.telegrambaseclient as base
import telethon.network.connection.connection as conn
import python_socks
out = {"telethon": telethon.__version__, "python_socks": getattr(python_socks, "__version__", "?")}
out["errors"] = {n: hasattr(errors, n) for n in ("FloodWaitError", "PhoneNumberUnoccupiedError", "PhoneCodeInvalidError", "PhoneCodeEmptyError")}
out["callback_request"] = list(inspect.signature(functions.messages.GetBotCallbackAnswerRequest.__init__).parameters)
out["client_methods"] = {n: callable(getattr(TelegramClient, n, None)) for n in ("connect", "disconnect", "get_me", "send_message", "get_messages", "send_file", "inline_query", "send_code_request", "sign_in", "sign_up")}
out["client_init"] = [n for n in inspect.signature(TelegramClient.__init__).parameters if n in ("proxy", "flood_sleep_threshold", "timeout", "connection")]
out["click"] = list(inspect.signature(Message.click).parameters)
out["session_set_dc"] = list(inspect.signature(StringSession.set_dc).parameters)
out["sign_up"] = list(inspect.signature(TelegramClient.sign_up).parameters)
source = inspect.getsource(base)
out["getconfig_in_base_client"] = "GetConfigRequest" in source
out["dc_options_read"] = "dc_options" in source
out["parse_proxy"] = inspect.getsource(conn).count("rdns")
print(json.dumps(out))
'''
        argv = provision.docker_argv("python-slim", ["-c", code], lock=lock, network="none", mounts=[provision.Mount(Path(site), "/site", "ro")], env={"PYTHONPATH": "/site"}, entrypoint="python3",
                                     labels={provision.RUN_LABEL: "p520-telethon"}, user=provision.unprivileged_user(), memory="1g", cpus="1")
        status, out, err = provision.run_command(argv, timeout=120.0)
        self.assertEqual(status, 0, err[-400:])
        facts = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(facts["telethon"], "1.46.0")
        self.assertTrue(all(facts["errors"].values()), facts["errors"])
        self.assertTrue(all(facts["client_methods"].values()), facts["client_methods"])
        self.assertEqual(sorted(facts["client_init"]), ["connection", "flood_sleep_threshold", "proxy", "timeout"])
        self.assertTrue({"peer", "msg_id", "data"} <= set(facts["callback_request"]), facts["callback_request"])         # the forged callback names raw bytes
        self.assertTrue({"text", "data"} <= set(facts["click"]), facts["click"])
        self.assertTrue({"dc_id", "server_address", "port"} <= set(facts["session_set_dc"]), facts["session_set_dc"])
        self.assertTrue(facts["getconfig_in_base_client"] and facts["dc_options_read"])
        rec("telethon-1.46.0-api-names.json", dumps(facts))

    # ---- Docker facts the relay depends on
    def test_compose_does_not_adopt_a_network_of_a_derived_name_that_it_did_not_make(self):
        harness.need_tool("python-slim")
        folder = Path(os.environ.get("TMPDIR") or "/tmp") / ("p520-adopt-%d" % os.getpid())
        folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, str(folder), True)
        (folder / "compose.yml").write_text("services:\n  probe:\n    image: python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016\n    pull_policy: never\n"
                                            "    command: [\"sleep\", \"60\"]\n    networks: [tg_out]\nnetworks:\n  tg_out: {}\n", encoding="utf-8")
        project = "p520adopt%d" % os.getpid()
        code, out, err = harness.docker("network", "create", "--label", "%s=p520-adopt" % provision.RUN_LABEL, "%s_tg_out" % project)
        self.assertEqual(code, 0, err)
        network_id = out.strip()
        self.addCleanup(harness.docker, "network", "rm", network_id)
        done = subprocess.run(["docker", "compose", "-p", project, "-f", str(folder / "compose.yml"), "up", "-d"], capture_output=True, text=True, timeout=180)
        if done.returncode == 0:
            subprocess.run(["docker", "compose", "-p", project, "-f", str(folder / "compose.yml"), "down", "--remove-orphans"], capture_output=True, text=True, timeout=120)
        self.assertNotEqual(done.returncode, 0, "Compose adopted the network it did not make")
        self.assertIn("incorrect label", done.stderr)                                                    # it errors, naming the label: `sandbox.py` already refuses a project that names `tg_out` itself
        rec("compose-existing-network.txt", re.sub(r'(?m)^time="[^"]*" ', "", re.sub(r"[0-9a-f]{12,}", "<id>", done.stderr.strip().replace(project, "qa-demo").replace(".".join(("com", "docker", "compose", "network")), "<the compose network label>"))) + "\n")

    def test_a_single_file_session_mount_is_writable_in_place_on_a_read_only_root(self):
        harness.need_tool("python-slim")
        folder = Path(os.environ.get("TMPDIR") or "/tmp") / ("p520-session-%d" % os.getpid())
        folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, str(folder), True)
        session = folder / "a.session"
        session.write_text("", encoding="utf-8")
        os.chmod(str(session), 0o666)
        os.chmod(str(folder), 0o755)
        code = ("import json, os\n"
                "out = {}\n"
                "with open('/session/a.session', 'w') as handle:\n    handle.write('demo-session')\n"
                "out['in_place_write'] = open('/session/a.session').read()\n"
                "try:\n    open('/session/new.tmp', 'w')\n    out['new_file_beside'] = 'created'\n"
                "except OSError as error:\n    out['new_file_beside'] = error.strerror\n"
                "try:\n    open('/session/a.session.tmp', 'w')\n    out['replace'] = 'tmp created'\n"
                "except OSError as error:\n    out['replace'] = error.strerror\n"
                "print(json.dumps(out))\n")
        status, out, err = harness.docker("run", "--rm", "--network", "none", "--label", "%s=p520-session" % provision.RUN_LABEL, "--user", "65534:65534", "--read-only", "--cap-drop", "ALL",
                                          "--security-opt", "no-new-privileges", "-v", "%s:/session/a.session" % session, "--entrypoint", "python3", T.PROBE_IMAGE, "-c", code, timeout=120.0)
        self.assertEqual(status, 0, err[-300:])
        facts = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(facts["in_place_write"], "demo-session")
        self.assertEqual(session.read_text(encoding="utf-8"), "demo-session")                         # the host sees it: a single-file mount stays appended and written
        self.assertNotEqual(facts["new_file_beside"], "created")                                      # nothing else can be made beside it on a read-only root
        rec("single-file-session-mount.json", dumps(facts))

    # ---- polling, and what a purge leaves
    def test_a_bot_in_polling_mode_asks_the_relay_for_updates(self):
        s = T.Session(self, "tg_bot_clean", env={"TG_POLL": "1"}).start()                                       # what the test-DC class uses: no public address, no webhook
        found = s.wait_for_call("getUpdates", seconds=60.0)
        self.assertRegex(found[0]["path"], r"^/bot\d+:\*\*\*/test/getUpdates$")
        self.assertNotIn("get_me failed", s.bot_log())

    def test_the_purge_takes_out_every_planted_transcript_session_and_hash_and_leaves_none_in_a_run_file(self):
        import hashlib
        p = T.TgProject(self, "tg_bot_clean")
        user = p.telegram() / "user"
        (user / "ops" / "1").mkdir(parents=True)
        (user / "io").mkdir()
        marker = "marker-" + hashlib.sha256(p.run_id.encode()).hexdigest()[:16]
        api_hash = "".join(chr(ord("a") + (int(c, 16) % 26)) for c in hashlib.sha256((p.run_id + "h").encode()).hexdigest()[:32])         # a made-up api_hash: 32 letters
        session = "S" + hashlib.sha256((p.run_id + "s").encode()).hexdigest()
        text = json.dumps({"schema": "deep-qa/tg-transcript@1", "n": 1, "role": "a", "op": "send_text", "sent": {"text": marker}, "result": {"messages": [{"text": marker + " api_hash=" + api_hash + " " + session}]}})
        for path in (user / "transcript.jsonl", user / "ops" / "1" / "result.json", user / "io" / "args.json"):
            path.write_text(text + "\n", encoding="utf-8")
        evidence = p.telegram().parent / "evidence" / "telegram"
        evidence.mkdir(parents=True)
        (evidence / "abc123.json").write_text(json.dumps({"schema": "deep-qa/tg-evidence@1", "source": {"kind": "transcript"}, "transcript": [{"text": marker}], "excerpt": marker + " " + session}), encoding="utf-8")
        found = subprocess.run(["grep", "-r", "-l", "-F", "--", marker, str(p.run_dir)], capture_output=True, text=True).stdout.split()
        self.assertGreaterEqual(len(found), 3, found)                                                            # planted: the check below can fail
        done = p.script(TGQA / "tg_purge.py", "purge", "--run", p.run_id)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        for value in (marker, api_hash, session):
            left = subprocess.run(["grep", "-r", "-l", "-F", "--", value, str(p.root / ".deep-qa")], capture_output=True, text=True).stdout.split()
            self.assertEqual(left, [], "the purge left %s in %s" % (value[:6], left))
        self.assertTrue((evidence / "abc123.json").is_file())                                                    # the evidence file stays, without its text
        self.assertTrue(read(evidence / "abc123.json").get("purged"))


class ForwardRelay(unittest.TestCase):
    """Final fix wave B1, on this machine and offline: the relay in forward mode refuses a token that is not the run's test bot's, and its SOCKS port is open to the driver's network alone.

    Nothing here forwards a request: a foreign token is refused before the relay connects anywhere, the run's own token is never sent, and SOCKS is asked for a destination that is not pinned (answered 2 by the
    relay, no connection made). The bot's network is made the way Compose makes it (internal, gateway-isolated, the run's and the project's labels) and a probe container stands for a hostile bot on it."""

    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        harness.need_tool("python-slim")

    def probe(self, network: str, code: str, env: dict) -> tuple:
        """One short container of the pinned python image on `network` (read-only, no capability, no root, limits, the run's label); the values in `env` reach it by name only."""
        argv = ["docker", "run", "--rm", "--network", network, "--label", "%s=%s" % (provision.RUN_LABEL, self.run_id), "--user", "65534:65534", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "64", "--memory", "256m", "--cpus", "1", "--entrypoint", "python3"]
        for name in env:
            argv += ["-e", name]
        argv += [T.PROBE_IMAGE, "-c", code]
        done = subprocess.run(argv, capture_output=True, text=True, env=dict(os.environ, **env), timeout=120)
        return done.returncode, done.stdout, done.stderr

    def test_a_foreign_token_is_refused_and_socks_is_closed_on_the_bots_network(self):
        p = T.TgProject(self, "tg_bot_clean")
        self.run_id = run = p.run_id
        own, foreign, same_id = T.new_token(), T.new_token(), None
        same_id = own.partition(":")[0] + ":" + foreign.partition(":")[2]
        p.live.env.pop("TG_TEST_BOT_TOKEN", None)
        bot_net = "qa-%s_default" % run
        done = subprocess.run(["docker", "network", "create", "--internal", "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", "-o", "com.docker.network.bridge.gateway_mode_ipv6=isolated",
                               "--label", "%s=%s" % (provision.RUN_LABEL, run), "--label", "com.docker.compose.project=qa-" + run, bot_net], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-300:])
        relay = lambda *args: p.script(TGQA / "tg_relay.py", *args, "--run", run, timeout=300.0)
        up = relay("up", "--mode", "forward")
        self.assertEqual(up.returncode, 0, up.stderr[-600:])
        self.addCleanup(lambda: relay("down"))
        attach = relay("attach")
        self.assertEqual(attach.returncode, 0, attach.stderr[-600:])
        self.assertEqual(json.loads(relay("status").stdout)["bot_allowed"], False)
        # what a hostile bot on the bot's network sees: the Bot API port answers, a foreign token is refused, SOCKS is closed
        bot_view = ("import json, os, socket, urllib.request, urllib.error\n"
                    "def post(token):\n"
                    "    request = urllib.request.Request('http://tgrelay:8081/bot%s/test/getMe' % token, data=b'x=1', method='POST')\n"
                    "    try:\n        return urllib.request.urlopen(request, timeout=10).status\n    except urllib.error.HTTPError as error:\n        return error.code\n"
                    "out = {'foreign': post(os.environ['FOREIGN']), 'own': post(os.environ['OWN']), 'same_id': post(os.environ['SAME_ID'])}\n"
                    "try:\n    socket.create_connection(('tgrelay', 1080), timeout=5).close()\n    out['socks'] = 'open'\nexcept OSError as error:\n    out['socks'] = type(error).__name__\n"
                    "print(json.dumps(out))\n")
        env = {"FOREIGN": foreign, "OWN": own, "SAME_ID": same_id}
        status, out, err = self.probe(bot_net, bot_view, env)
        self.assertEqual(status, 0, err[-400:])
        before = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(before["foreign"], 403)
        self.assertEqual(before["own"], 403)                                              # no bot is bound yet: every Bot API path is refused
        self.assertEqual(before["same_id"], 403)
        self.assertNotEqual(before["socks"], "open")                                      # nothing listens on the SOCKS port of the bot's network (refused, or no route)
        # the run's bot is bound the way `allow-bot` does it, and the file holds no token
        bound = p.live.script(TGQA / "tg_relay.py", "allow-bot", "--run", run, timeout=120.0)
        self.assertEqual(bound.returncode, 4, bound.stderr[-300:])     # no TG_TEST_BOT_TOKEN in the environment: asked for by name
        p.live.env["TG_TEST_BOT_TOKEN"] = own
        bound = p.live.script(TGQA / "tg_relay.py", "allow-bot", "--run", run, timeout=120.0)
        self.assertEqual(bound.returncode, 0, bound.stderr[-300:])
        document = (p.telegram() / "relay-bind" / "allowed-bot.json").read_text(encoding="utf-8")
        self.assertNotIn(own.partition(":")[2], document)
        self.assertEqual(stat_mode(p.telegram() / "relay-bind" / "allowed-bot.json"), 0o600)
        self.assertEqual(json.loads(relay("status").stdout)["bot_allowed"], True)
        foreign_view = bot_view.replace("'own': post(os.environ['OWN']), ", "")             # the run's own token would be forwarded to the Bot API: it is not sent here
        status, out, err = self.probe(bot_net, foreign_view, env)
        self.assertEqual(status, 0, err[-400:])
        after = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((after["foreign"], after["same_id"]), (403, 403))                # the relay read the new file (the reason below changed) and still refuses every other token
        self.assertNotEqual(after["socks"], "open")
        # the driver's side: SOCKS answers on `tg_in`, a destination that is not pinned is answered 2 by the relay (no connection is made), and the relay's own loopback has no SOCKS listener
        driver_view = ("import json, socket\n"
                       "sock = socket.create_connection(('tgrelay', 1080), timeout=10)\n"
                       "sock.sendall(b'\\x05\\x01\\x00')\nmethod = sock.recv(2)\n"
                       "sock.sendall(b'\\x05\\x01\\x00\\x01' + bytes((192, 0, 2, 1)) + (80).to_bytes(2, 'big'))\nreply = sock.recv(10)\n"
                       "print(json.dumps({'method': list(method), 'connect_reply': reply[1]}))\n")
        status, out, err = self.probe("qa-%s_tg_in" % run, driver_view, {})
        self.assertEqual(status, 0, err[-400:])
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), {"method": [5, 0], "connect_reply": 2})
        inside = ("import json, socket\nout = {}\n"
                  "for name, port in (('socks', 1080), ('http', 8081)):\n"
                  "    try:\n        socket.create_connection(('127.0.0.1', port), timeout=3).close()\n        out[name] = 'open'\n    except OSError as error:\n        out[name] = type(error).__name__\n"
                  "print(json.dumps(out))\n")
        status, out, err = T.exec_python("qa-%s-tgrelay" % run, inside)
        self.assertEqual(status, 0, err[-300:])
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), {"socks": "ConnectionRefusedError", "http": "open"})          # SOCKS is bound to the tg_in address alone; the Bot API port is on every interface
        done = relay("down")
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        log = (p.telegram() / "relay.refused.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in log.splitlines()]
        reasons = {row["why"] for row in rows if row.get("kind") == "bot-token"}
        self.assertEqual(reasons, {"no-bot-allowed", "not-the-runs-bot"})
        for secret in (own.partition(":")[2], foreign.partition(":")[2]):
            self.assertNotIn(secret, log)                                                 # masked: the id of a refused bot, never its secret
        self.assertTrue(any(row.get("addr") == "192.0.2.1" and row.get("reply") == 2 for row in rows))      # the unpinned destination is on the log for the human
        self.assertEqual(rows[-1].get("end"), True)
        self.assertNotIn(own.partition(":")[2], json.dumps(p.live.labelled()))
        rec("relay-forward-refusals.json", dumps({"before_bind": before, "after_bind_foreign": {k: after[k] for k in ("foreign", "same_id")}, "reasons": sorted(reasons),
                                                    "socks_from_the_bot_network": "not open", "socks_from_tg_in": "answered", "socks_on_relay_loopback": "refused"}))


def stat_mode(path) -> int:
    return os.stat(str(path)).st_mode & 0o777



# ---------------------------------------------------------------- after the offline class (a class name that sorts right after `Offline`)

class OfflineLast(unittest.TestCase):
    """Every run of the offline class has ended and cleaned up: nothing it created carries a run label any more."""

    def test_nothing_is_left_after_the_offline_session(self):
        harness.require_live(self)
        for kind, args in (("containers", ["ps", "-a", "-q"]), ("networks", ["network", "ls", "-q"]), ("volumes", ["volume", "ls", "-q"])):
            code, out, err = harness.docker(*args, "--filter", "label=%s" % L.LIVE_LABEL)
            self.assertEqual((code, out.split()), (0, []), (kind, err))                                  # relay, bot, probes, networks, volumes: all removed by their label
        code, out, _err = harness.docker("images", "--format", "{{.Repository}}:{{.Tag}}", "--filter", "reference=dq-live-tg-*")
        for tag in out.split():
            self.assertRegex(tag, r"^dq-live-tg-bot-(clean|buggy):aiogram-3\.34\.0$")                    # the images this module built stay until the human removes them by tag or id


# ---------------------------------------------------------------- the test-DC class

class TestDc(unittest.TestCase):
    """PARKED. Telegram's TEST environment, with the owner's own `api_id` and `api_hash`, test accounts only, the relay in forward mode. The test DCs no longer make accounts for 99966 numbers, so every test skips
    with `PARKED_REASON` (the credential reason first when a switch or a credential is missing); the class never signs in. The bodies are kept for a driver that can."""

    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        reason = pending_reason()
        if PARKED:
            raise unittest.SkipTest("; ".join(part for part in (reason, PARKED_REASON) if part))                    # the credential check stays in front of the parked reason
        if reason:
            raise unittest.SkipTest(reason)
        for tool in ("telethon", "python-slim", "debian-slim"):
            harness.need_tool(tool)

    def grep_values(self, s: "T.DcSession", values) -> list:
        """The files of this run that hold any of `values` (the project's `.deep-qa` folder, which holds the ledger, the results, the transcript and the state): a list of (file, which value index)."""
        left = []
        for index, value in enumerate(values):
            done = subprocess.run(["grep", "-r", "-l", "-F", "--", value, str(s.project.root / ".deep-qa")], capture_output=True, text=True)
            left += [(name, index) for name in done.stdout.split()]
        return left

    def provision(self, s: "T.DcSession", *roles: str) -> None:
        for role in roles:
            done = s.accounts("provision", "--role", role)
            self.assertEqual(done.returncode, 0, "provision %s: %s" % (role, done.stderr.strip()[-400:]))

    def need_botfather_bot(self, s: "T.DcSession") -> None:
        """The bodies that talk to the bot need its username, which only a bot made by BotFather has. A token that the owner supplied on purpose (`TG_TEST_BOT_TOKEN`) skips them, and the skip says so;
        any other bot of another source is a failure: the first test is the one that proves the dialogue works."""
        source = s.state()["bot"]["source"]
        if source != "botfather":
            if os.environ.get("TG_TEST_BOT_TOKEN"):
                self.skipTest("TG_TEST_BOT_TOKEN was supplied on purpose, so the bot is not BotFather's and its username is unknown: the scope cannot name it (the dialogue itself is the first test's job)")
            self.fail("the bot's source is %r, not botfather, and no token was supplied" % source)

    def test_test_dc_login_signup_and_botfather_dialogue(self):
        import stat
        import tg_accounts
        s = T.DcSession(self, "tg_bot_clean")
        s.up_relay()
        done = s.accounts("provision", "--role", "a")
        self.assertEqual(done.returncode, 0, done.stderr.strip()[-400:])
        self.assertRegex(done.stdout, r"provisioned on test data centre [123]")
        digits = re.search(r"login code of (\d) digits", done.stdout)
        session = s.session_dir() / "a.session"
        self.assertEqual(stat.S_IMODE(session.stat().st_mode), 0o600)
        self.assertNotIn(".deep-qa", os.path.realpath(str(session)))                                           # outside any run folder
        done = s.accounts("bot")
        self.assertEqual(done.returncode, 0, done.stderr.strip()[-400:])
        token_file = s.session_dir() / tg_accounts.TOKEN_FILE
        self.assertEqual(stat.S_IMODE(token_file.stat().st_mode), 0o600)
        self.assertRegex(token_file.read_text(encoding="ascii").strip(), tg_accounts.TOKEN_FULL_RE.pattern + "$")       # the token has the shape of a bot token
        state = s.state()
        self.assertEqual(state["bot"]["source"], "botfather", "the scripted BotFather dialogue failed and the supplied TG_TEST_BOT_TOKEN was used instead: the dialogue is not proven")
        self.assertRegex(state["bot"]["username"], r"^qa_[0-9a-f]{12}_bot$")
        values = s.run_values()
        self.assertGreaterEqual(len(values), 4)                                                                  # the session, the token, a number, the api_hash: the grep below has something to find
        self.assertEqual(self.grep_values(s, values), [], "a number, a session, a token or a credential is in a run file")
        refused = []
        log = s.project.telegram() / "relay.refused.jsonl"
        if log.exists():
            refused = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("{")]
        pins = read(Path(TGQA).parent / "assets" / "telegram" / "test-dcs.json")
        rec("test-dc-login.json", dumps({"data_centre": state["roles"]["a"]["dc"], "login_code_digits": int(digits.group(1)) if digits else None, "pinned_ports": pins.get("ports"),
                                         "bot_source": state["bot"]["source"], "token_shape_ok": True, "relay_refused_destinations": [{"port": r.get("port")} for r in refused]}))
        self.assertEqual(s.accounts("down").returncode, 0)
        self.assertEqual(s.down().returncode, 0)
        self.assertEqual(harness.labelled_objects(s.run_id)["containers"], [])                                    # the driver's and the relay's containers are gone, by label

    def idor(self, fixture: str) -> dict:
        s = T.DcSession(self, fixture)
        s.up_relay()
        self.provision(s, "a", "b")
        owners = {role: s.whoami(role) for role in ("a", "b")}
        self.assertNotEqual(owners["a"], owners["b"])
        done = s.accounts("bot")
        self.assertEqual(done.returncode, 0, done.stderr.strip()[-400:])
        self.need_botfather_bot(s)
        s.retarget()
        s.start_bot(owners)
        import time
        time.sleep(15.0)                                                                                          # the bot's first getUpdates through the relay
        chat = s.bot_username()
        mine = {role: s.send_and_wait(role, "/orders") for role in ("a", "b")}                                    # each account sees only its own order, with the button of its own data
        self.assertTrue(mine["b"].get("buttons"), mine["b"])
        control = s.op("b", "press_button", T.press_args(chat, mine["b"]["message_id"], "order:2"), ctx={"case": "idor", "step": "control", "owner": "b"})
        probe = s.op("b", "press_button", T.press_args(chat, mine["b"]["message_id"], "order:1"),
                     ctx={"case": "idor", "step": "probe", "owner": "a", "marker": "Acme anvil"})                # account B presses account A's order with the forged data of a button it was never given
        done = s.project.script(TGQA / "tg_results.py", "candidates", "--run", s.run_id, "--dir", ".deep-qa/runs/%s/telegram" % s.run_id)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        found = read(Path(s.project.json_line(done)["out"]))
        self.assertEqual(self.grep_values(s, s.run_values()), [])
        s.accounts("down")
        s.down()
        return {"control": control, "probe": probe, "oracles": sorted(c["oracle"] for c in found["candidates"]), "complete": found["complete"]}

    def test_callback_idor_with_a_second_account_and_a_forged_callback(self):
        """The BUGGY bot: B presses A's order with forged data and gets A's object."""
        got = self.idor("tg_bot_buggy")
        self.assertIn("Acme rocket skates", got["control"].get("answer_text", ""))                                 # the control: B on its own order works, so a refusal elsewhere means something
        self.assertIn("Acme anvil", got["probe"].get("answer_text", ""))                                           # the buggy bot answers B with A's object
        self.assertIn("callback-idor", got["oracles"])
        rec("test-dc-callback-idor-buggy.json", dumps({"forged_callback_answered": True, "answer_fields": sorted(got["probe"]), "oracles": got["oracles"]}))

    def test_callback_idor_is_refused_by_the_clean_bot(self):
        """The CLEAN bot: the same forged press gets the refusal text, not an empty answer and not A's object."""
        got = self.idor("tg_bot_clean")
        self.assertIn("Acme rocket skates", got["control"].get("answer_text", ""))
        self.assertNotIn("Acme anvil", got["probe"].get("answer_text", ""))
        self.assertIn("No such order", got["probe"].get("answer_text", ""))                                        # a refusal, said in words: an empty answer would pass the line above
        self.assertNotIn("callback-idor", got["oracles"])
        rec("test-dc-callback-idor-clean.json", dumps({"probe_answer": got["probe"].get("answer_text"), "alert": got["probe"].get("alert"), "oracles": got["oracles"]}))

    def test_floodwait_is_paced_and_the_run_stays_inside_the_test_environment(self):
        import ledger
        s = T.DcSession(self, "tg_bot_clean")
        s.up_relay()
        self.provision(s, "a")
        self.assertEqual(s.accounts("bot").returncode, 0)
        self.need_botfather_bot(s)
        s.retarget()
        chat, count = s.bot_username(), 4
        pace = s.project.telegram() / "user" / "pace.json"
        marks, answers = [], []
        for n in range(count):
            answer = s.op("a", "send_text", T.send_args(chat, "ping %d" % n))
            answers.append(answer)
            if answer.get("error") is None:
                marks.append(json.loads(pace.read_text(encoding="utf-8"))["t"])                                    # the plugin's own time of this send, read right after it
        waits = [a for a in answers if a.get("error") == "flood_wait"]
        gaps = T.check_delivered_and_paced(answers, marks)                                                         # every send delivered (or a flood wait with its seconds), and the gaps are the pace: the plugin's own pace-file times, container start-up included
        entries = ledger.read(s.project.root / ".deep-qa" / "runs" / s.run_id / "ledger.jsonl")
        sends = [e for e in entries if e.get("surface") == "telegram" and e.get("class") == "mutate"]
        self.assertGreaterEqual(len(sends), count)                                                                 # every send went through the guard and was written down
        self.assertTrue(ledger.verify(s.project.root / ".deep-qa" / "runs" / s.run_id / "ledger.jsonl").ok)
        log = s.project.telegram() / "relay.refused.jsonl"
        refused = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("{")] if log.exists() else []
        rec("test-dc-flood.json", dumps({"messages": count, "delivered": len(marks), "min_gap_seconds_at_least_one": min(gaps) >= 0.95, "flood_waits": [a.get("wait_seconds") for a in waits],
                                         "relay_refused_destinations": len(refused)}))
        s.accounts("down")
        s.down()
        self.assertEqual(refused, [], "Telethon asked for a destination that is not one of the three pinned test data centres (this answers the help.getConfig question: pin it or refuse it)")

    def test_transcripts_are_purged_and_no_credential_is_in_any_run_file(self):
        s = T.DcSession(self, "tg_bot_clean")
        s.up_relay()
        self.provision(s, "a")
        self.assertEqual(s.accounts("bot").returncode, 0)
        self.need_botfather_bot(s)
        s.retarget()
        marker = "marker-" + s.run_id.replace("-", "")
        s.op("a", "send_text", T.send_args(s.bot_username(), marker))
        transcript = s.project.telegram() / "user" / "transcript.jsonl"
        self.assertIn(marker, transcript.read_text(encoding="utf-8"))                                              # the text is in the run folder until the report is done
        values = s.run_values() + [marker]
        self.assertEqual(self.grep_values(s, [v for v in values if v != marker]), [])                              # and the credentials never were
        done = s.project.script(TGQA / "tg_purge.py", "purge", "--run", s.run_id)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        self.assertEqual(self.grep_values(s, values), [])                                                          # now neither the text nor any credential is anywhere in the run's files
        self.assertFalse(transcript.exists())
        s.accounts("down")
        s.down()


if __name__ == "__main__":
    unittest.main()
