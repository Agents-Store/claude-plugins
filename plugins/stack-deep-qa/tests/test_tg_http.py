"""Plan 5, task 15: `tg_http.py`, the initData and webhook cases over HTTP.

The app under test is a small server on the loopback of this machine (`http.server`, a thread of this process): no Telegram, no Docker, no outside network. Its `mode` decides how well it checks initData, so
every case is run against a correct app (clean), a broken one (a finding with its control) and an app whose control fails (incomplete). The guard command is the real one (`common.guarded`), read by the real
reader (`tools.required_class`) and judged by the real gate (`qa_guard._gate`) before the child runs in this process; the test token, the webhook secret and every signed string are looked for in everything the
run left behind. Every test of a finding states what it is a finding AGAINST: the control that succeeded first.
"""
from __future__ import annotations

import contextlib
import http.server
import io
import json
import types
import os
import re
import shutil
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from helpers import *  # noqa: F401,F403
import cmdkit
import importkit
import initdata
import qa_guard
import scope_yaml
import tg_http
import tg_relay
import tools
from scope import _DRAFT_HEADER

RUN = "20261214-130000-abcd"
LOOPBACK = "127.0.0.1"
TOKEN = "111111:fake-demo-token-for-vector"           # not token-shaped: it needs no mask by shape, only by value
HOOK_SECRET = "hook-demo-phrase"
CLASSES = ["observe", "mutate", "active-scan"]
SUCCESS = {"status": [200], "contains": "\"ok\": true"}
INIT_IN_HEADER = {"in": "header", "name": "Authorization", "prefix": "tma "}


def spec_doc(**extra):
    doc = {"schema": tg_http.SPEC_SCHEMA,
           "request": {"method": "POST", "path": "/api/me", "init_data": INIT_IN_HEADER, "success": SUCCESS},
           "webhook": {"path": "/hook", "secret_env": "TG_TEST_HOOK_PHRASE", "settle_seconds": 0, "effect_methods": ["sendMessage"]},
           "substitution": {"in": "path", "name": "user_id"}}
    doc.update(extra)
    return doc


def substitution_spec(**request):
    base = {"method": "GET", "path": "/api/users/{user_id}/orders", "init_data": INIT_IN_HEADER, "success": {"status": [200], "contains": "\"owner\": {user_id}"}}
    base.update(request)
    return spec_doc(request=base)


class App(http.server.BaseHTTPRequestHandler):
    """The bot's backend. `server.mode` says how it treats initData: strict, no_hash (never checks the hash), no_age (checks the hash, never the age), week (accepts up to 7 days), public (needs none),
    deny (always 401: a wrong token), hash_last (cuts the hash off the end of the string, so the order of the fields matters to it)."""

    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def answer(self, status, body, headers=()):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.handle_any()

    def do_POST(self):
        self.handle_any()

    def initdata(self):
        value = self.headers.get("Authorization", "")
        return value[4:] if value.startswith("tma ") else None

    def accepted(self):
        s, init = self.server, self.initdata()
        if s.mode == "public":
            return True
        if init is None or s.mode == "deny":
            return False
        now = int(time.time())
        if s.mode == "strict":
            return initdata.verify(init, TOKEN, now=now, max_age=86400).ok
        if s.mode == "week":
            return initdata.verify(init, TOKEN, now=now, max_age=7 * 86400).ok
        if s.mode == "no_age":
            return initdata.verify(init, TOKEN).ok
        if s.mode == "no_hash":
            return any(k == "user" for k, _v in initdata.parse(init))
        if s.mode == "hash_last":                                                                # a validator that cuts the hash off the end of the string: the order of the fields matters to it
            head, sep, tail = init.rpartition("&hash=")
            return bool(sep) and initdata.verify(head + "&hash=" + tail, TOKEN).ok and "&" not in tail
        return False

    def user_id(self):
        init = self.initdata()
        try:
            return str(json.loads(dict(initdata.parse(init))["user"])["id"])
        except (ValueError, KeyError, TypeError):
            return None

    def handle_any(self):
        s = self.server
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size) if size else b""
        s.requests.append({"method": self.command, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        path = urlsplit(self.path).path
        if path == "/api/me":
            if self.accepted():
                return self.answer(200, '{"ok": true, "user": "%s"}' % self.user_id())
            return self.answer(401, '{"ok": false, "error": "bad initData"}')
        if path.startswith("/api/users/"):
            wanted = path.split("/")[3]
            if not self.accepted():
                return self.answer(401, '{"ok": false}')
            if s.orders == "strict" and wanted != self.user_id():
                return self.answer(403, '{"ok": false, "error": "not yours"}')
            return self.answer(200, '{"ok": true, "owner": %s}' % wanted)
        if path == "/hook":
            given = self.headers.get(tg_http.SECRET_HEADER)
            if s.hook == "strict" and given != HOOK_SECRET:
                return self.answer(401, "no")
            update = json.loads(body.decode("utf-8"))
            chat = update["message"]["chat"]["id"]
            if s.hook_effect:
                record = {"t": "2026-12-14T13:00:00Z", "http": "POST", "method": "sendMessage", "path": "/bot***/test/sendMessage", "query": "", "content_type": "application/json",
                          "body_bytes": 10, "body": json.dumps({"chat_id": chat, "text": "hello"}), "body_clipped": False}
                with open(s.log_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            return self.answer(200, "ok")
        if path == "/redirect":
            return self.answer(302, "moved", [("Location", "http://other.example.test/leak?t=" + TOKEN.replace(":", "%3A"))])
        if path == "/big":
            return self.answer(200, b"A" * (tg_http.MAX_BODY * 3))
        if path == "/hostile":
            esc, bel = chr(27), chr(7)
            init = self.initdata() or ""
            text = "ok" + esc + "]52;c;ZGVtbw==" + bel + esc + "[31m" + "\u202e" + "reversed" + chr(0x9b) + "2J" + " echo " + init + " token " + TOKEN
            return self.answer(200, '{"ok": true, "note": "' + text + '"}')
        return self.answer(404, "none")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


class Seam:
    """The runner seam: the real gate judges the guard command, then the child runs in this process."""

    def __init__(self, test):
        self.test = test
        self.calls = []
        self.refuse_with = None

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        inner = argv[argv.index("--") + 1:]
        target, cls = argv[argv.index("--target") + 1], argv[argv.index("--class") + 1]
        record = {"argv": argv, "inner": inner, "target": target, "class": cls, "env": dict(kw.get("env") or {})}
        self.calls.append(record)
        if self.refuse_with is not None:
            return self.refuse_with
        refusal = qa_guard._gate(self.test.judge, inner, target, cls)[0]
        if refusal is not None:
            record["refusal"] = refusal
            return 125, "", json.dumps(refusal) + "\n"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_http.main(inner[3:])
        return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server((LOOPBACK, 0), App)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)

    @property
    def url(self):
        return "http://%s:%d/" % (LOOPBACK, self.port)

    def scope_text(self, bot_classes=CLASSES, url_classes=CLASSES, bots=("@demo_bot",), rate=None):
        targets = [{"id": "bot-%d" % i, "kind": "bot", "match": b, "env": "local", "classes": bot_classes} for i, b in enumerate(bots)]
        targets.append({"id": "app", "kind": "url", "match": self.url, "env": "local", "classes": url_classes, **({"rate": rate} if rate else {})})
        return _DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets})

    def setUp(self):
        s = self.server
        s.mode, s.orders, s.hook, s.hook_effect, s.requests = "strict", "strict", "strict", True, []
        self.root = make_project(self, {".deep-qa/scope.yml": self.scope_text(), "README.md": "x\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "telegram").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        s.log_path = str(self.run_dir / "telegram" / tg_relay.RECORDED_NAME)
        Path(s.log_path).write_text("")
        self.notes, self.sleeps = [], []
        self.addCleanup(mock.patch.stopall)
        env = mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": TOKEN, "TG_TEST_HOOK_PHRASE": HOOK_SECRET})
        env.start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(tg_http, "SLEEP", lambda seconds: self.sleeps.append(seconds)).start()
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
        self.seam = Seam(self)
        mock.patch.object(tg_http, "RUNNER", self.seam).start()
        self.write_spec(spec_doc())
        self.out, self.err = io.StringIO(), io.StringIO()

    def write_spec(self, doc):
        (self.run_dir / "telegram" / tg_http.SPEC_NAME).write_text(json.dumps(doc))

    def main(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return tg_http.main(["--root", str(self.root), *args])

    def run_case(self, case, *extra, url=None):
        return self.main("run", "--run", RUN, "--target", "bot:@demo_bot", "--url", url or self.url, "--case", case, *extra)

    def result(self, n=None):
        folders = sorted(int(p.name) for p in (self.run_dir / "telegram/http").iterdir())
        return json.loads((self.run_dir / "telegram/http" / str(n or folders[-1]) / "result.json").read_text())

    def labels(self, doc):
        return [v["label"] for v in doc["variants"]]

    def left_behind(self):
        """Every file the run wrote, as one text: the results, the ledger notes and the printed output."""
        parts = [self.out.getvalue(), self.err.getvalue(), json.dumps(self.notes)]
        for path in self.run_dir.rglob("*"):
            if path.is_file() and path.name != tg_http.SPEC_NAME:
                parts.append(path.read_text(errors="replace"))
        return "\n".join(parts)


# ---------------------------------------------------------------- the spec

class Spec(Base):
    def read(self, doc):
        self.write_spec(doc)
        return tg_http.read_spec(self.run_dir / "telegram" / tg_http.SPEC_NAME, self.run_dir)

    def test_a_valid_spec_is_read_with_its_defaults(self):
        spec = self.read(spec_doc())
        self.assertEqual(spec["token_env"], "TG_TEST_BOT_TOKEN")
        self.assertEqual(spec["user"]["id"], initdata.DEMO_USER["id"])
        self.assertNotEqual(spec["other_user"]["id"], spec["user"]["id"])
        self.assertEqual(spec["request"]["in"], "header")
        self.assertEqual(spec["webhook"]["effect_methods"], ["sendMessage"])

    def test_initdata_in_a_url_is_refused_by_the_spec_reader(self):
        for place in ("query", "path", "url", "fragment"):
            doc = spec_doc()
            doc["request"]["init_data"] = {"in": place, "name": "initData"}
            with self.assertRaises(tg_http.SpecError, msg=place) as caught:
                self.read(doc)
            self.assertIn("initData in a URL is refused", str(caught.exception))
        doc = spec_doc()
        doc["request"]["query"] = {"tgWebAppData": "x"}
        with self.assertRaises(tg_http.SpecError):
            self.read(doc)
        doc = spec_doc()
        doc["request"]["path"] = "/api/init_data/me"
        with self.assertRaises(tg_http.SpecError):
            self.read(doc)
        # the real command refuses it too, before anything is sent
        doc = spec_doc()
        doc["request"]["init_data"] = {"in": "query", "name": "initData"}
        self.write_spec(doc)
        self.assertEqual(self.run_case("initdata-forgery"), 2)
        self.assertIn("initData in a URL is refused", self.err.getvalue())
        self.assertEqual(self.server.requests, [])

    def test_a_reserved_header_is_refused_with_the_whole_list_of_reserved_names(self):              # A2
        listed = ("Connection", "Content-Length", "Content-Type", "Expect", "Host", "Proxy-Authorization", "TE", "Trailer", "Transfer-Encoding", "Upgrade")
        self.assertEqual(sorted(tg_http.RESERVED_HEADER_NAMES, key=str.lower), list(listed))
        for place in ("headers", "init_data"):
            for name in ("Content-Type", "content-length", "HOST"):
                doc = spec_doc()
                if place == "headers":
                    doc["request"]["headers"] = {name: "x"}
                else:
                    doc["request"]["init_data"] = {"in": "header", "name": name}
                with self.assertRaises(tg_http.SpecError, msg=(place, name)) as caught:
                    self.read(doc)
                text = str(caught.exception)
                self.assertIn("the plugin sets these header names itself", text)
                for one in listed:
                    self.assertIn(one, text)
        doc = spec_doc()
        doc["request"]["headers"] = {"Content-Type": "text/plain"}
        self.write_spec(doc)
        self.assertEqual(self.run_case("initdata-forgery"), 2)                                       # the real command says it too, before anything is sent
        self.assertIn("Content-Type", self.err.getvalue())
        self.assertIn("Transfer-Encoding", self.err.getvalue())
        self.assertEqual(self.server.requests, [])

    def test_the_spec_is_typed_and_bounded(self):
        bad = []
        doc = spec_doc()
        doc["extra"] = 1
        bad.append(doc)
        doc = spec_doc()
        doc["schema"] = "other"
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["headers"] = {"X-One": "a\r\nX-Two: b"}                         # header injection
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["headers"] = {"Content-Length": "5"}
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["path"] = "/a/../b"
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["path"] = "api"
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["method"] = "TRACE"
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["success"] = {"status": [99]}
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["init_data"] = {"in": "json", "name": "initData"}
        doc["request"]["method"] = "GET"
        bad.append(doc)
        doc = spec_doc()
        doc["webhook"]["secret_env"] = "LD_PRELOAD"
        bad.append(doc)
        doc = spec_doc()
        doc["token_env"] = "bad name"
        bad.append(doc)
        doc = spec_doc()
        doc["user"] = {"id": True}
        bad.append(doc)
        doc = spec_doc()
        doc["other_user"] = {"id": initdata.DEMO_USER["id"]}
        bad.append(doc)
        doc = spec_doc()
        doc["request"]["json"] = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": 1}}}}}}}}
        bad.append(doc)
        for doc in bad:
            with self.assertRaises(tg_http.SpecError, msg=json.dumps(doc)[:120]):
                self.read(doc)
        path = self.run_dir / "telegram" / tg_http.SPEC_NAME
        path.write_text("[" * 100)
        with self.assertRaises(tg_http.SpecError):
            tg_http.read_spec(path, self.run_dir)
        path.write_text("{" + '"schema": "' + "x" * (importkit.JSON_BYTES + 5) + '"}')
        with self.assertRaises(tg_http.SpecError):
            tg_http.read_spec(path, self.run_dir)

    def test_a_secret_variable_name_starts_with_tg_test_or_qa_or_is_one_the_scope_lists(self):               # final fix wave B2
        for name in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "HOME_SECRET", "TG_HOOK_PHRASE", "tg_test_lower", "TG_TEST", "QA", "XQA_PHRASE", "TG_TESTING"):
            for where in ("webhook", "token"):
                doc = spec_doc()
                if where == "webhook":
                    doc["webhook"]["secret_env"] = name
                else:
                    doc["token_env"] = name
                with self.assertRaises(tg_http.SpecError, msg=(where, name)) as caught:
                    self.read(doc)
                self.assertIn(name, str(caught.exception))
                self.assertIn("TG_TEST_", str(caught.exception))
        for name in ("TG_TEST_HOOK_PHRASE", "TG_TEST_BOT_TOKEN", "QA_PHRASE", "QA_X", "TG_TEST_A"):
            doc = spec_doc()
            doc["webhook"]["secret_env"] = name
            doc["token_env"] = name
            self.read(doc)
        doc = spec_doc()
        doc["webhook"]["secret_env"] = "CRM_WEBHOOK_PHRASE"                                                   # a name the scope lists as ${NAME} is the human's own choice, read when the scope was confirmed
        with self.assertRaises(tg_http.SpecError):
            self.read(doc)
        self.write_spec(doc)
        listed = tg_http.scope_variable_names(qa_guard.load_state(self.root).scope)
        self.assertNotIn("CRM_WEBHOOK_PHRASE", listed)
        scope = types.SimpleNamespace(roles=({"name": "admin", "secret": "${CRM_WEBHOOK_PHRASE}"}, {"name": "x", "n": 5}), targets=(types.SimpleNamespace(match="${QA_BOT}"),))
        self.assertEqual(tg_http.scope_variable_names(scope), frozenset({"CRM_WEBHOOK_PHRASE", "QA_BOT"}))
        spec = tg_http.read_spec(self.run_dir / "telegram" / tg_http.SPEC_NAME, self.run_dir, tg_http.scope_variable_names(scope))
        self.assertEqual(spec["webhook"]["secret_env"], "CRM_WEBHOOK_PHRASE")

    def test_the_command_refuses_a_foreign_variable_name_with_exit_2_before_anything_is_sent(self):          # final fix wave B2
        doc = spec_doc()
        doc["webhook"]["secret_env"] = "GITHUB_TOKEN"
        self.write_spec(doc)
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ambient-value-not-for-the-app"}):
            for case in ("initdata-forgery", "webhook-secret"):
                self.assertEqual(self.run_case(case), 2, case)
                self.assertIn("GITHUB_TOKEN", self.err.getvalue())
                self.assertIn("TG_TEST_", self.err.getvalue())
            self.assertEqual(self.run_case("webhook-secret", "--dry-run"), 2)
        self.assertEqual(self.server.requests, [])
        self.assertNotIn("ambient-value-not-for-the-app", self.left_behind())

    def test_a_spec_over_its_own_limit_is_refused_and_one_at_the_limit_is_read(self):                       # MAX_SPEC_BYTES was a constant nobody passed on: a 70 KB spec was read
        path = self.run_dir / "telegram" / tg_http.SPEC_NAME
        body = json.dumps(spec_doc())
        path.write_text(body + " " * (tg_http.MAX_SPEC_BYTES - len(body)))                                  # exactly the limit: valid JSON, read
        self.assertEqual(path.stat().st_size, tg_http.MAX_SPEC_BYTES)
        self.assertEqual(tg_http.read_spec(path, self.run_dir)["request"]["path"], "/api/me")
        path.write_text(body + " " * (tg_http.MAX_SPEC_BYTES - len(body) + 1))                              # one byte over: refused, not cut
        self.assertEqual(path.stat().st_size, tg_http.MAX_SPEC_BYTES + 1)
        with self.assertRaises(tg_http.SpecError) as caught:
            tg_http.read_spec(path, self.run_dir)
        self.assertIn("cannot be read", str(caught.exception))
        path.write_text(json.dumps(spec_doc(request=dict(spec_doc()["request"], headers={"X-Pad": "a" * 400}))) + " " * 70000)
        self.assertEqual(self.run_case("initdata-forgery"), 2)                                              # the command refuses it too, before anything is sent
        self.assertEqual(self.server.requests, [])

    def test_a_spec_that_is_a_link_or_outside_the_telegram_folder_is_not_read(self):
        outside = self.root / "elsewhere.json"
        outside.write_text(json.dumps(spec_doc()))
        self.assertEqual(self.run_case("initdata-forgery", "--spec", "elsewhere.json"), 2)
        self.assertEqual(self.server.requests, [])
        link = self.run_dir / "telegram" / "link.json"
        link.symlink_to(outside)
        self.assertEqual(self.run_case("initdata-forgery", "--spec", str(link.relative_to(self.root))), 2)
        self.assertEqual(self.server.requests, [])


# ---------------------------------------------------------------- the guard and the scope

class Guard(Base):
    def test_http_cases_pass_the_real_gate_as_active_scan_for_a_scope_url_target(self):
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        call = self.seam.calls[-1]
        argv, inner = call["argv"], call["inner"]
        self.assertEqual((call["target"], call["class"], argv[argv.index("--surface") + 1], argv[argv.index("--run") + 1]), ("bot:@demo_bot", "active-scan", "telegram", RUN))
        self.assertNotIn("refusal", call)                                                         # the real gate let it through
        self.assertEqual(self.result()["status"], "clean")
        # the real reader reads the child as the active traffic it is: the guard command's class must cover it
        self.assertEqual(tools.required_class(inner), "active-scan")
        self.assertIsNone(qa_guard._gate(self.judge, inner, "bot:@demo_bot", "active-scan")[0])
        for lower in ("observe", "mutate"):
            self.assertEqual(qa_guard._gate(self.judge, inner, "bot:@demo_bot", lower)[0]["reason"], "class-too-low", lower)
        self.assertIn(self.url, inner)                                                           # the URL is a word of the command: the gate judges it as a target of its own

    def test_the_gate_reads_every_module_form_of_exec_as_active_scan_and_refuses_it_at_observe(self):          # `-mtg_http` and `-m scripts.tg_http` read as no class: observe allowed them
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        inner = self.seam.calls[-1]["inner"]
        tail = inner[inner.index("exec"):]                                                                    # exec --run R ... --url URL --spec FILE
        script = inner.index("-B") + 2
        forms = {"glued": ["-mtg_http"], "cluster": ["-Imtg_http"], "spaced": ["-m", "tg_http"], "dotted": ["-m", "scripts.tg_http"], "glued dotted": ["-mskills.telegram-qa.scripts.tg_http"],
                 "upper case": ["-m", "Scripts.TG_http"]}
        for name, module in forms.items():
            command = [inner[0], "-B"] + module + tail
            self.assertEqual(tools.required_class(command), "active-scan", name)
            self.assertEqual(qa_guard._gate(self.judge, command, "bot:@demo_bot", "observe")[0]["reason"], "class-too-low", name)
            self.assertEqual(qa_guard._gate(self.judge, command, "bot:@demo_bot", "mutate")[0]["reason"], "class-too-low", name)
            self.assertIsNone(qa_guard._gate(self.judge, command, "bot:@demo_bot", "active-scan")[0], name)
            plain = [inner[0], "-B"] + module + [w for w in tail if w != "exec"]
            self.assertIsNone(tools.required_class(plain), name)                                              # without `exec` the same module reads as no class
        del script
        for name, head in {"env -S module": ["env", "-S", "python3 -m tg_http"], "env -S script": ["env", "-S", "python3 tg_http.py"], "env --split-string": ["env", "--split-string=python3 -m Scripts.TG_http"],
                           "uv run glued": ["uv", "run", "-mtg_http"], "env -S uv": ["env", "-S", "uv run", "-mtg_http"],
                           "env -iS": ["env", "-iS", "python3 -m tg_http"], "env -vS": ["env", "-vS", "python3 tg_http.py"], "env -iS glued": ["env", "-iSpython3 -m tg_http"],
                           "env --split": ["env", "--split", "python3 -m tg_http"], "env --s=": ["env", "--s=python3 tg_http.py"], "env --split-str=": ["env", "--split-str=python3 -m Scripts.TG_http"]}.items():
            command = head + tail
            self.assertEqual(tools.required_class(command), "active-scan", name)
            self.assertEqual(qa_guard._gate(self.judge, command, "bot:@demo_bot", "observe")[0]["reason"], "class-too-low", name)
            self.assertIsNone(qa_guard._gate(self.judge, command, "bot:@demo_bot", "active-scan")[0], name)
            self.assertIsNone(tools.required_class(head + [w for w in tail if w != "exec"]), name)

    def test_the_gate_refuses_a_target_that_is_not_the_bot_or_the_url_of_the_scope(self):
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        inner = self.seam.calls[-1]["inner"]
        self.assertIsNotNone(qa_guard._gate(self.judge, inner, "bot:@other_bot", "active-scan")[0])             # another bot
        self.assertIsNotNone(qa_guard._gate(self.judge, inner, "cli:demo_bot", "active-scan")[0])               # the same name as a cli target
        elsewhere = [self.url[:-1].replace(str(self.port), str(self.port + 1)) + "/" if w == self.url else w for w in inner]
        self.assertEqual(elsewhere.count(self.url), 0)
        refusal = qa_guard._gate(self.judge, elsewhere, "bot:@demo_bot", "active-scan")[0]                       # another URL
        self.assertEqual(refusal["reason"], "argv-out-of-scope")

    def test_without_active_scan_in_the_scope_the_gate_refuses_and_a_refusal_is_not_a_pass(self):
        for bot_classes, url_classes in ((["observe", "mutate"], CLASSES), (CLASSES, ["observe", "mutate"])):
            (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(bot_classes, url_classes))
            confirm_scope(self.root, RUN)
            self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
            self.server.requests.clear()
            self.assertEqual(self.run_case("initdata-forgery"), 125)
            self.assertEqual(self.server.requests, [])                                           # nothing was sent
            doc = self.result()
            self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("refused", False, []))
            self.assertEqual(self.notes[-1][1]["status"], "failed")

    def test_a_refusal_prints_the_guards_reason_and_the_class_the_target_lacks(self):                  # A1, A3
        for bot_classes, url_classes, target in ((["observe", "mutate"], CLASSES, "bot-0"), (CLASSES, ["observe", "mutate"], "app")):
            (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(bot_classes, url_classes))
            confirm_scope(self.root, RUN)
            self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
            self.assertEqual(self.run_case("initdata-forgery"), 125)
            said = self.err.getvalue()
            self.assertIn("class-not-allowed", said)                                                # the guard's own word, for the bot target or (inside argv-out-of-scope) for the URL
            self.assertIn("`active-scan`", said)                                                    # the class the target lacks
            self.assertIn("`bot-0`" if target == "bot-0" else "the URL target", said)               # and which target lacks it
            self.assertIn("only the human adds a class to scope.yml", said)
            self.assertIn("class-not-allowed", self.result()["why"])                                # the result keeps it too
            self.assertIn("only the human adds", self.result()["why"])
        self.seam.refuse_with = (125, "", json.dumps({"verdict": "deny", "reason": "rate-limited", "target_id": "app", "detail": "x"}) + "\n")
        self.assertEqual(self.run_case("initdata-forgery"), 125)
        self.assertIn("the guard refused it (rate-limited)", self.err.getvalue())
        self.assertNotIn("only the human adds", self.err.getvalue())                                # the hint is for the missing class only
        self.seam.refuse_with = (125, "", "not json at all\n")
        self.assertEqual(self.run_case("initdata-forgery"), 125)
        self.assertIn("the guard refused it", self.err.getvalue())

    def test_a_hand_started_exec_that_lacks_the_class_says_who_adds_it(self):                         # A3
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(["observe", "mutate"], CLASSES))
        confirm_scope(self.root, RUN)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_http.main(["--root", str(self.root), "exec", "--run", RUN, "--case", "initdata-forgery", "--target", "bot:@demo_bot", "--url", self.url,
                                 "--spec", ".deep-qa/runs/%s/telegram/%s" % (RUN, tg_http.SPEC_NAME)])
        self.assertEqual(code, 4)
        self.assertIn("class-not-allowed", err.getvalue())
        self.assertIn("only the human adds a class to scope.yml", err.getvalue())

    def test_run_refuses_a_bot_or_url_that_is_not_in_the_scope_before_the_guard_is_asked(self):
        self.assertEqual(self.main("run", "--run", RUN, "--target", "bot:@other_bot", "--url", self.url, "--case", "initdata-forgery"), 2)
        other = "http://%s:%d/" % (LOOPBACK, self.port + 1)
        self.assertEqual(self.main("run", "--run", RUN, "--target", "bot:@demo_bot", "--url", other, "--case", "initdata-forgery"), 4)
        self.assertEqual(self.main("run", "--run", RUN, "--target", "bot:@demo_bot", "--url", self.url + "?x=1", "--case", "initdata-forgery"), 2)
        self.assertEqual(self.seam.calls, [])
        self.assertEqual(self.server.requests, [])

    def test_a_host_target_is_not_a_url_target(self):
        targets = [{"id": "bot", "kind": "bot", "match": "@demo_bot", "env": "local", "classes": CLASSES}, {"id": "h", "kind": "host", "match": LOOPBACK, "env": "local", "classes": CLASSES}]
        (self.root / ".deep-qa/scope.yml").write_text(_DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [],
                                                                                                "roles": [], "targets": targets}))
        confirm_scope(self.root, RUN)
        self.assertEqual(self.run_case("initdata-forgery"), 4)
        self.assertEqual(self.seam.calls, [])

    def test_no_secret_is_on_the_command_line_or_in_what_the_run_leaves(self):
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        self.assertEqual(self.run_case("webhook-secret"), 0)
        words = " ".join(" ".join(c["argv"]) for c in self.seam.calls)
        self.assertNotIn(TOKEN, words)
        self.assertNotIn(HOOK_SECRET, words)
        self.assertNotIn(TOKEN.split(":", 1)[1], words)
        behind = self.left_behind()
        self.assertNotIn(TOKEN, behind)
        self.assertNotIn(HOOK_SECRET, behind)
        # the token reaches the child through the environment, by its name, and the guard command carries only the name's variable through `env`
        self.assertEqual(self.seam.calls[0]["env"]["TG_TEST_BOT_TOKEN"], TOKEN)
        # every initData string that was sent is a credential: none of them, and no hash of them, is kept whole
        sent = [r["headers"].get("authorization", "")[4:] for r in self.server.requests if r["headers"].get("authorization")]
        self.assertGreater(len(sent), 5)
        for init in sent:
            self.assertNotIn(init, behind)
            for key, value in initdata.parse(init):
                if key == "hash" and value:
                    self.assertNotIn(value, behind)
        self.assertIn("hash=%2A%2A%2A", behind)                                                   # the masked form is what evidence keeps

    def test_a_missing_token_stops_before_anything_is_sent_and_the_webhook_case_needs_none(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TG_TEST_BOT_TOKEN")
            self.assertEqual(self.run_case("initdata-forgery"), 4)
            self.assertIn("TG_TEST_BOT_TOKEN", self.err.getvalue())
            self.assertEqual(self.server.requests, [])
            self.assertEqual(self.run_case("webhook-secret"), 0)

    def test_exec_started_by_hand_on_a_scope_without_active_scan_sends_nothing(self):                    # it sent nine forged strings on an observe-only scope and exited 0
        for bot_classes, url_classes in ((["observe", "mutate"], CLASSES), (CLASSES, ["observe", "mutate"]), (["observe"], ["observe"])):
            (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(bot_classes, url_classes))
            confirm_scope(self.root, RUN)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = tg_http.main(["--root", str(self.root), "exec", "--run", RUN, "--case", "initdata-forgery", "--target", "bot:@demo_bot", "--url", self.url,
                                     "--spec", ".deep-qa/runs/%s/telegram/%s" % (RUN, tg_http.SPEC_NAME)])
            self.assertEqual(code, 4, (bot_classes, url_classes))
            self.assertIn("active-scan", err.getvalue())
            self.assertEqual(self.server.requests, [])
        self.assertFalse((self.run_dir / "telegram/http").exists())                                         # and no result was made

    def test_the_child_checks_the_scope_again_when_it_is_started_by_hand(self):
        base = ["--root", str(self.root), "exec", "--run", RUN, "--case", "initdata-forgery", "--spec", ".deep-qa/runs/%s/telegram/%s" % (RUN, tg_http.SPEC_NAME)]
        other = "http://%s:%d/" % (LOOPBACK, self.port + 1)
        for extra, code in ((["--target", "bot:@other_bot", "--url", self.url], 2), (["--target", "bot:@demo_bot", "--url", other], 4)):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(tg_http.main(base + extra), code, extra)
        self.assertEqual(self.server.requests, [])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TG_TEST_BOT_TOKEN")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tg_http.main(base + ["--target", "bot:@demo_bot", "--url", self.url]), 4)
        self.assertEqual(self.server.requests, [])

    def test_dry_run_prints_the_guard_command_and_sends_nothing(self):
        self.assertEqual(self.run_case("initdata-replay", "--dry-run"), 0)
        command = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertIn("qa_guard.py", " ".join(command[:3]))
        self.assertEqual(command[command.index("--class") + 1], "active-scan")
        self.assertEqual(self.seam.calls, [])
        self.assertEqual(self.server.requests, [])

    def test_the_requests_follow_the_scopes_pace_one_at_a_time(self):
        from common import pace_for
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        count = len(self.server.requests)
        self.assertGreater(count, 8)
        self.assertEqual(len(self.sleeps), count - 1)
        self.assertEqual(set(self.sleeps), {pace_for(self.judge.state.scope, self.url).delay_ms / 1000.0})          # every wait is the scope's own, whole

    def slow_scope(self, rate):
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text(rate=rate))
        confirm_scope(self.root, RUN)
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)

    def guard_timeout(self):
        argv = self.seam.calls[-1]["argv"]
        return int(argv[argv.index("--timeout") + 1])

    def test_a_slow_scope_is_never_sped_up_and_the_guards_timeout_covers_every_request_at_its_deadline(self):
        self.slow_scope({"rps": 0.1, "burst": 1})                                                                 # one request every 10 seconds: the old cap of 5 made it 0.2 per second
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        count = len(self.server.requests)
        self.assertEqual(self.sleeps, [10.0] * (count - 1))
        # a valid run whose every answer takes the whole 20 second deadline still ends before the guard stops it, and the guard's slack is not the only room left
        worst = (count - 1) * 10 + count * tg_http.REQUEST_DEADLINE
        self.assertGreaterEqual(self.guard_timeout(), worst + tg_http.GUARD_HEADROOM)
        self.assertEqual(self.result()["status"], "clean")
        self.slow_scope({"rps": 0.01, "burst": 1})                                                                # the floor of a minute a request
        self.sleeps.clear()
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        self.assertEqual(set(self.sleeps), {60.0})
        self.assertGreaterEqual(self.guard_timeout(), 8 * 60 + 9 * tg_http.REQUEST_DEADLINE + tg_http.GUARD_HEADROOM)     # 660 s: the eight waits and nine slow answers
        self.assertLessEqual(self.guard_timeout() + 30, tg_http.MAX_TIMEOUT)

    def test_the_default_timeout_is_the_worst_case_up_to_the_limit_and_never_a_refusal_by_itself(self):
        self.slow_scope({"rps": 0.01, "burst": 1})
        with mock.patch.object(tg_http, "MAX_TIMEOUT", 600.0):                                                    # the worst case (about 700 s) is over the limit, the least (about 550 s) is not
            self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
            self.assertEqual(self.guard_timeout(), 600 - 30)
        least, worst = tg_http.timeout_bounds("initdata-forgery", 60.0)
        self.assertGreater(worst, 600)
        self.assertLess(least, 600)

    def test_a_case_that_cannot_finish_at_the_scopes_pace_inside_the_limit_is_refused_before_anything_is_sent(self):
        self.slow_scope({"rps": 0.1, "burst": 1})
        self.assertEqual(self.run_case("initdata-forgery", "--timeout", "100"), 4)                                # the eight 10-second waits, nine answers and the guard's slack need more
        self.assertIn("raise --timeout", self.err.getvalue())
        self.slow_scope({"rps": 0.01, "burst": 1})                                                                # the scope's floor, one request a minute: at least about 550 seconds
        self.assertEqual(self.run_case("initdata-forgery", "--timeout", "300"), 4)
        with mock.patch.object(tg_http, "MAX_TIMEOUT", 400.0):                                                    # where the limit is lower than even the least, the default is refused too
            self.assertEqual(self.run_case("initdata-forgery"), 4)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.seam.calls, [])

    def test_a_short_explicit_timeout_is_accepted_at_a_fast_scope_and_refused_below_the_least(self):               # 83 seconds were needed before: 5 seconds a request and a margin equal to the guard's slack
        self.slow_scope({"rps": 1, "burst": 1})
        least, _worst = tg_http.timeout_bounds("initdata-forgery", 1.0)
        self.assertLessEqual(least, 60)
        self.assertEqual(self.run_case("initdata-forgery", "--timeout", "60"), 0, self.err.getvalue())
        self.assertEqual(self.guard_timeout(), 30)                                                                # 60 given, 30 of them the guard's slack: the case has 30 seconds, 8 of them waits
        self.assertEqual(self.run_case("webhook-secret", "--timeout", "60"), 0)
        self.server.requests.clear()
        self.seam.calls.clear()
        self.assertEqual(self.run_case("initdata-forgery", "--timeout", "40"), 4)                                 # below the least: the waits, one second a request, the slack and the headroom
        self.assertEqual((self.server.requests, self.seam.calls), ([], []))
        self.assertEqual(self.run_case("initdata-forgery", "--timeout", "20"), 2)                                 # and below the guard's own minimum it is a usage error

    def test_the_bounds_count_every_request_of_a_case_and_the_webhook_settle(self):
        self.assertEqual(tg_http.PLANNED_REQUESTS, {"initdata-forgery": 9, "initdata-replay": 5, "user-substitution": 3, "webhook-secret": 4})
        extra = 30 + tg_http.GUARD_HEADROOM
        self.assertEqual(tg_http.timeout_bounds("user-substitution", 10.0), (2 * 10.0 + 3 * tg_http.MIN_REQUEST_SECONDS + extra, 2 * 10.0 + 3 * tg_http.REQUEST_DEADLINE + extra))
        self.assertEqual(tg_http.timeout_bounds("webhook-secret", 1.0, 2.0)[1], 3 * 1.0 + 4 * tg_http.REQUEST_DEADLINE + 4 * 2.0 + extra)
        self.assertGreater(tg_http.GUARD_HEADROOM, 0)
        for case in tg_http.CASES:                                                                                # the plan is never smaller than what a case really sends
            self.server.requests.clear()
            self.write_spec(spec_doc())
            self.run_case(case)
            if case == "user-substitution":
                continue
            self.assertLessEqual(len(self.server.requests), tg_http.PLANNED_REQUESTS[case], case)

    def test_the_wrapper_is_no_importer_and_its_documented_lines_read_as_no_class(self):
        self.assertFalse(any(path.endswith("/tg_http.py") for path in tools.IMPORTER_PATHS))
        self.assertNotIn("tg_http.py", tools.READ_ONLY_SCRIPTS)
        script = str(tg_http.Path(tg_http.__file__).resolve())
        for words in (["run", "--run", "R", "--target", "bot:@demo_bot", "--url", self.url, "--case", "initdata-forgery"], ["judge", "--run", "R"], ["--help"], ["run", "--help"]):
            self.assertIsNone(tools.required_class(["python3", script, *words]), words)          # `run` starts the guard itself, `judge` reads files: neither is traffic
        for words in (["exec", "--run", "R"], ["--root", ".", "exec", "--run", "R"]):
            self.assertEqual(tools.required_class(["python3", script, *words]), "active-scan", words)
        # the planted spelling with a table name is read as a class: the wrapper-documentation scan bites on it
        self.assertEqual(tools.required_class(["python3", script, "run", "--run", "R", "--case", "initdata-forgery", "--tool", "nuclei"]), "active-scan")


class ExecChecksConfirmationAndApproval(Base):
    """`exec` is started by the guard, but a hand start asks the guard's own judge (`qa_guard.Judge`, read-only) the same question first: the run's scope confirmation, and for a production target the approval of
    the flow. A refusal is exit 4 with no request sent."""

    PROD = "https://shop.example.test/"
    OWNER_TOKEN = "deep-qa-example-token"

    def exec_args(self, url=None, *extra):
        return ["--root", str(self.root), "exec", "--run", RUN, "--case", "initdata-forgery", "--target", "bot:@demo_bot", "--url", url or self.url,
                "--spec", ".deep-qa/runs/%s/telegram/%s" % (RUN, tg_http.SPEC_NAME), *extra]

    def exec_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return tg_http.main(list(args)), err.getvalue()

    def production(self):
        import approvals
        import ownership
        import paths
        targets = [{"id": "bot-0", "kind": "bot", "match": "@demo_bot", "env": "local", "classes": CLASSES},
                   {"id": "prod", "kind": "url", "match": self.PROD, "env": "production", "classes": CLASSES, "ownership": {"method": "well-known", "token": self.OWNER_TOKEN}}]
        (self.root / ".deep-qa/scope.yml").write_text(_DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L2", "lease_budget_eur": 0, "third_party": [],
                                                                                             "roles": [], "targets": targets}))
        confirm_scope(self.root, RUN)
        proof = ownership.Proof(target_id="prod", method="well-known", ok=True, checked_at=time.time(), match=self.PROD, token_sha256=ownership._sha256(self.OWNER_TOKEN), detail="test")
        ownership.save_proof(paths.cache_dir(self.root) / "ownership.json", proof)
        self.sha = qa_guard.need_scope(self.root).sha256
        self.approvals, self.paths = approvals, paths
        self.sent = []

        def fake(method, url, headers, body, **kw):
            self.sent.append(url)
            return tg_http.Response(200, {}, b'{"ok": true}' if len(self.sent) == 1 else b'{"ok": false}', False)
        mock.patch.object(tg_http, "HTTP", fake).start()

    def grant(self, **given):
        values = dict(run_id=RUN, target_id="prod", action_class="active-scan", flow="checkout", answer="yes, this one flow on production", scope_sha256=self.sha)
        values.update(given)
        return self.approvals.grant(self.paths.approvals_dir(self.root), **values)

    def test_a_hand_started_exec_with_the_confirmation_deleted_sends_nothing(self):
        import paths
        self.assertEqual(self.exec_main(*self.exec_args())[0], 0)                                                  # confirmed: it runs
        self.assertGreater(len(self.server.requests), 5)
        self.server.requests.clear()
        shutil.rmtree(str(paths.approvals_dir(self.root)))                                                         # the human's confirmation is gone
        code, err = self.exec_main(*self.exec_args())
        self.assertEqual(code, 4, err)
        self.assertIn("scope-unconfirmed", err)
        self.assertEqual(self.server.requests, [])
        confirm_scope(self.root, "20261214-130001-abcd")                                                           # a confirmation for another run is not this run's
        self.assertEqual(self.exec_main(*self.exec_args())[0], 4)
        self.assertEqual(self.server.requests, [])

    def test_a_scope_changed_after_it_was_confirmed_is_not_confirmed(self):
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_text() + "# a line the human has not seen\n")
        self.assertEqual(self.exec_main(*self.exec_args())[0], 4)
        self.assertEqual(self.server.requests, [])

    def test_a_production_target_needs_the_approval_of_the_flow_and_nothing_else_stands_in_for_it(self):
        self.production()
        code, err = self.exec_main(*self.exec_args(self.PROD))
        self.assertEqual(code, 4, err)
        self.assertEqual(self.sent, [])                                                                            # no approval at all
        self.grant()
        self.assertEqual(self.exec_main(*self.exec_args(self.PROD))[0], 4)                                         # a granted flow, but exec was not told which
        self.assertEqual(self.exec_main(*self.exec_args(self.PROD, "--flow", "other"))[0], 4)                      # another flow
        self.assertEqual(self.sent, [])
        self.assertEqual(self.exec_main(*self.exec_args(self.PROD, "--flow", "checkout"))[0], 0)                   # the granted one
        self.assertGreater(len(self.sent), 5)
        self.assertTrue(all(url.startswith("https://shop.example.test") for url in self.sent))

    def test_an_approval_for_another_class_run_target_or_scope_does_not_count(self):
        self.production()
        for given in ({"action_class": "mutate"}, {"run_id": "20261214-130002-abcd"}, {"target_id": "bot-0"}, {"scope_sha256": "0" * 64}):
            try:
                self.grant(**given)
            except ValueError:
                continue                                                                                           # the store refused it already
            self.assertEqual(self.exec_main(*self.exec_args(self.PROD, "--flow", "checkout"))[0], 4, given)
        self.assertEqual(self.sent, [])

    def test_run_hands_the_flow_to_the_child_and_to_the_guard(self):
        self.production()
        self.grant()
        (self.run_dir / "telegram" / tg_http.SPEC_NAME).write_text(json.dumps(spec_doc()))
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, "checkout")                   # the real guard builds its judge with the flow it is given
        code = self.main("run", "--run", RUN, "--target", "bot:@demo_bot", "--url", self.PROD, "--case", "initdata-forgery", "--flow", "checkout")
        self.assertEqual(code, 0, self.err.getvalue())
        call = self.seam.calls[-1]
        self.assertEqual(call["argv"][call["argv"].index("--flow") + 1], "checkout")                               # the guard looks for the approval
        self.assertEqual(call["inner"][call["inner"].index("--flow") + 1], "checkout")                             # and so does the child
        self.assertNotIn("refusal", call)
        self.judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)
        self.assertEqual(self.main("run", "--run", RUN, "--target", "bot:@demo_bot", "--url", self.PROD, "--case", "initdata-forgery"), 125)   # without the flow the real gate refuses it


# ---------------------------------------------------------------- initData forgery

class Forgery(Base):
    def test_a_correct_app_rejects_every_forged_variant_and_accepts_the_reorder(self):
        self.assertEqual(self.run_case("initdata-forgery"), 0, self.err.getvalue())
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("clean", True, []))
        self.assertEqual((doc["control"]["verdict"], doc["baseline"]["verdict"]), ("accepted", "rejected"))
        self.assertEqual(self.labels(doc), [v.name for v in initdata.forge_variants(initdata.sign({"user": {"id": 1}}, TOKEN, 1700000000), TOKEN)])
        verdicts = {v["label"]: v["verdict"] for v in doc["variants"]}
        self.assertEqual(verdicts.pop("reordered"), "accepted")
        self.assertEqual(set(verdicts.values()), {"rejected"})
        self.assertEqual(doc["notes"], [])

    def test_a_broken_app_accepts_forged_variants_and_each_finding_has_its_control(self):
        self.server.mode = "no_hash"
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        self.assertEqual(doc["control"]["verdict"], "accepted")
        names = {f["variants"][0] for f in doc["findings"]}
        # the stand-in never checks the hash, so BOTH repeated-user strings pass: the hash cannot cover `user` (one finding for the pair, task 20 fix round 1)
        self.assertEqual(names, {"user-edited-old-hash", "hash-dropped", "other-token", "signature-swapped", "duplicate-keys-first"})
        pair = [f for f in doc["findings"] if f["variants"][0] == "duplicate-keys-first"][0]
        self.assertEqual(pair["variants"], ["duplicate-keys-first", "duplicate-keys-last"])
        for finding in doc["findings"]:
            self.assertEqual((finding["oracle"], finding["control"], finding["confidence"]), ("initdata-forgery-accepted", "control", "high"))
            self.assertEqual(finding["evidence"]["control_status"], 200)
        self.assertEqual(doc["baseline"]["verdict"], "rejected")                                  # no initData at all was refused: the success rule can tell

    def test_the_control_goes_first_and_a_failed_control_is_incomplete_not_a_finding_and_not_clean(self):
        self.server.mode = "deny"                                                                # the wrong token on the app's side: everything is 401
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["findings"], doc["variants"]), ("incomplete", False, [], []))
        self.assertIn("control", doc["why"])
        self.assertEqual(len(self.server.requests), 1)                                           # nothing but the control was sent
        self.assertEqual(self.notes[-1][1]["status"], "failed")

    def test_the_first_request_is_the_control_with_the_valid_string(self):
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        first = self.server.requests[0]
        init = first["headers"]["authorization"][4:]
        self.assertTrue(initdata.verify(init, TOKEN, now=int(time.time()), max_age=60).ok)
        self.assertEqual(dict(initdata.parse(init))["query_id"][:3], "AAH")

    def test_an_endpoint_that_needs_no_initData_makes_the_case_incomplete(self):
        self.server.mode = "public"
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"], doc["variants"]), ("incomplete", [], []))
        self.assertIn("no initData", doc["why"])
        self.assertEqual(doc["baseline"]["verdict"], "accepted")

    def test_an_app_that_needs_the_hash_last_is_a_note_never_a_finding(self):
        self.server.mode = "hash_last"
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"]), ("clean", []))
        self.assertTrue(any("does not sort" in n for n in doc["notes"]))

    def test_an_unanswered_variant_makes_the_case_incomplete(self):
        real = tg_http.HTTP
        seen = []

        def flaky(method, url, headers, body, **kw):
            seen.append(1)
            if len(seen) == 5:
                raise tg_http.TransportError("reset")
            return real(method, url, headers, body, **kw)
        with mock.patch.object(tg_http, "HTTP", flaky):
            self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("incomplete", False))
        self.assertIn("no_answer", [v["verdict"] for v in doc["variants"]])

    def test_the_initdata_can_go_in_a_json_body_or_a_form_field(self):
        for place, body in (("json", {"json": {"action": "me"}}), ("form", {"form": {"action": "me"}})):
            self.server.requests.clear()
            doc = spec_doc()
            doc["request"].update(body)
            doc["request"]["init_data"] = {"in": place, "name": "initData"}
            self.write_spec(doc)
            seen = []
            real = tg_http.HTTP

            def capture(method, url, headers, data, **kw):
                seen.append((url, headers, data))
                return tg_http.Response(200, {}, b'{"ok": true}', False) if len(seen) == 1 else tg_http.Response(401, {}, b'{"ok": false}', False)
            with mock.patch.object(tg_http, "HTTP", capture):
                self.assertEqual(self.run_case("initdata-forgery"), 0)
            url, headers, data = seen[0]
            self.assertNotIn("initData", url)
            self.assertNotIn("Authorization", headers)
            self.assertIn(b"initData", data)
            self.assertEqual(headers["Content-Type"], "application/json" if place == "json" else "application/x-www-form-urlencoded")
            del real

    def test_a_mutation_that_skips_the_control_is_seen(self):                                  # the control is what makes a finding: take it away and the broken app's findings stop meaning anything
        self.server.mode = "deny"
        with mock.patch.object(tg_http, "_controls", lambda ctx, doc, valid, **kw: True):
            self.assertEqual(self.run_case("initdata-forgery"), 0)
        self.assertEqual(self.result()["findings"], [])                                          # "deny" accepts nothing: with the control skipped the case is "clean", which the real one never says
        self.assertEqual(self.result()["status"], "clean")
        self.server.requests.clear()
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        self.assertEqual(self.result()["status"], "incomplete")


# ---------------------------------------------------------------- replay and the auth_date

class Replay(Base):
    def test_an_app_that_never_checks_the_age_is_an_auth_date_finding_at_30_days(self):
        self.server.mode = "no_age"
        self.assertEqual(self.run_case("initdata-replay"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        self.assertEqual(len(doc["findings"]), 1)
        finding = doc["findings"][0]
        self.assertEqual((finding["oracle"], finding["confidence"], finding["control"]), ("auth-date-unchecked", "high", "control"))
        self.assertEqual(sorted(finding["evidence"]["accepted_ages_seconds"]), [initdata.WINDOW_SECONDS + initdata.STALE_MARGIN, initdata.FAR_SECONDS])
        self.assertEqual(doc["control"]["verdict"], "accepted")

    def test_a_window_longer_than_a_day_but_shorter_than_30_days_is_medium(self):
        self.server.mode = "week"
        self.assertEqual(self.run_case("initdata-replay"), 0)
        finding = self.result()["findings"][0]
        self.assertEqual((finding["confidence"], finding["evidence"]["accepted_ages_seconds"]), ("medium", [initdata.WINDOW_SECONDS + initdata.STALE_MARGIN]))
        self.assertIn("longer than 24 hours", finding["evidence"]["window"])

    def test_a_replay_inside_the_window_is_the_window_length_not_a_bypass(self):
        self.assertEqual(self.run_case("initdata-replay"), 0)                                    # a correct app: it accepts the identical string a second time, inside 24 hours
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"]), ("clean", []))
        again = [v for v in doc["variants"] if v["label"] == "replay-in-window"][0]
        self.assertEqual(again["verdict"], "accepted")
        self.assertTrue(any("window length, not a bypass" in n for n in doc["notes"]))
        first, second = [r["headers"]["authorization"] for r in self.server.requests if r["headers"].get("authorization")][:2]
        self.assertEqual(first, second)                                                          # it really is the identical string
        stale = [initdata.parse(r["headers"]["authorization"][4:]) for r in self.server.requests if r["headers"].get("authorization")][2:]
        now = time.time()
        ages = sorted(round(now - int(dict(p)["auth_date"])) for p in stale)
        self.assertAlmostEqual(ages[0], initdata.WINDOW_SECONDS + initdata.STALE_MARGIN, delta=30)
        self.assertAlmostEqual(ages[1], initdata.FAR_SECONDS, delta=30)

    def test_a_failed_control_is_incomplete_in_the_replay_case_too(self):
        self.server.mode = "deny"
        self.assertEqual(self.run_case("initdata-replay"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"], len(self.server.requests)), ("incomplete", [], 1))


# ---------------------------------------------------------------- user substitution

class Substitution(Base):
    def test_a_server_that_trusts_the_id_in_the_path_is_a_finding_against_a_control_that_succeeded(self):
        self.write_spec(substitution_spec())
        self.server.orders = "trusting"
        self.assertEqual(self.run_case("user-substitution"), 0, self.err.getvalue())
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        self.assertEqual((doc["control"]["verdict"], doc["control"]["user_id"]), ("accepted", str(initdata.DEMO_USER["id"])))
        finding = doc["findings"][0]
        self.assertEqual((finding["oracle"], finding["confidence"], finding["variants"]), ("user-id-substitution", "high", ["other-user-id"]))
        paths = [r["path"] for r in self.server.requests]
        self.assertEqual(paths[0], "/api/users/%d/orders" % initdata.DEMO_USER["id"])               # the control names the user's own id first
        self.assertEqual(paths[-1], "/api/users/%d/orders" % (initdata.DEMO_USER["id"] + 1))
        inits = {r["headers"]["authorization"] for r in self.server.requests if r["headers"].get("authorization")}
        self.assertEqual(len(inits), 1)                                                          # the test request carries the SAME initData as the control: only the named id changes

    def test_a_correct_server_is_clean(self):
        self.write_spec(substitution_spec())
        self.assertEqual(self.run_case("user-substitution"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"], doc["variants"][0]["status"]), ("clean", [], 403))

    def test_user_id_substitution_needs_a_control_that_succeeds_first(self):
        self.write_spec(substitution_spec(path="/api/people/{user_id}"))                      # a route the app does not have: the control is a 404
        self.server.orders = "trusting"
        self.assertEqual(self.run_case("user-substitution"), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"], doc["variants"]), ("incomplete", [], []))
        self.assertEqual(len(self.server.requests), 1)

    def test_a_spec_that_names_no_user_placeholder_is_incomplete(self):
        self.assertEqual(self.run_case("user-substitution"), 0)                                  # the default spec's path holds no {user_id}
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"]), ("incomplete", []))
        self.assertIn("{user_id}", doc["why"])
        self.assertEqual(self.server.requests, [])

    def test_the_id_can_be_a_query_or_json_value(self):
        for part in ({"query": {"uid": "{user_id}"}}, {"json": {"uid": "{user_id}"}}):
            doc = spec_doc()
            doc["request"].update(part)
            doc["request"]["success"] = {"status": [200]}
            self.write_spec(doc)
            self.server.requests.clear()
            self.assertEqual(self.run_case("user-substitution"), 0)
            blob = " ".join(r["path"] + r["body"].decode() for r in self.server.requests)
            self.assertIn("uid", blob)
            self.assertIn(str(initdata.DEMO_USER["id"] + 1), blob)


# ---------------------------------------------------------------- the webhook

class Webhook(Base):
    def close_log(self, records=None, dropped=0, capped=False):
        path = Path(self.server.log_path)
        lines = path.read_text().splitlines()
        if capped:
            lines.append(json.dumps({"incomplete": True, "reason": "the log reached its cap", "records": len(lines)}, separators=(",", ":")))
        lines.append(json.dumps({"end": True, "records": len(lines) if records is None else records, "dropped": dropped}, separators=(",", ":")))
        path.write_text("\n".join(lines) + "\n")

    def judge_cmd(self, *extra):
        return self.main("judge", "--run", RUN, *extra)

    def test_four_header_shapes_are_sent_and_the_result_waits_for_a_closed_log(self):
        self.assertEqual(self.run_case("webhook-secret"), 0, self.err.getvalue())
        shapes = [r["headers"].get(tg_http.SECRET_HEADER.lower()) for r in self.server.requests]
        self.assertEqual(len(shapes), 4)
        right, none, wrong, bad = shapes[0], shapes[1], shapes[2], shapes[3]
        self.assertEqual(right, HOOK_SECRET)                                                     # the control: the right header
        self.assertIsNone(none)                                                                  # no header
        self.assertNotEqual(wrong, HOOK_SECRET)
        self.assertEqual(len(wrong), len(HOOK_SECRET))                                           # a wrong header of the right length
        self.assertTrue(re.fullmatch(r"[A-Za-z0-9_-]+", wrong))
        self.assertGreater(len(bad), 256)                                                        # a header of the wrong length and charset
        self.assertFalse(re.fullmatch(r"[A-Za-z0-9_-]+", bad))
        chats = [json.loads(r["body"])["message"]["chat"]["id"] for r in self.server.requests]
        self.assertEqual(len(set(chats)), 4)                                                     # each update names its own chat: the side effect of each can be told apart
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("pending_log", False, []))
        self.assertEqual(doc["log"]["state"], "incomplete")                                      # the bot made calls and the relay has not closed the log
        self.assertIn("tg_relay.py down", doc["why"])

    def test_a_webhook_that_ignores_the_secret_is_the_no_secret_finding_against_a_control_with_a_side_effect(self):
        self.server.hook = "open"                                                                # no secret check at all
        self.assertEqual(self.run_case("webhook-secret"), 0)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0, self.err.getvalue())
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("findings", True))
        finding = doc["findings"][0]
        self.assertEqual((finding["oracle"], finding["confidence"], finding["control"]), ("webhook-no-secret", "high", "right-header"))
        self.assertEqual(sorted(finding["variants"]), ["bad-shape-header", "no-header", "wrong-header"])
        by = {row["shape"]: row for row in doc["sent"]}
        self.assertEqual(by["right-header"]["effects"], ["sendMessage"])                         # the control produced its side effect first
        self.assertEqual({s: r["status"] for s, r in by.items()}, {"right-header": 200, "no-header": 200, "wrong-header": 200, "bad-shape-header": 200})

    def test_a_side_effect_without_the_right_header_is_the_webhook_no_secret_finding(self):
        # a server that checks only the length of the header: the wrong header of the right length is accepted, the others are not
        original = App.handle_any

        def lenient(handler):
            if urlsplit(handler.path).path == "/hook":
                given = handler.headers.get(tg_http.SECRET_HEADER)
                self.server.hook = "open" if given is not None and len(given) == len(HOOK_SECRET) else "strict"
            original(handler)
        with mock.patch.object(App, "handle_any", lenient):
            self.assertEqual(self.run_case("webhook-secret"), 0)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        doc = self.result()
        self.assertEqual(doc["findings"][0]["variants"], ["wrong-header"])

    def test_a_correct_webhook_is_clean_only_from_a_complete_log(self):
        self.assertEqual(self.run_case("webhook-secret"), 0)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("clean", True, []))
        by = {row["shape"]: row for row in doc["sent"]}
        self.assertEqual([by[s]["effect_count"] for s in tg_http.SHAPES], [1, 0, 0, 0])
        self.assertEqual([by[s]["status"] for s in tg_http.SHAPES], [200, 401, 401, 401])

    def test_an_incomplete_log_is_never_read_as_clean_or_as_a_finding(self):
        self.server.hook = "open"
        self.assertEqual(self.run_case("webhook-secret"), 0)
        cases = {"never closed": lambda: None, "capped": lambda: self.close_log(capped=True), "dropped": lambda: self.close_log(dropped=3)}
        original = Path(self.server.log_path).read_text()
        for name, close in cases.items():
            Path(self.server.log_path).write_text(original)
            close()
            self.assertEqual(self.judge_cmd(), 4, name)
            doc = self.result()
            self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("pending_log", False, []), name)
            self.assertEqual(doc["log"]["state"], "incomplete", name)
        Path(self.server.log_path).write_text(original)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        self.assertEqual(self.result()["status"], "findings")                                    # the same records, once the log is closed

    def test_a_missing_log_and_a_log_that_is_a_link_leave_the_case_pending(self):
        self.assertEqual(self.run_case("webhook-secret"), 0)
        log = Path(self.server.log_path)
        log.unlink()
        self.assertEqual(self.judge_cmd(), 4)
        self.assertEqual(self.result()["log"]["state"], "absent")
        target = self.root / "real.jsonl"
        target.write_text(json.dumps({"end": True, "records": 0, "dropped": 0}) + "\n")
        log.symlink_to(target)
        self.assertEqual(self.judge_cmd(), 4)
        self.assertEqual((self.result()["status"], self.result()["findings"]), ("pending_log", []))

    def test_a_control_with_no_side_effect_is_incomplete_never_a_finding_and_never_clean(self):
        self.server.hook_effect = False                                                          # the bot makes no Bot API call: the relay cannot see anything
        self.server.hook = "open"
        self.assertEqual(self.run_case("webhook-secret"), 0)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["findings"]), ("incomplete", False, []))
        self.assertIn("control", doc["why"])

    def test_a_record_for_another_chat_or_a_harmless_method_is_not_a_side_effect(self):
        self.assertEqual(self.run_case("webhook-secret"), 0)
        doc = self.result()
        noise = [{"method": "getMe", "query": "", "body": ""}, {"method": "sendMessage", "query": "", "body": json.dumps({"chat_id": 42})},
                 {"method": "sendMessage", "query": "chat_id=%d" % doc["sent"][1]["chat_id"], "body": ""},                  # a no-header chat, in the query
                 {"method": "answerCallbackQuery", "query": "", "body": json.dumps({"chat_id": doc["sent"][2]["chat_id"]})}]   # not in effect_methods
        Path(self.server.log_path).write_text("\n".join(json.dumps(r) for r in noise) + "\n")
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        doc = self.result()
        by = {row["shape"]: row for row in doc["sent"]}
        self.assertEqual(by["no-header"]["effects"], ["sendMessage"])                            # found through the query
        self.assertEqual(by["wrong-header"]["effects"], [])                                      # the method is not one the spec lists
        self.assertEqual(by["right-header"]["effect_count"], 0)                                  # so the control has none: incomplete
        self.assertEqual(doc["status"], "incomplete")

    def test_the_log_is_hostile_input_and_a_hostile_line_does_not_stop_the_judge(self):
        self.assertEqual(self.run_case("webhook-secret"), 0)
        doc = self.result()
        chat = doc["sent"][0]["chat_id"]
        esc = chr(27)
        lines = ["not json", json.dumps([1, 2]), json.dumps({"method": "send" + esc + "[31mMessage", "body": "{}"}), json.dumps({"method": ["x"], "body": 1}),
                 json.dumps({"method": "sendMessage", "query": "", "body": json.dumps({"chat_id": chat})}), "{" * 100]
        Path(self.server.log_path).write_text("\n".join(lines) + "\n")
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        self.assertEqual(self.result()["sent"][0]["effects"], ["sendMessage"])

    def test_the_four_probes_are_tried_even_when_the_first_got_no_answer_and_the_case_is_incomplete(self):
        real = tg_http.HTTP
        calls = []

        def first_fails(method, url, headers, body, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise tg_http.TransportError("refused")
            return real(method, url, headers, body, **kw)
        with mock.patch.object(tg_http, "HTTP", first_fails):
            self.assertEqual(self.run_case("webhook-secret"), 0)
        self.close_log()
        self.assertEqual(self.judge_cmd(), 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["findings"]), ("incomplete", []))

    def test_settle_time_is_waited_after_each_probe_and_the_spec_without_a_webhook_is_refused(self):
        doc = spec_doc()
        doc["webhook"]["settle_seconds"] = 7
        self.write_spec(doc)
        self.assertEqual(self.run_case("webhook-secret"), 0)
        self.assertEqual(self.sleeps.count(7.0), 4)
        doc = spec_doc()
        del doc["webhook"]
        self.write_spec(doc)
        self.assertEqual(self.run_case("webhook-secret"), 2)

    def test_judge_with_nothing_to_judge_is_a_usage_error(self):
        self.assertEqual(self.judge_cmd(), 2)
        self.assertEqual(self.main("judge", "--run", RUN, "--n", "9"), 2)


# ---------------------------------------------------------------- what comes back is hostile

class Bodies(Base):
    def hostile_spec(self):
        doc = spec_doc()
        doc["request"]["path"] = "/hostile"
        self.write_spec(doc)

    def test_response_bodies_go_through_termtext_clean_and_the_result_holds_no_terminal_byte(self):
        self.hostile_spec()
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        doc = self.result()
        text = json.dumps(doc, ensure_ascii=False)
        for forbidden in (chr(27), chr(7), "\u202e", chr(0x9b)):
            self.assertNotIn(forbidden, text)
        control = doc["control"]
        self.assertIn("<U+", control["body"])                                                    # what was hidden is shown as a token
        self.assertGreater(sum(control["hidden"].values()), 0)                                   # and counted
        self.assertEqual(len(control["body_sha256"]), 64)
        # the clean text is what termtext makes of the same bytes, not a second implementation
        import termtext
        raw = [r for r in self.server.requests][0]
        self.assertTrue(raw)
        with mock.patch.object(tg_http.termtext, "clean", wraps=termtext.clean) as spy:
            self.server.requests.clear()
            self.assertEqual(self.run_case("initdata-forgery"), 0)
        self.assertGreater(spy.call_count, 5)

    def test_a_body_that_echoes_the_initdata_and_the_token_is_masked_before_it_is_kept(self):
        self.hostile_spec()
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        behind = self.left_behind()
        self.assertNotIn(TOKEN, behind)
        sent = [r["headers"]["authorization"][4:] for r in self.server.requests if r["headers"].get("authorization")]
        self.assertTrue(sent)
        for init in sent:
            self.assertNotIn(init, behind)
        self.assertIn("***", self.result()["control"]["body"])

    def test_a_redirect_is_not_followed_and_its_target_is_not_kept_whole(self):
        doc = spec_doc()
        doc["request"]["path"] = "/redirect"
        self.write_spec(doc)
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        result = self.result()
        self.assertEqual((result["status"], result["control"]["status"]), ("incomplete", 302))
        self.assertEqual([r["path"] for r in self.server.requests], ["/redirect"])               # nothing was fetched from the Location
        self.assertIn("location", result["control"])
        self.assertIn("***", result["control"]["location"])                                       # the Location named the token: it is masked, not kept
        self.assertNotIn(TOKEN.replace(":", "%3A"), self.left_behind())
        self.assertNotIn(TOKEN, self.left_behind())

    def test_a_huge_body_is_bounded(self):
        doc = spec_doc()
        doc["request"]["path"] = "/big"
        doc["request"]["success"] = {"status": [200]}
        self.write_spec(doc)
        self.assertEqual(self.run_case("initdata-forgery"), 0)
        control = self.result()["control"]
        self.assertTrue(control["truncated"])
        self.assertLessEqual(control["body_bytes"], tg_http.MAX_BODY)
        self.assertLessEqual(len(control["body"]), tg_http.EXCERPT)

    def test_a_connection_that_never_answers_is_a_timeout_not_a_hang(self):
        import socket
        quiet = socket.socket()
        quiet.bind((LOOPBACK, 0))
        quiet.listen(1)
        self.addCleanup(quiet.close)
        started = time.monotonic()
        with self.assertRaises(tg_http.TransportError) as caught:
            tg_http.transport("GET", "http://%s:%d/" % (LOOPBACK, quiet.getsockname()[1]), {}, None, timeout=0.5)
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(tg_http.TransportError) as caught:
            tg_http.transport("GET", "http://%s:1/" % LOOPBACK, {}, None, timeout=2)
        self.assertEqual(caught.exception.kind, "refused")
        with self.assertRaises(tg_http.TransportError):
            tg_http.transport("GET", "ftp://example.test/", {}, None)


if __name__ == "__main__":
    unittest.main()
