"""Plan 5, task 16: Telegram layer 3, the Mini App under test (`tg_miniapp.py`, the stub of `telegram-web-app.js`, the launch environment and the fixed library of the generated spec).

No test starts a browser, Docker, Telegram or a network connection. The browser-side files run in Node (a `vm` context with a fake window for the stub and the launch environment, a fake Playwright `page` for the
library), and the generated project is read as text and by the scan that `pw_project.py test` runs before it starts anything. The one check that needs the pinned SDK package (`tma-node`, `@tma.js/sdk` 3.3.0) runs
with `DEEP_QA_SLOW=1` and, without the package, FAILS naming it (PF-33): it is never a skip that asserts nothing. Everything else about `mockTelegramEnv` (how many times it is called, with what) is asserted with a fake.
A test that needs Node runs the library's `.ts` file with Node's type stripping (`NODE_FLAGS`, node 22.6 or newer); with an older node or none it is SKIPPED with the version named, as in `test_tg_gen.py`
(the probe is `helpers.node_probe`, called with the same flags).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qsl

from helpers import *  # noqa: F401,F403
import cmdkit
import initdata
import origins
import provision
import qa_guard
import pw_project
import scope_yaml
import tg_miniapp
import tools
from scope import _DRAFT_HEADER, public_view

RUN = "20261215-100000-abcd"
APP = "https://shop.example.test/"
ASSETS = PLUGIN / "skills/telegram-qa/assets/telegram/miniapp"
REFERENCES = PLUGIN / "skills/telegram-qa/references"
TOKEN_SHAPED = re.compile(r"\d{6,10}:[A-Za-z0-9_-]{35}")
ESC = chr(27)
FRAGMENTS = ("`${1+1}`", "'\"", "*/", "</script>", "\\", "{{TITLE}}", "{{CONFIG}}", "${x}", "\\u0041", "%s", "<!--")


def hostile(*parts):
    return "".join(parts) or "".join(FRAGMENTS)


# ---------------------------------------------------------------- Node

NODE_PRELUDE = r"""
const fs = require('fs'), vm = require('vm'), url = require('url');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const say = (value) => process.stdout.write(JSON.stringify(value));
const fail = (error) => { process.stderr.write(String((error && error.stack) || error)); process.exit(1); };
"""


NODE_FLAGS = ("--experimental-strip-types", "--disable-warning=ExperimentalWarning")        # what the tests pass: node 22.6 to 22.17 need the first, newer ones accept it


def node_json(code, payload):
    """Run `code` (after the prelude) in Node with `payload` as JSON on stdin; the answer is the JSON the code prints. A test that needs a node that cannot run the library's TypeScript is SKIPPED with the
    version named (the probe passes the same flags this call does), as in `test_tg_gen.py`."""
    node, _version, reason = node_probe(NODE_FLAGS)
    if reason is not None:
        raise unittest.SkipTest(reason)
    done = subprocess.run([node, *NODE_FLAGS, "-e", NODE_PRELUDE + code], input=json.dumps(payload), capture_output=True, text=True, timeout=60,
                          env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/nonexistent")})
    if done.returncode != 0:
        raise AssertionError("node failed: %s" % done.stderr[-800:])
    return json.loads(done.stdout)


STUB_RUN = r"""
const touched = [];
const forbidden = (name) => function () { touched.push(name); throw new Error('network ' + name); };
const win = { __tgLaunch: input.launch, console, URLSearchParams, TextEncoder, setTimeout, performance: { now: () => 0, getEntriesByType: () => [] },
  fetch: forbidden('fetch'), XMLHttpRequest: forbidden('XMLHttpRequest'), WebSocket: forbidden('WebSocket'), EventSource: forbidden('EventSource'), Image: forbidden('Image'),
  postMessage: forbidden('postMessage'), open: forbidden('open'), navigator: { sendBeacon: forbidden('sendBeacon') } };
win.window = win; win.parent = { postMessage: forbidden('parent.postMessage') }; win.self = win; win.top = win.parent;
const context = vm.createContext(win);
for (const file of input.files) { vm.runInContext(fs.readFileSync(file, 'utf8'), context, { filename: file }); }
let result;
try { result = vm.runInContext(input.script, context); } catch (error) { result = { threw: String(error && error.message) }; }
const json = JSON.parse(JSON.stringify({ result, calls: win.__tgCalls, dropped: win.__tgDropped, error: win.__tgLaunchError || null, touched }));
say(json);
"""


def run_stub(script, launch=None, files=("stub-webapp.js",), extra_files=()):
    launch = launch if launch is not None else {"mode": "direct-link", "initData": "user=%7B%22id%22%3A1%7D&auth_date=1&hash=ab", "version": "9.0", "platform": "tdesktop", "themeParams": {"bg_color": "#ffffff"}}
    return node_json(STUB_RUN, {"launch": launch, "files": [str(ASSETS / f) for f in files] + list(extra_files), "script": script})


LIB_RUN = r"""
(async () => {
  const lib = await import(url.pathToFileURL(input.lib).href);
  const fn = new Function('lib', 'input', 'say', input.body);
  await fn(lib, input, say);
})().catch(fail);
"""


def run_lib_with(body, **extra):
    payload = {"lib": str(ASSETS / "tg-miniapp-lib.ts"), "body": "return (async () => { %s })();" % body}
    payload.update(extra)
    return node_json(LIB_RUN, payload)


# ---------------------------------------------------------------- project

def scope_text(app=APP, bots=("@demo_bot",), url_classes=("observe", "mutate")):
    targets = [{"id": "bot-%d" % i, "kind": "bot", "match": b, "env": "local", "classes": ["observe", "mutate"]} for i, b in enumerate(bots)]
    targets.append({"id": "app", "kind": "url", "match": app, "env": "local", "classes": list(url_classes)})
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps({"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets})


class Case(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "README.md": "x\n", "steps.json": "{}"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.notes = []
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        self.addCleanup(mock.patch.stopall)

    def cli(self, *args, env=None):
        return run_main(tg_miniapp, "--root", str(self.root), *args, cwd=self.root, env=env)

    def write(self, mode="direct-link", *extra, out="web/project", url=APP, env=None):
        return self.cli("write-project", "--run", RUN, "--url", url, "--mode", mode, "--out", out, *extra, env=env)

    def project(self, out="web/project"):
        return self.run_dir.joinpath(*out.split("/"))


def config_of(spec_text):
    """The JSON value of `const CONFIG = ...;` in a generated spec."""
    found = re.search(r"^const CONFIG = (.*?);\nconst ASSETS", spec_text, re.S | re.M)
    assert found is not None, "no CONFIG literal"
    return json.loads(found.group(1)), found


def title_of(spec_text):
    found = re.search(r"^const TITLE = (.*?);$", spec_text, re.M)
    return json.loads(found.group(1))


def without_literals(spec_text):
    """The spec with its two literals cut out: what is left is the template's own bytes."""
    _config, found = config_of(spec_text)
    out = spec_text[:found.start(1)] + "<CONFIG>" + spec_text[found.end(1):]
    return re.sub(r"^const TITLE = .*?;$", "const TITLE = <TITLE>;", out, flags=re.M)


class Modes(unittest.TestCase):
    def test_the_three_launch_modes_change_init_data(self):
        now = 1797000000
        direct = tg_miniapp.init_data_for("direct-link", now=now, start_param="promo-7", chat_type="supergroup", chat_instance="99")
        fields = dict(parse_qsl(direct))
        self.assertEqual((fields["start_param"], fields["chat_type"], fields["chat_instance"]), ("promo-7", "supergroup", "99"))
        self.assertNotIn("receiver", fields)
        self.assertEqual(json.loads(fields["user"])["id"], initdata.DEMO_USER["id"])
        menu = dict(parse_qsl(tg_miniapp.init_data_for("attachment-menu", now=now, start_param="att")))
        self.assertEqual((menu["chat_type"], json.loads(menu["receiver"])["id"], menu["start_param"]), ("private", tg_miniapp.DEMO_RECEIVER["id"], "att"))
        self.assertEqual(tg_miniapp.init_data_for("keyboard-button"), "")                                     # a keyboard-button launch has no initData
        defaults = dict(parse_qsl(tg_miniapp.init_data_for("direct-link", now=now)))
        self.assertEqual((defaults["chat_type"], "start_param" in defaults), ("sender", False))               # start_param only when given
        self.assertEqual(len({direct, tg_miniapp.init_data_for("attachment-menu", now=now), defaults["hash"]}), 3)
        # the fields of one mode are refused in another
        for field in ({"start_param": "x"}, {"chat_type": "private"}, {"chat_instance": "1"}):
            with self.assertRaises(ValueError):
                tg_miniapp.init_data_for("keyboard-button", **field)
        with self.assertRaises(ValueError):
            tg_miniapp.init_data_for("sideways")
        # the launch parameters carry the initData only in the modes that have it
        for mode, init in (("direct-link", direct), ("attachment-menu", tg_miniapp.init_data_for("attachment-menu", now=now))):
            params = dict(parse_qsl(tg_miniapp.launch_params(mode, init, platform="android", version="8.0")))
            self.assertEqual((params["tgWebAppData"], params["tgWebAppVersion"], params["tgWebAppPlatform"]), (init, "8.0", "android"), mode)
            self.assertIn("bg_color", json.loads(params["tgWebAppThemeParams"]))
        keyboard = dict(parse_qsl(tg_miniapp.launch_params("keyboard-button", "")))
        self.assertNotIn("tgWebAppData", keyboard)
        self.assertEqual((keyboard["tgWebAppVersion"], keyboard["tgWebAppPlatform"]), ("9.0", "tdesktop"))

    def test_launch_params_refuses_initdata_that_does_not_fit_the_mode(self):
        now = 1797000000
        direct = tg_miniapp.init_data_for("direct-link", now=now)
        menu = tg_miniapp.init_data_for("attachment-menu", now=now)
        for mode, init in (("keyboard-button", direct), ("direct-link", ""), ("attachment-menu", ""), ("direct-link", menu), ("attachment-menu", direct),
                           ("direct-link", "user=1&auth_date=1&hash=ab"), ("direct-link", "x" * (initdata.MAX_INIT_DATA + 1))):
            with self.assertRaises(ValueError, msg=(mode, init[:30])):
                tg_miniapp.launch_params(mode, init)
        for bad in ({"platform": "TD esktop"}, {"platform": ""}, {"platform": "x" * 40}, {"version": "9"}, {"version": "9.0.1"}, {"version": "a.b"}):
            with self.assertRaises(ValueError, msg=bad):
                tg_miniapp.launch_params("direct-link", direct, **bad)

    def test_init_data_is_signed_locally_with_a_fake_token_and_validates(self):
        now = 1797000000
        for mode in ("direct-link", "attachment-menu"):
            init = tg_miniapp.init_data_for(mode, now=now, start_param="s")
            verdict = initdata.verify(init, tg_miniapp.FAKE_TOKEN, now=now + 10, max_age=86400)          # the cross-check: the plugin's own validator accepts what the plugin signed
            self.assertEqual((verdict.ok, verdict.auth_date), (True, now), (mode, verdict.reason))
            self.assertFalse(initdata.verify(init, "222222:other-token", now=now).ok)                     # and it is the fake token that signed it
            self.assertFalse(initdata.verify(init.replace("Alice", "Mallory"), tg_miniapp.FAKE_TOKEN).ok)
            self.assertFalse(initdata.verify(init, tg_miniapp.FAKE_TOKEN, now=now + 90000, max_age=86400).ok)
            self.assertIn("signature", dict(parse_qsl(init)))                                              # the SDK refuses initData without one
        # the token is visibly fake and not token-shaped, so no secret scrubber has to excuse it
        self.assertIsNone(TOKEN_SHAPED.search(tg_miniapp.FAKE_TOKEN))
        self.assertIn("fake", tg_miniapp.FAKE_TOKEN)
        self.assertLess(len(tg_miniapp.FAKE_TOKEN), 30)
        self.assertIsNone(TOKEN_SHAPED.search(tg_miniapp.init_data_for("direct-link", now=now)))
        # build() cross-checks as well: the initData in the generated config verifies
        built = tg_miniapp.build("direct-link", APP, start_param="p")
        self.assertTrue(initdata.verify(built.config["launch"]["initData"], tg_miniapp.FAKE_TOKEN).ok)
        self.assertEqual(built.config["launch"]["launchParams"], tg_miniapp.launch_params("direct-link", built.config["launch"]["initData"]))
        self.assertEqual(built.config["launch"]["initData"], dict(parse_qsl(built.config["launch"]["launchParams"]))["tgWebAppData"])
        self.assertEqual(tg_miniapp.build("keyboard-button", APP).config["launch"]["initData"], "")


class Stub(unittest.TestCase):
    def test_the_stub_replaces_the_telegram_script_without_a_network_request(self):
        # (1) the route the library registers answers the Telegram client script with the stub, and every other route action stays unused
        fake_page = r"""
          const log = { routes: [], init: [], on: [] };
          const page = { route: async (matcher, handler) => { log.routes.push({ matcher, handler }); }, addInitScript: async (a, b) => { log.init.push([typeof a, a && a.content ? a.content : null, b === undefined ? null : b]); },
                         on: (name) => { log.on.push(name); } };
          const cfg = { url: 'https://shop.example.test/', sdk: false, launch: { initData: input.init, platform: 'tdesktop', version: '9.0' } };
          await lib.begin(page, cfg, { stub: 'STUB-BODY', env: 'ENV-BODY', sdk: 'SDK-BODY' });
          const calls = [];
          const route = { fulfill: async (o) => calls.push(['fulfill', o]), continue: async () => calls.push(['continue']), abort: async () => calls.push(['abort']), fetch: async () => calls.push(['fetch']) };
          await log.routes[0].handler(route);
          const matches = input.urls.map((u) => [u, log.routes[0].matcher(new URL(u))]);
          say({ kinds: log.routes.map((r) => typeof r.matcher), calls, matches, init: log.init.map((i) => [i[0], i[1]]), on: log.on });
        """
        positives = ("https://telegram.org/js/telegram-web-app.js?65", "https://telegram.org/js/telegram-web-app.js", "https://telegram.org/js/telegram-web-app.js?v=a/b", "https://TELEGRAM.ORG/js/telegram-web-app.js?x=%2F..%2F",
                     "https://telegram.org:443/js/telegram-web-app.js?65#frag")
        negatives = ("https://telegram.org/js/telegram-web-app.js.map", "https://telegram.org/js/telegram-web-app.js/x", "https://telegram.org/js/other.js", "https://telegram.org/js/telegram-web-app.css",
                     "https://telegram.org/x/js/telegram-web-app.js", "https://telegram.org/js/telegram-web-app.js%2F..", "https://shop.example.test/static/telegram-web-app.js", "https://shop.example.test/js/telegram-web-app.js",
                     "https://telegram.org.shop.example.test/js/telegram-web-app.js", "https://telegram-org.example.test/js/telegram-web-app.js", "http://telegram.org/js/telegram-web-app.js",
                     "https://telegram.org:8443/js/telegram-web-app.js", "https://web.telegram.org/js/telegram-web-app.js", "https://shop.example.test/?u=https://telegram.org/js/telegram-web-app.js")
        out = run_lib_with(fake_page, init="user=1&hash=" + "a" * 64, urls=list(positives + negatives))
        self.assertEqual(out["kinds"], ["function"])                                                         # one route, matched by a predicate over the parsed URL, not by a glob
        self.assertEqual([c[0] for c in out["calls"]], ["fulfill"])                                          # fulfilled, never continued, aborted or fetched
        self.assertEqual((out["calls"][0][1]["body"], out["calls"][0][1]["status"]), ("STUB-BODY", 200))
        self.assertIn("javascript", out["calls"][0][1]["contentType"])
        self.assertEqual(out["init"], [["function", None]])                                                  # no SDK: only the launch data is injected
        self.assertEqual(out["on"], ["request"])
        self.assertEqual({u: m for u, m in out["matches"]}, {**{u: True for u in positives}, **{u: False for u in negatives}})
        # (2) the stub opens no connection: nothing it exports touches the network, and the file names no network API
        text = "\n".join(re.sub(r"//.*$", "", line) for name in ("stub-webapp.js", "launch-env.js") for line in (ASSETS / name).read_text(encoding="utf-8").split("\n"))        # code, not comments
        for needle in ("fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon", "postMessage", "EventSource", "new Image", "importScripts", "http://", "https://", "telegram.org"):
            self.assertNotIn(needle, text.replace("telegram-web-app.js", ""), needle)
        run = run_stub(r"""
          const W = Telegram.WebApp; const seen = [];
          const visit = (o, prefix) => { for (const k of Object.keys(o)) { const v = o[k]; if (typeof v === 'function') { try { v.call(o, 'x', function () {}); } catch (e) { seen.push(prefix + k + ':' + e.message); } }
            else if (v && typeof v === 'object' && !Array.isArray(v) && /Button|Haptic|WebView/.test(k)) { visit(v, prefix + k + '.'); } } };
          visit(W, ''); visit(Telegram.WebView, 'WebView.'); __tgFire('mainButtonClicked'); seen.length;""")
        self.assertEqual(run["touched"], [])
        self.assertGreater(len(run["calls"]), 20)                                                            # a lot was called, nothing reached the network
        # (3) a stub built into the page stays one: the second load does not replace the first
        twice = run_stub("Telegram.WebApp.MainButton.show(); 1", files=("stub-webapp.js", "stub-webapp.js"))
        self.assertEqual([c["m"] for c in twice["calls"]], ["MainButton.show"])

    def test_the_policy_of_the_run_does_not_name_telegram_org(self):
        # the route answers, so telegram.org is not a third party of the run: the resolver rule would map the host nowhere
        root = make_project(self, {".deep-qa/scope.yml": scope_text()})
        self.assertNotIn("telegram.org", json.dumps(origins.build(public_view(qa_guard.load_state(root).scope))))

    def test_method_calls_are_recorded_for_main_button_and_send_data(self):
        out = run_stub(r"""
          const W = Telegram.WebApp;
          W.ready(); W.expand();
          W.MainButton.setText('Pay').show().enable();
          W.MainButton.onClick(function () { W.sendData('{"ok":true}'); });
          W.BackButton.show();
          W.openInvoice('https://pay.example.test/i/1', function () {});
          W.HapticFeedback.impactOccurred('light');
          __tgFire('mainButtonClicked');
          [W.MainButton.text, W.MainButton.isVisible, W.isExpanded, W.version, W.platform, (W.initDataUnsafe.user || {}).id, W.isVersionAtLeast('8.0'), W.isVersionAtLeast('9.1')];""", launch={
            "mode": "keyboard-button", "initData": "", "version": "9.0", "platform": "tdesktop", "themeParams": {}})
        names = [c["m"] for c in out["calls"]]
        for expected in ("ready", "expand", "MainButton.setText", "MainButton.show", "MainButton.enable", "MainButton.onClick", "BackButton.show", "openInvoice", "HapticFeedback.impactOccurred", "fire", "sendData"):
            self.assertIn(expected, names)
        self.assertEqual(names.index("fire") + 1, names.index("sendData"))                                   # the click handler ran when the event was fired
        by = {c["m"]: c for c in out["calls"]}
        self.assertEqual(by["MainButton.setText"]["a"], ["Pay"])
        self.assertEqual(by["openInvoice"]["a"][0], "https://pay.example.test/i/1")
        self.assertEqual(by["openInvoice"]["a"][1], "[function]")                                            # a callback is recorded as a word, never run or kept
        self.assertEqual(by["sendData"]["a"], ['{"ok":true}'])
        self.assertNotIn("x", by["sendData"])                                                                # a keyboard-button launch: sendData is honoured
        self.assertEqual(out["result"], ["Pay", True, True, "9.0", "tdesktop", None, True, False])           # no initData in this mode: initDataUnsafe is empty
        self.assertEqual([n for n in (c["n"] for c in out["calls"])], list(range(len(out["calls"]))))        # numbered in order
        # outside a keyboard-button launch the call is recorded and marked ignored; a bad payload throws, as the client's own script does
        out = run_stub(r"""
          const W = Telegram.WebApp; const outcome = [];
          W.sendData('hi');
          for (const bad of ['', 'x'.repeat(5000), 5, null]) { try { W.sendData(bad); outcome.push('no error'); } catch (e) { outcome.push(e.message); } }
          [W.initDataUnsafe.user.id, W.initDataUnsafe.auth_date, W.initDataUnsafe.chat_type, outcome];""", launch={
            "mode": "direct-link", "initData": "user=%7B%22id%22%3A7%7D&chat_type=sender&auth_date=1700000000&hash=ab", "version": "9.0", "platform": "ios", "themeParams": {}})
        self.assertEqual(out["result"], [7, 1700000000, "sender", ["WebAppDataInvalid"] * 4])
        sent = [c for c in out["calls"] if c["m"] == "sendData"]
        self.assertEqual(sent[0]["x"], "ignored: not a keyboard-button launch")
        self.assertTrue(all(c.get("x") == "invalid" for c in sent[1:]))

    def test_what_the_page_records_is_bounded(self):
        out = run_stub(r"""
          const W = Telegram.WebApp; const big = 'A'.repeat(1000000); const deep = { a: { b: { c: { d: { e: 1 } } } } }; const wide = {}; for (let i = 0; i < 100; i++) { wide['k' + i] = i; }
          const cyclic = {}; cyclic.self = cyclic; const trap = { get x() { throw new Error('boom'); } };
          W.showAlert(big); W.showPopup(deep); W.showPopup(wide); W.showPopup(cyclic); W.showPopup(trap); W.showPopup(Array(100).fill('z')); W.showAlert('a', 'b', 'c', 'd', 'e', 'f');
          for (let i = 0; i < 700; i++) { W.ready(); }
          [Object.prototype.hasOwnProperty.call(Object.prototype, 'polluted'), typeof ({}).polluted];""")
        calls = out["calls"]
        self.assertEqual(len(calls), 500)
        self.assertEqual(out["dropped"], 7 + 700 - 500 + 0)
        first = calls[0]["a"][0]
        self.assertLessEqual(len(first), 203)
        self.assertTrue(first.endswith("..."))
        self.assertEqual(calls[1]["a"][0], {"a": {"b": {"c": "[object]"}}})                                  # depth three
        self.assertEqual(len(calls[2]["a"][0]), 20)                                                          # twenty keys
        self.assertEqual(calls[3]["a"][0], {"self": {"self": {"self": "[object]"}}})                         # a cycle ends at the depth limit
        self.assertEqual(calls[4]["a"][0], "[unreadable]")                                                   # a getter that throws is recorded as a word, the call still runs
        self.assertEqual(len(calls[5]["a"][0]), 20)
        self.assertEqual(len(calls[6]["a"]), 4)                                                              # four arguments at most
        # a page-chosen key never reaches a prototype
        hostile_keys = run_stub(r"""const o = JSON.parse('{"__proto__": {"polluted": 1}, "ok": 2}'); Telegram.WebApp.showPopup(o); ({}).polluted === undefined""")
        self.assertTrue(hostile_keys["result"])
        self.assertEqual(hostile_keys["calls"][0]["a"][0], {"ok": 2})

    def test_a_handler_error_of_the_app_stays_an_error_of_the_page(self):
        out = node_json(r"""
          const errors = []; const win = { __tgLaunch: input.launch, console, URLSearchParams, TextEncoder, setTimeout: (fn) => { try { fn(); } catch (e) { errors.push(e.message); } } };
          win.window = win; vm.createContext(win);
          vm.runInContext(fs.readFileSync(input.file, 'utf8'), win);
          vm.runInContext("Telegram.WebApp.onEvent('themeChanged', function () { throw new Error('app bug'); }); Telegram.WebApp.onEvent('themeChanged', function () { globalThis.second = 1; }); __tgFire('themeChanged');", win);
          say({ errors, second: win.second });""", {"launch": {}, "file": str(ASSETS / "stub-webapp.js")})
        self.assertEqual(out, {"errors": ["app bug"], "second": 1})                                          # the other handler still ran

    def test_mock_telegram_env_is_called_once_with_reset_post_message(self):
        """With a fake SDK (the real package is checked below with DEEP_QA_SLOW=1): the launch environment calls `mockTelegramEnv` exactly once, with the launch parameters string, a function and `resetPostMessage: true`;
        its `onEvent` records the method and never calls `next`."""
        fake = r"""
          const seen = []; let nexted = 0;
          const store = {};
          const win = { __tgLaunch: input.launch, console, sessionStorage: { setItem: (k, v) => { store[k] = v; } } };
          win.window = win; win.tmajs = { sdk: { mockTelegramEnv: function (options) { seen.push(options); } } };
          vm.createContext(win);
          const code = fs.readFileSync(input.file, 'utf8');
          vm.runInContext(code, win); vm.runInContext(code, win); vm.runInContext(code, win);                  // a page that runs it three times still calls the SDK once
          const options = seen[0];
          options.onEvent({ name: 'web_app_ready', params: undefined }, () => { nexted += 1; });
          options.onEvent({ name: 'web_app_setup_main_button', params: { text: 'x'.repeat(1000), is_visible: true } }, () => { nexted += 1; });
          say({ store, count: seen.length, keys: Object.keys(options).sort(), launchParams: options.launchParams, reset: options.resetPostMessage, onEvent: typeof options.onEvent, nexted, calls: win.__tgCalls, error: win.__tgLaunchError || null });"""
        built = tg_miniapp.build("direct-link", APP, start_param="p")
        launch = built.config["launch"]
        out = node_json(fake, {"launch": launch, "file": str(ASSETS / "launch-env.js")})
        self.assertEqual((out["count"], out["keys"], out["reset"], out["onEvent"]), (1, ["launchParams", "onEvent", "resetPostMessage"], True, "function"))
        self.assertEqual(out["launchParams"], launch["launchParams"])
        self.assertEqual(out["store"], {"tma.js/launch-params": launch["launchParams"]})                    # the key SDK 4.x reads
        self.assertEqual(out["nexted"], 0)                                                                   # nothing is forwarded to a parent window
        self.assertEqual([c["m"] for c in out["calls"]], ["sdk.web_app_ready", "sdk.web_app_setup_main_button"])
        self.assertLessEqual(len(out["calls"][1]["a"][0]), 203)
        self.assertIsNone(out["error"])
        # without the SDK the environment says so instead of failing silently; without launch data too; an SDK that throws is reported, not raised
        for window, expected in (("{ __tgLaunch: input.launch, console }", "no-sdk"), ("{ console, tmajs: { sdk: { mockTelegramEnv() {} } } }", "no-launch"),
                                 ("{ __tgLaunch: input.launch, console, tmajs: { sdk: { mockTelegramEnv() { throw new Error('bad launch params'); } } } }", "mock-failed: bad launch params")):
            out = node_json("const win = %s; win.window = win; vm.createContext(win); vm.runInContext(fs.readFileSync(input.file, 'utf8'), win); say({ error: win.__tgLaunchError || null });" % window,
                            {"launch": launch, "file": str(ASSETS / "launch-env.js")})
            self.assertEqual(out["error"], expected)

    @slow_only
    def test_the_pinned_sdk_browser_build_boots_the_launch_environment(self):
        """The real `@tma.js/sdk` 3.3.0 `dist/index.iife.js` from the `tma-node` install: the launch environment mocks the environment and the SDK reads the initData back. Without the package this FAILS and names it."""
        try:
            directory = provision.install_dir("tma-node", provision.load_lock(), os.environ)
            bundle = directory / tg_miniapp.SDK_FILE
        except (provision.IntegrityError, ValueError, KeyError) as exc:
            self.fail("tools.lock.json has no usable tma-node entry: %s" % exc)
        if not bundle.is_file():
            self.fail("tma-node (@tma.js/sdk 3.3.0) is not installed, so the real browser build cannot be checked: ask the owner for `provision.py install --tool tma-node --yes` (looked for %s)" % tg_miniapp.SDK_FILE)
        import hashlib
        pin = provision.load_lock()["tools"]["tma-node"]["files"][tg_miniapp.SDK_FILE]
        self.assertEqual((len(bundle.read_bytes()), hashlib.sha256(bundle.read_bytes()).hexdigest()), (pin["bytes"], pin["sha256"]), "the installed browser build is not the pinned file")
        self.assertEqual(tg_miniapp._read_sdk(os.environ), bundle.read_bytes())                                   # the command's own reader accepts the real install
        built = tg_miniapp.build("direct-link", APP, start_param="s1", sdk=bundle.read_bytes())
        out = node_json(r"""
          const store = {}; const posted = [];
          const win = { __tgLaunch: input.launch, console, URLSearchParams, URL, TextEncoder, setTimeout, performance: { now: () => 0, getEntriesByType: () => [] },
            sessionStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; } },
            location: { hash: '', href: 'https://shop.example.test/', search: '' }, addEventListener() {}, removeEventListener() {}, document: {}, navigator: { userAgent: 'x' } };
          win.window = win; win.parent = { postMessage: () => posted.push(1) }; win.self = win; win.top = win.parent; win.postMessage = () => posted.push(1);
          vm.createContext(win);
          for (const file of input.files) { vm.runInContext(fs.readFileSync(file, 'utf8'), win, { filename: file }); }
          say({ error: win.__tgLaunchError || null, initData: win.tmajs.sdk.retrieveRawInitData(), posted: posted.length });""",
                        {"launch": built.config["launch"], "files": [str(bundle), str(ASSETS / "launch-env.js")]})
        self.assertIsNone(out["error"])
        self.assertEqual(out["initData"], built.config["launch"]["initData"])
        self.assertEqual(out["posted"], 0)
        self.assertTrue(initdata.verify(out["initData"], tg_miniapp.FAKE_TOKEN).ok)


class Library(unittest.TestCase):
    SECRETS = "user=%7B%22id%22%3A1001%7D&chat_type=sender&auth_date=1700000000&signature=" + "S" * 40 + "&hash=" + "a1" * 32

    def classify(self, req):
        return run_lib_with("const s = lib.secretsOf(input.init); say({ hits: lib.classifyRequest(input.req, s), secrets: s });", init=self.SECRETS, req=req)

    def test_init_data_in_a_url_is_the_initdata_in_url_candidate(self):
        digest = "a1" * 32
        # a URL that carries it: a query value, a path segment, and the whole string percent-encoded
        for url, where, name in (("https://shop.example.test/api/me?initData=" + digest, "query", "initData"),
                                 ("https://shop.example.test/api/me?tgWebAppData=" + self.SECRETS.replace("&", "%26").replace("=", "%3D"), "query", "tgWebAppData"),
                                 ("https://shop.example.test/api/auth/" + digest + "/me", "path", "")):
            hits = self.classify({"method": "GET", "url": url, "headers": {}, "postData": None})["hits"]
            self.assertEqual([(h["where"], h["name"]) for h in hits], [(where, name)], url)
            self.assertNotIn(digest, json.dumps(hits))                                                       # a hit names the place, never the value
        # where it is allowed to travel: a header, a JSON field, a form field
        found = {}
        for label, req in (("header", {"method": "POST", "url": "https://shop.example.test/api/me", "headers": {"authorization": "tma " + self.SECRETS}, "postData": None}),
                           ("json", {"method": "POST", "url": "https://shop.example.test/api/me", "headers": {}, "postData": json.dumps({"session": {"initData": self.SECRETS}})}),
                           ("form", {"method": "POST", "url": "https://shop.example.test/api/me", "headers": {}, "postData": "a=1&init_data=" + self.SECRETS.replace("&", "%26")}),
                           ("none", {"method": "GET", "url": "https://shop.example.test/api/me?page=2", "headers": {"accept": "*/*"}, "postData": None})):
            hits = self.classify(req)["hits"]
            found[label] = [(h["where"], h["name"], h["prefix"]) for h in hits]
        self.assertEqual(found["header"], [("header", "authorization", "tma ")])
        self.assertEqual(found["json"], [("json", "session.initData", "")])
        self.assertEqual(found["form"], [("form", "init_data", "")])
        self.assertEqual(found["none"], [])

    def test_an_initdata_in_url_hit_becomes_a_low_confidence_candidate_that_the_findings_store_accepts(self):          # no Node: the importer side of the oracle
        import findings
        import importkit
        import secrets_scrub
        in_url = {"method": "GET", "same_origin": True, "path": "/api/me", "where": "query", "name": "initData", "prefix": ""}
        in_header = {"method": "POST", "same_origin": True, "path": "/api/me", "where": "header", "name": "authorization", "prefix": "tma "}
        root = make_project(self, {})
        with secrets_scrub.active(root):
            shaped = tg_miniapp.shape(run_document(init_data_requests=[in_url, in_header]), "f1", 1, "passed")
            candidate = shaped["findings"][0]
            self.assertEqual([f["oracle"] for f in shaped["findings"]], ["initdata-in-url"])
            # a candidate, as the other importers write one: an id of `TG-` and 8 hex digits of surface, route, oracle and signature; low confidence, the verifier's to raise
            self.assertRegex(candidate["id"], r"TG-[0-9a-f]{8}")
            self.assertEqual(candidate["id"], importkit.candidate("telegram", "TG-", candidate["route"], candidate["oracle"], candidate["signature"])["id"])
            self.assertEqual((candidate["surface"], candidate["route"], candidate["confidence"], candidate["oracle_level"], candidate["kind"]), ("telegram", "GET /api/me", "low", 1, "security"))
            self.assertNotIn("high", json.dumps(candidate))
            self.assertNotIn("evidence", candidate)                                                              # tg_results adds the path of its copy below evidence/telegram/
            # the way Task 17 imports it: the evidence path of its own copy, then `findings.normalize`: accepted, and refused without that path
            raw = {key: candidate[key] for key in ("title", "surface", "kind", "severity", "oracle", "route", "signature", "oracle_level", "steps", "expected", "actual", "confidence")}
            raw.update(evidence=["evidence/telegram/f1-1.json"], reproductions={"passed": 1, "attempts": 1})
            stored = findings.normalize(raw)
            self.assertEqual((stored["oracle"], stored["status"] if "status" in stored else "new"), ("initdata-in-url", "new"))
            with self.assertRaises(findings.FindingError):
                findings.normalize({k: v for k, v in raw.items() if k != "evidence"})
            # the same hit twice is one candidate; a hit in a header is none
            twice = tg_miniapp.shape(run_document(init_data_requests=[in_url, in_url, in_header]), "f1", 1, "passed")
            self.assertEqual([f["id"] for f in twice["findings"]], [candidate["id"]])
            self.assertEqual((shaped["status"], shaped["auth_call"]), ("findings", {"method": "POST", "path": "/api/me", "in": "header", "name": "authorization", "prefix": "tma "}))
            clean = tg_miniapp.shape(run_document(init_data_requests=[in_header]), "f1", 1, "passed")
            self.assertEqual((clean["findings"], clean["status"]), ([], "clean"))
            self.assertEqual(clean["auth_call"]["in"], "header")                                                  # the call tg_http.py's spec describes: where the app takes initData
            other = tg_miniapp.shape(run_document(init_data_requests=[dict(in_url, path="/api/other")]), "f1", 1, "passed")
            self.assertNotEqual(other["findings"][0]["id"], candidate["id"])                                      # another route is another candidate

    def test_the_library_records_what_travels_and_keeps_no_value(self):
        body = r"""
          const init = input.init; const secrets = lib.secretsOf(init);
          const handlers = {}; const attached = []; let evaluations = 0;
          const page = { route: async () => {}, addInitScript: async () => {}, on: (name, fn) => { handlers[name] = fn; },
            evaluate: async () => { evaluations += 1;
              if (evaluations === 1) return { calls: input.calls, dropped: 3, error: null };
              return input.links; } };
          const cfg = { mode: 'direct-link', url: 'https://shop.example.test/', sdk: false, launch: { initData: init, platform: 'tdesktop', version: '9.0' } };
          const watch = await lib.begin(page, cfg, { stub: '', env: '', sdk: '' });
          const req = (method, url, headers, post) => ({ method: () => method, url: () => url, allHeaders: async () => headers, headers: () => headers, postData: () => post });
          const hash = init.match(/hash=([0-9a-f]+)/)[1];
          handlers.request(req('GET', 'https://shop.example.test/page?q=1', {}, null));
          handlers.request(req('GET', 'https://shop.example.test/api/' + hash + '?initData=' + hash, {}, null));
          handlers.request(req('POST', 'https://api.other.example.test/collect', { authorization: 'tma ' + init }, null));
          handlers.request(req('POST', 'https://shop.example.test/api/login', {}, JSON.stringify({ initData: init })));
          const testInfo = { attach: async (name, o) => attached.push([name, o.body, o.contentType]) };
          const result = await lib.finish(page, testInfo, cfg, watch);
          say({ attached, result });"""
        calls = [{"n": 0, "m": "ready", "a": []}, {"n": 1, "m": "openLink", "a": ["https://ads.example.test/x?id=1"]}, {"n": 2, "m": "openTelegramLink", "a": ["https://t.me/demo_bot"]}]
        links = [{"via": "a", "url": "https://shop.example.test/about"}, {"via": "a", "url": "https://cdn.example.test/z"}, {"via": "iframe", "url": "https://cdn.example.test/frame"},
                 {"via": "a", "url": "mailto:x@example.test"}, {"via": "form", "url": "javascript:void(0)"}]
        out = run_lib_with(body, init=self.SECRETS, calls=calls, links=links)
        name, text, kind = out["attached"][0]
        self.assertEqual((name, kind), ("deep-qa-miniapp", "application/json"))
        self.assertNotIn("a1" * 32, text)                                                                     # no value of initData in what is kept
        self.assertNotIn("S" * 40, text)
        result = json.loads(text)
        self.assertEqual((result["schema"], result["mode"], result["requests_seen"], result["calls_dropped"]), (tg_miniapp.RUN_SCHEMA, "direct-link", 4, 3))
        self.assertIn("hash=***", result["launch"]["init_data"])
        wheres = sorted((h["where"], h["same_origin"]) for h in result["init_data_requests"])
        self.assertEqual(wheres, [("header", False), ("json", True), ("path", True), ("query", True)])
        path_hit = next(h for h in result["init_data_requests"] if h["where"] == "path")
        self.assertEqual(path_hit["path"], "/api/***")                                                        # even the path is redacted
        origins_found = {row["origin"]: row for row in result["foreign_links"]}
        self.assertEqual(sorted(origins_found), ["https://ads.example.test", "https://cdn.example.test", "https://t.me"])
        self.assertEqual(origins_found["https://cdn.example.test"]["via"], ["a", "iframe"])
        self.assertEqual((origins_found["https://t.me"]["telegram_own"], origins_found["https://ads.example.test"]["telegram_own"]), (True, False))
        self.assertEqual(origins_found["https://ads.example.test"]["via"], ["openLink"])
        # the same attachment through `collect`'s reader
        shaped = shaped_in(self, result)
        self.assertEqual([f["oracle"] for f in shaped["findings"]], ["initdata-in-url", "initdata-in-url"])  # the query and the path
        self.assertEqual([m["oracle"] for m in shaped["manual"]], ["miniapp-foreign-origin-links"])
        self.assertEqual(shaped["auth_call"]["name"], "initData")                                             # the same-origin JSON field; the foreign header is not the app's own call
        self.assertEqual(shaped["call_counts"], {"ready": 1, "openLink": 1, "openTelegramLink": 1})

    def test_links_to_foreign_origins_are_listed_as_a_manual_finding(self):
        out = run_lib_with("say(lib.foreignOrigins(input.app, input.items));", app="https://shop.example.test:8443/shop/", items=[
            {"via": "a", "url": "https://shop.example.test:8443/other"}, {"via": "a", "url": "https://shop.example.test/other"},        # same origin / another port
            {"via": "a", "url": "http://shop.example.test:8443/x"}, {"via": "iframe", "url": "https://ads.example.test/f"},
            {"via": "a", "url": "https://ads.example.test/g"}, {"via": "a", "url": "tg://resolve?domain=demo_bot"}, {"via": "a", "url": "not a url"},
            {"via": "openTelegramLink", "url": "https://web.telegram.org/k/"}, {"via": "a", "url": "ftp://files.example.test/"}, {"via": "a"}, None])
        self.assertEqual([(r["origin"], r["via"], r["count"], r["telegram_own"]) for r in out], [
            ("http://shop.example.test:8443", ["a"], 1, False), ("https://ads.example.test", ["iframe", "a"], 2, False),
            ("https://shop.example.test", ["a"], 1, False), ("https://web.telegram.org", ["openTelegramLink"], 1, True)])
        # as a finding: a manual one, never a candidate
        shaped = shaped_in(self, run_document(foreign_links=out))
        self.assertEqual(shaped["findings"], [])
        self.assertEqual((shaped["manual"][0]["oracle"], len(shaped["manual"][0]["origins"])), ("miniapp-foreign-origin-links", 4))
        self.assertEqual(shaped["status"], "clean")                                                           # a manual item is not a finding: the run is complete and clean
        self.assertEqual(shaped_in(self, run_document())["manual"], [])
        # bounded: more than 50 origins are cut, not all kept
        many = run_lib_with("say(lib.foreignOrigins(input.app, input.items));", app=APP, items=[{"via": "a", "url": "https://h%d.example.test/" % i} for i in range(400)])
        self.assertLessEqual(len(many), 50)

    def test_a_step_is_data_for_a_fixed_interpreter(self):
        body = r"""
          const log = []; const locator = (sel) => ({ click: async () => log.push(['click', sel]), fill: async (t) => log.push(['fill', sel, t]) });
          const page = { locator, keyboard: { press: async (k) => log.push(['press', k]) }, evaluate: async (fn, arg) => { log.push(['fire', arg]); } };
          const expect = Object.assign((target) => ({ toContainText: async (t) => log.push(['text', t]), toBeVisible: async () => log.push(['visible']) }), { poll: (fn) => ({ toBeGreaterThanOrEqual: async (n) => log.push(['poll', n]) }) });
          await lib.runSteps(page, expect, input.steps);
          let refused = null; try { await lib.runSteps(page, expect, [{ op: 'run-code', code: 'x' }]); } catch (e) { refused = e.message; }
          say({ log, refused });"""
        steps = [{"op": "click", "selector": "text=Pay `x` ${y}"}, {"op": "fill", "selector": "#q", "text": hostile()}, {"op": "press", "key": "Enter"}, {"op": "expect-text", "text": "ok"},
                 {"op": "expect-visible", "selector": ".done"}, {"op": "expect-call", "name": "MainButton.show"}, {"op": "expect-call", "name": "sendData", "min": 2},
                 {"op": "fire", "event": "invoiceClosed", "payload": {"status": "paid"}}]
        out = run_lib_with(body, steps=steps)
        self.assertEqual(out["log"][0], ["click", "text=Pay `x` ${y}"])
        self.assertEqual(out["log"][1], ["fill", "#q", hostile()])                                           # the text arrives as an argument, unchanged
        self.assertEqual([entry[0] for entry in out["log"]], ["click", "fill", "press", "text", "visible", "poll", "poll", "fire"])
        self.assertEqual((out["log"][5][1], out["log"][6][1]), (1, 2))
        self.assertIn("not part of the schema", out["refused"])                                               # an op outside the fixed set is refused by the interpreter itself


def shaped_in(test, document, flow="f1", attempt=1, status="passed"):
    """`tg_miniapp.shape` inside the scrubbing scope of a project, as `collect` runs it."""
    import secrets_scrub
    with secrets_scrub.active(make_project(test, {})):
        return tg_miniapp.shape(document, flow, attempt, status)


def run_document(**extra):
    """An attachment of the spec (`deep-qa/tg-miniapp-run@1`) with the defaults of a quiet run."""
    doc = {"schema": tg_miniapp.RUN_SCHEMA, "mode": "direct-link", "sdk": False, "app_origin": "https://shop.example.test",
           "launch": {"platform": "tdesktop", "version": "9.0", "has_init_data": True, "init_data": "user=x&hash=***", "launch_error": None},
           "calls": [], "calls_dropped": 0, "requests_seen": 3, "init_data_requests": [], "init_data_requests_dropped": 0, "foreign_links": []}
    doc.update(extra)
    return doc


class Project(Case):
    def test_the_project_runs_under_the_existing_origin_policy(self):
        # the scope has a bot target and a url target: the policy skips the bot, lists the url, and allows the Mini App's origin and no other
        policy = origins.build(public_view(qa_guard.load_state(self.root).scope))
        self.assertEqual([(e["scheme"], e["host"], e["port"]) for e in policy["targets"]], [("https", "shop.example.test", 443)])
        self.assertEqual(policy["skipped"], [])
        self.assertTrue(origins.allowed(policy, APP + "api/me"))
        self.assertFalse(origins.allowed(policy, "https://telegram.org/js/telegram-web-app.js"))
        self.assertFalse(origins.allowed(policy, "https://other.example.test/"))
        (self.root / ".deep-qa/scope.yml").write_text(scope_text(bots=("@demo_bot", "@other_bot")))
        self.assertEqual(len(origins.build(public_view(qa_guard.load_state(self.root).scope))["targets"]), 1)               # more bots, the same one origin
        (self.root / ".deep-qa/scope.yml").write_text(scope_text())
        # write-project applies it: the app's URL is allowed, another origin and a bot are refused
        done = self.write("direct-link")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.write("direct-link", url="https://other.example.test/").returncode, 4)
        self.assertEqual(self.write("direct-link", url="https://telegram.org/").returncode, 4)
        for bad in ("bot:@demo_bot", "https://shop.example.test/?x=1", "https://shop.example.test/#f", "ftp://shop.example.test/", "https://user@shop.example.test/", "shop.example.test"):
            self.assertEqual(self.write("direct-link", url=bad).returncode, 2, bad)
        # the project that was written passes the scan `pw_project.py test` runs before it starts anything, spec and helper alike
        project = self.project()
        spec = "specs/tg-miniapp-direct-link.spec.ts"
        pw_project.check_spec(project, spec)
        self.assertEqual(pw_project.spec_helpers(project, spec), ["specs/tg-miniapp-lib.ts"])
        for relative in (spec, "specs/tg-miniapp-lib.ts"):
            self.assertIsNone(pw_project.refused_token((project / relative).read_text(encoding="utf-8"), "specs"), relative)
        # and the scan bites: the same spec with a request fixture is refused
        self.assertIsNotNone(pw_project.refused_token("import { test } from '../deep-qa-fixture.ts';\ntest('x', async ({ request }) => {});", "specs"))

    def test_write_project_writes_the_files_of_the_mode_below_the_run_only(self):
        done = self.write("attachment-menu", "--start-param", "att-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        project = self.project()
        self.assertEqual(sorted(summary["files"]), sorted(str(p.relative_to(project)) for p in project.rglob("*") if p.is_file()))
        for name in ("playwright.config.ts", "deep-qa-fixture.ts", "policy.ts", "package.json", "specs/tg-miniapp-lib.ts", "specs/tg-miniapp-attachment-menu.spec.ts", "miniapp/stub-webapp.js", "miniapp/launch-env.js"):
            self.assertTrue((project / name).is_file(), name)
        self.assertFalse((project / "miniapp/tma-sdk.iife.js").exists())                                        # no --sdk, no SDK file
        for name in pw_project.ASSET_FILES:                                                                       # the same bytes `pw_project.py init` writes
            self.assertEqual((project / name).read_bytes(), (pw_project.ASSETS / name).read_bytes(), name)
        for name in ("stub-webapp.js", "launch-env.js"):
            self.assertEqual((project / "miniapp" / name).read_bytes(), (ASSETS / name).read_bytes())
        self.assertEqual((project / "specs/tg-miniapp-lib.ts").read_bytes(), (ASSETS / "tg-miniapp-lib.ts").read_bytes())
        self.assertEqual(json.loads((project / "package.json").read_text()), {"private": True})
        text = (project / "specs/tg-miniapp-attachment-menu.spec.ts").read_text(encoding="utf-8")
        config, _found = config_of(text)
        self.assertEqual((config["mode"], config["url"], config["sdk"]), ("attachment-menu", APP, False))
        fields = dict(parse_qsl(config["launch"]["initData"]))
        self.assertEqual((fields["start_param"], "receiver" in fields), ("att-1", True))
        self.assertEqual(title_of(text), "Mini App launch (attachment-menu)")
        # the printed summary shows initData masked, never the hash or the signature
        self.assertIn("hash=%2A%2A%2A", summary["init_data"])
        self.assertNotIn(fields["hash"], done.stdout)
        self.assertNotIn(fields["signature"], done.stdout)
        self.assertEqual(summary["spec"], "specs/tg-miniapp-attachment-menu.spec.ts")
        # a second run rewrites the same files (a signed string goes stale after a day)
        self.assertEqual(self.write("attachment-menu", "--start-param", "att-2").returncode, 0)
        self.assertEqual(dict(parse_qsl(config_of((project / "specs/tg-miniapp-attachment-menu.spec.ts").read_text())[0]["launch"]["initData"]))["start_param"], "att-2")
        # the keyboard-button spec carries no initData
        self.assertEqual(self.write("keyboard-button", "--out", "web/project").returncode, 0)
        kb, _found = config_of((project / "specs/tg-miniapp-keyboard-button.spec.ts").read_text())
        self.assertEqual((kb["launch"]["initData"], "tgWebAppData" in kb["launch"]["launchParams"]), ("", False))

    def test_write_project_refuses_a_folder_outside_the_run_and_never_follows_a_link(self):
        outside = self.root / "outside"
        outside.mkdir()
        for out in ("..", "../x", "web/../../x", "/tmp/qa-sample", "web", "other/project", "web//project", "web/.", "web/project/..", "~/x", "web/a b", "web/" + "x" * 70, "web/a/b/c/d/e/f", ""):
            r = self.write("direct-link", out=out)
            self.assertEqual(r.returncode, 2, out)
        self.assertEqual(list(outside.iterdir()), [])
        # a link on the way, to a folder outside, is refused and nothing lands there
        web = self.run_dir / "web"
        web.mkdir()
        (web / "project").symlink_to(outside)
        r = self.write("direct-link")
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        (web / "project").unlink()
        # a link in the place of one file: refused, the target of the link is untouched
        project = self.project()
        (project / "specs").mkdir(parents=True)
        victim = self.root / "victim.txt"
        victim.write_text("keep")
        (project / "specs/tg-miniapp-lib.ts").symlink_to(victim)
        self.assertEqual(self.write("direct-link").returncode, 5)
        self.assertEqual(victim.read_text(), "keep")
        # a folder in the place of a file
        (project / "specs/tg-miniapp-lib.ts").unlink()
        (project / "specs/tg-miniapp-lib.ts").mkdir()
        self.assertEqual(self.write("direct-link").returncode, 5)
        # a run that does not exist
        r = self.cli("write-project", "--run", "20200101-000000-aaaa", "--url", APP, "--mode", "direct-link", "--out", "web/project")
        self.assertEqual(r.returncode, 2)

    def test_dry_run_changes_nothing(self):
        before = sorted(str(p) for p in self.root.rglob("*"))
        done = self.write("direct-link", "--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        self.assertTrue(summary["dry_run"])
        self.assertIn("specs/tg-miniapp-direct-link.spec.ts", summary["files"])
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), before)
        self.assertFalse((self.run_dir / "web").exists())
        # a dropped case under --dry-run says so as well
        dropped = self.write("direct-link", "--dry-run", "--start-param", "a\nb")
        self.assertEqual(dropped.returncode, 4)

    def fake_install(self, content="this.tmajs=this.tmajs||{};this.tmajs.sdk={mockTelegramEnv:function(){}};", marker=True):
        """A tma-node install folder with `content` as the browser build, and the lock that pins exactly that content."""
        import hashlib
        real = provision.load_lock()
        entry = real["tools"]["tma-node"]
        tools_dir = make_project(self, {})
        directory = tools_dir / "tma-node" / entry["version"]
        bundle = directory / tg_miniapp.SDK_FILE
        bundle.parent.mkdir(parents=True)
        bundle.write_text(content)
        if marker:
            provision._write_marker(directory, "tma-node", entry)
        data = content.encode("utf-8")
        lock = json.loads(json.dumps(real))
        lock["tools"]["tma-node"]["files"] = {tg_miniapp.SDK_FILE: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}}
        patch = mock.patch.object(provision, "load_lock", lambda *a, **k: lock)
        patch.start()
        self.addCleanup(patch.stop)
        return {"DEEP_QA_TOOLS_DIR": str(tools_dir)}, bundle, directory

    def test_sdk_needs_the_tma_node_install_and_copies_only_the_pinned_build(self):
        tools_dir = make_project(self, {})
        r = self.write("direct-link", "--sdk", env={"DEEP_QA_TOOLS_DIR": str(tools_dir)})
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("tma-node", r.stderr)
        self.assertIn("not installed", r.stderr)
        self.assertFalse((self.run_dir / "web").exists())                                                        # nothing was written
        env, bundle, directory = self.fake_install()
        done = self.write("direct-link", "--sdk", env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        project = self.project()
        self.assertEqual((project / "miniapp/tma-sdk.iife.js").read_bytes(), bundle.read_bytes())
        self.assertTrue(json.loads(done.stdout)["sdk"])
        self.assertTrue(config_of((project / "specs/tg-miniapp-direct-link.spec.ts").read_text())[0]["sdk"])
        pw_project.check_spec(project, "specs/tg-miniapp-direct-link.spec.ts")
        # the script installs nothing: it has no code path that starts an install
        source = (PLUGIN / "skills/telegram-qa/scripts/tg_miniapp.py").read_text(encoding="utf-8")
        for needle in ("subprocess", "os.system", "npm ", "pip ", "docker", "RUNNER"):
            self.assertNotIn(needle, source.replace("npm.", ""), needle)

    def test_the_sdk_build_is_injected_only_when_it_is_the_pinned_file_of_a_marked_install(self):
        def refused(env, code, why):
            shutil.rmtree(self.run_dir / "web", ignore_errors=True)
            r = self.write("direct-link", "--sdk", env=env)
            self.assertEqual(r.returncode, code, (why, r.stderr))
            self.assertFalse((self.run_dir / "web").exists(), why)                                              # nothing was written, so nothing can be injected
            return r.stderr
        # a file that differs from the pin: other content of the same size, other size, empty
        env, bundle, directory = self.fake_install()
        original = bundle.read_text()
        bundle.write_text(original.replace("mockTelegramEnv", "mockTelegramEnW"))
        self.assertIn("differs from the pin", refused(env, 5, "same size, other bytes"))
        bundle.write_text(original + " ")
        self.assertIn("plain file", refused(env, 4, "longer than the pin: not read"))
        bundle.write_text(original[:-1])
        self.assertIn("differs from the pin", refused(env, 5, "shorter"))
        bundle.write_text("")
        refused(env, 5, "empty")
        bundle.write_text(original)
        self.assertEqual(self.write("direct-link", "--sdk", env=env).returncode, 0)                              # the pinned bytes again: accepted
        # no install marker, or one for another version or another tool
        marker = directory / provision.MARKER
        saved = marker.read_text()
        marker.unlink()
        self.assertIn("no install marker", refused(env, 4, "no marker"))
        for change in ({"version": "0.0.1"}, {"name": "other-tool"}):
            marker.write_text(json.dumps(dict(json.loads(saved), **change)))
            refused(env, 4, str(change))
        marker.write_text("{not json")
        refused(env, 4, "a marker that is not JSON")
        marker.write_text(saved)
        # a link on a folder of the path (`dist`, `node_modules`) or in the place of the file is never followed, even to a file with the right bytes
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "index.iife.js").write_text(original)
        dist = bundle.parent
        moved = dist.with_name("dist-real")
        dist.rename(moved)
        dist.symlink_to(elsewhere)
        refused(env, 4, "a linked dist folder")
        dist.unlink()
        moved.rename(dist)
        bundle.unlink()
        bundle.symlink_to(elsewhere / "index.iife.js")
        refused(env, 4, "a linked file")
        bundle.unlink()
        bundle.write_text(original)
        modules = directory / "node_modules"
        modules.rename(directory / "node_modules-real")
        modules.symlink_to(directory / "node_modules-real")
        refused(env, 4, "a linked node_modules folder")
        modules.unlink()
        (directory / "node_modules-real").rename(modules)
        self.assertEqual(self.write("direct-link", "--sdk", env=env).returncode, 0)

    def test_the_committed_lock_pins_the_sdk_browser_build(self):
        entry = provision.load_lock()["tools"]["tma-node"]
        self.assertEqual(list(entry["files"]), [tg_miniapp.SDK_FILE])
        pin = entry["files"][tg_miniapp.SDK_FILE]
        self.assertRegex(pin["sha256"], r"[0-9a-f]{64}")
        self.assertEqual(pin["bytes"], 90481)                                                                     # dist/index.iife.js of @tma.js/sdk 3.3.0, from the tarball whose integrity the lockfile holds
        self.assertEqual(entry["upstream"]["pinned"], "3.3.0")

    def test_the_guard_reads_write_project_and_collect_as_no_class(self):
        for argv in (["python3", "skills/telegram-qa/scripts/tg_miniapp.py", "--root", ".", "write-project", "--run", "R", "--url", APP, "--mode", "direct-link", "--out", "web/project"],
                     ["python3", "-B", "tg_miniapp.py", "collect", "--run", "R", "--flow", "f1"], ["python3", "tg_miniapp.py", "write-project", "--help"]):
            self.assertIsNone(tools.required_class(argv), argv)                                                    # a file writer has no class: running the project goes through the guarded web-qa path


class Hostile(Case):
    def test_a_hostile_value_is_data_and_never_code(self):
        benign = tg_miniapp.build("direct-link", APP, start_param="p", chat_type="private", chat_instance="1", steps={"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click", "selector": "#a"}, {"op": "fill", "selector": "#b", "text": "t"}]})
        self.assertEqual(benign.notes, [])
        base = benign.files["specs/tg-miniapp-direct-link.spec.ts"].decode("utf-8")
        values = [hostile(), "`${1+1}`", "'\"\\", "*/ // /*", "</script><script>alert(1)</script>", "a\\", "{{TITLE}}{{CONFIG}}", "${x}\\u0041%s", "x" * 60, "\"; process.exit(1); //", "\\\"; require('child_process'); //", "<!-- -->", "\u00e9\u4e2d"]
        for value in values:
            for placement in ("start_param", "chat_type", "chat_instance", "selector", "text"):
                kwargs = {"start_param": "p", "chat_type": "private", "chat_instance": "1"}
                steps = [{"op": "click", "selector": "#a"}, {"op": "fill", "selector": "#b", "text": "t"}]
                if placement in kwargs:
                    kwargs[placement] = value
                elif placement == "selector":
                    steps[0]["selector"] = value
                else:
                    steps[1]["text"] = value
                built = tg_miniapp.build("direct-link", APP, steps={"schema": tg_miniapp.STEPS_SCHEMA, "steps": steps}, **kwargs)
                label = (placement, value[:30])
                if len(value) > 64 and placement in ("chat_type", "chat_instance"):
                    self.assertEqual((built.files, len(built.notes)), ({}, 1), label)                           # too long for its place: the case is dropped
                    continue
                self.assertEqual(built.notes, [], label)
                text = built.files["specs/tg-miniapp-direct-link.spec.ts"].decode("utf-8")
                config, _found = config_of(text)                                                                # the value is one JSON literal and reads back as what it was
                if placement in kwargs:
                    self.assertEqual(dict(parse_qsl(config["launch"]["initData"]))[placement], value, label)
                    self.assertTrue(initdata.verify(config["launch"]["initData"], tg_miniapp.FAKE_TOKEN).ok, label)
                else:
                    self.assertEqual(config["steps"][0 if placement == "selector" else 1][placement], value, label)
                self.assertEqual(without_literals(text), without_literals(base), label)                          # every other byte is the template's own
                self.assertEqual(title_of(text), "Mini App launch (direct-link)")
                self.assertIsNone(pw_project.refused_token(text, "specs"), label)                                # and the scan of `pw_project.py test` reads it as code that reaches nothing
                self.assertEqual(text.count("{{"), len(re.findall(r"\{\{", json.dumps(config))) if "{{" in value else 0, label)
                for line in text.split("\n"):
                    if not line.startswith(("const TITLE", "const CONFIG", "  ")):                                 # the literal spans lines that start with two spaces; all else is fixed text
                        self.assertNotIn(value, line, label) if len(value) > 3 else None
        # a value that holds the template's own placeholder syntax is not expanded a second time
        built = tg_miniapp.build("direct-link", APP, start_param="{{TITLE}}")
        text = built.files["specs/tg-miniapp-direct-link.spec.ts"].decode("utf-8")
        self.assertEqual(title_of(text), "Mini App launch (direct-link)")
        self.assertEqual(text.count("Mini App launch (direct-link)"), 1)
        self.assertEqual(without_literals(text), without_literals(base))
        # the literal is all ASCII, with the characters that end markup written as escapes
        self.assertTrue(all(ord(c) < 128 for c in tg_miniapp.literal({"a": "\u2028\u00e9</script>&<!--"})))
        self.assertNotIn("<", tg_miniapp.literal("</script>"))
        self.assertEqual(json.loads(tg_miniapp.literal({"a": "\u2028\u00e9</script>&<!--"})), {"a": "\u2028\u00e9</script>&<!--"})

    def test_a_value_that_cannot_be_emitted_drops_the_case_and_leaves_a_note(self):
        controls = ["a\nb", "a\rb", "a\x00b", "a\u2028b", "a\u2029b", "a\u0085b", "a\x1bb", "a\ud800b", "a\u202eb", "a\u200bb", "a\ufeffb", "a\ue000b", "a\u0378b", "a\x7fb", "\U000e0041"]
        for bad in controls:
            for place in ("start_param", "chat_type", "chat_instance"):
                built = tg_miniapp.build("direct-link", APP, **{place: bad})
                self.assertEqual(built.files, {}, (place, repr(bad)))
                self.assertEqual(len(built.notes), 1)
                self.assertIn(place, built.notes[0])
                self.assertNotIn(bad, built.notes[0])                                                              # a note names the rule, never the value
            for key, extra in (("selector", {"op": "click"}), ("text", {"op": "expect-text"})):
                step = dict(extra, **{key: bad})
                built = tg_miniapp.build("direct-link", APP, steps={"schema": tg_miniapp.STEPS_SCHEMA, "steps": [step]})
                self.assertEqual(built.files, {}, (key, repr(bad)))
        # too long, empty, wrong type
        for kwargs in ({"start_param": "x" * 513}, {"chat_type": "x" * 65}, {"chat_instance": ""}, {"start_param": 5}, {"chat_type": ["a"]}):
            self.assertEqual(tg_miniapp.build("direct-link", APP, **kwargs).files, {}, kwargs)
        self.assertEqual(tg_miniapp.build("direct-link", "https://shop.example.test/\n// x").files, {})
        self.assertEqual(tg_miniapp.build("keyboard-button", APP, start_param="x").files, {})                  # fields that do not belong to the mode
        # nothing at all reached disk: the command says exit 4 and the project folder is not made
        r = self.write("direct-link", "--start-param", "a\u2028b")
        self.assertEqual(r.returncode, 4)
        self.assertFalse((self.run_dir / "web").exists())
        self.assertEqual(json.loads(r.stdout)["dropped"], 1)
        self.assertIn("start_param", r.stderr)
        self.assertNotIn("\u2028", r.stderr + r.stdout)

    def test_steps_are_checked_against_a_fixed_schema(self):
        good = [{"op": "click", "selector": "#pay"}, {"op": "fill", "selector": "#q", "text": "x"}, {"op": "press", "key": "Enter"}, {"op": "expect-text", "text": "ok"},
                {"op": "expect-visible", "selector": ".done"}, {"op": "expect-call", "name": "MainButton.show", "min": 2}, {"op": "fire", "event": "mainButtonClicked"},
                {"op": "fire", "event": "invoiceClosed", "payload": {"url": "https://pay.example.test/i", "status": "paid"}}]
        steps, problems = tg_miniapp.check_steps({"schema": tg_miniapp.STEPS_SCHEMA, "steps": good})
        self.assertEqual((steps, problems), (good, []))
        self.assertEqual(tg_miniapp.check_steps(None), ([], []))
        bad_documents = [
            [], {"schema": "other", "steps": []}, {"schema": tg_miniapp.STEPS_SCHEMA}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [], "extra": 1}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": {}},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": ["click"]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "eval", "code": "1"}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click"}]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click", "selector": "#a", "code": "x"}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "fire", "event": "constructor"}]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "expect-call", "name": "a b"}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "expect-call", "name": "x", "min": 0}]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "expect-call", "name": "x", "min": True}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "press", "key": "Enter; x"}]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "fire", "event": "themeChanged", "payload": object}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "fire", "event": "themeChanged", "payload": {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "fire", "event": "themeChanged", "payload": json.loads('{"__proto__": {"polluted": 1}}')}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "fire", "event": "themeChanged", "payload": {"a": [{"b": json.loads('{"__proto__": 1}')}]}}]},
            {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click", "selector": "x" * 301}]}, {"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click", "selector": "#a"}] * 51}]
        for document in bad_documents:
            steps, problems = tg_miniapp.check_steps(document)
            self.assertEqual((steps, bool(problems)), ([], True), str(document)[:80])                              # one bad step drops all of them
        # the file route: bounded, one JSON object with distinct keys, a file of the project
        (self.root / "steps.json").write_text(json.dumps({"schema": tg_miniapp.STEPS_SCHEMA, "steps": good}))
        r = self.write("direct-link", "--steps", "steps.json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(config_of((self.project() / "specs/tg-miniapp-direct-link.spec.ts").read_text())[0]["steps"], good)
        (self.root / "steps.json").write_text('{"schema": "%s", "schema": "x", "steps": []}' % tg_miniapp.STEPS_SCHEMA)
        self.assertEqual(self.write("direct-link", "--steps", "steps.json").returncode, 2)
        (self.root / "steps.json").write_text("{" + " " * tg_miniapp.MAX_STEPS_BYTES + "}")
        self.assertEqual(self.write("direct-link", "--steps", "steps.json").returncode, 2)
        outside = self.root.parent / "steps-outside.json"
        outside.write_text("{}")
        self.addCleanup(outside.unlink)
        self.assertEqual(self.write("direct-link", "--steps", str(outside)).returncode, 2)
        self.assertEqual(self.write("direct-link", "--steps", "missing.json").returncode, 2)
        (self.root / "steps.json").write_text(json.dumps({"schema": tg_miniapp.STEPS_SCHEMA, "steps": [{"op": "click", "selector": "a\nb"}]}))
        self.assertEqual(self.write("direct-link", "--steps", "steps.json").returncode, 4)


class Collect(Case):
    def report(self, document, flow="f1", attempt=1, status="passed", name="deep-qa-miniapp", body=True):
        encoded = base64.b64encode(json.dumps(document).encode("utf-8")).decode("ascii")
        attachment = {"name": name, "contentType": "application/json", "body": encoded}
        data = {"suites": [{"title": "tg-miniapp-direct-link.spec.ts", "specs": [{"title": "Mini App launch", "file": "specs/x.spec.ts", "tests": [{"results": [{"status": status, "attachments": [attachment]}]}]}]}]}
        folder = self.project() / "results"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("%s-%d.json" % (flow, attempt))).write_text(json.dumps(data))

    def collect(self, *args):
        return self.cli("collect", "--run", RUN, "--flow", "f1", *args)

    def result(self, name="f1-1.json"):
        return json.loads((self.run_dir / "telegram/miniapp" / name).read_text())

    def test_collect_writes_the_bounded_typed_result_below_telegram_miniapp(self):
        in_url = {"method": "GET", "same_origin": True, "path": "/api/me", "where": "query", "name": "initData", "prefix": ""}
        header = {"method": "POST", "same_origin": True, "path": "/api/session", "where": "header", "name": "authorization", "prefix": "tma "}
        self.report(run_document(calls=[{"n": 0, "m": "MainButton.show", "a": []}, {"n": 1, "m": "sendData", "a": ["{}"], "x": "ignored: not a keyboard-button launch"}],
                                 init_data_requests=[in_url, header], foreign_links=[{"origin": "https://ads.example.test", "via": ["a"], "count": 2, "telegram_own": False}]))
        done = self.collect()
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads(done.stdout)
        self.assertEqual((summary["tool"], summary["status"], summary["findings"], summary["manual"], summary["out"]), ("tg-miniapp", "findings", 1, 1, "telegram/miniapp/f1-1.json"))
        doc = self.result()
        self.assertEqual((doc["schema"], doc["flow"], doc["attempt"], doc["mode"], doc["complete"], doc["test_status"]), ("deep-qa/tg-miniapp@1", "f1", 1, "direct-link", True, "passed"))
        self.assertEqual(doc["findings"][0]["oracle"], "initdata-in-url")
        self.assertEqual((doc["findings"][0]["where"], doc["findings"][0]["name"], doc["findings"][0]["confidence"]), ("query", "initData", "low"))
        self.assertRegex(doc["findings"][0]["id"], r"TG-[0-9a-f]{8}")
        self.assertEqual(doc["manual"][0]["oracle"], "miniapp-foreign-origin-links")
        self.assertEqual(doc["auth_call"], {"method": "POST", "path": "/api/session", "in": "header", "name": "authorization", "prefix": "tma "})
        self.assertEqual(doc["call_counts"], {"MainButton.show": 1, "sendData": 1})
        self.assertEqual(set(doc), {"schema", "tool", "flow", "attempt", "mode", "sdk", "app_origin", "test_status", "status", "complete", "launch", "calls", "call_counts", "calls_dropped",
                                    "requests_seen", "init_data_requests", "in_url", "auth_call", "findings", "manual", "notes"})
        self.assertEqual(stat.S_IMODE(os.stat(self.run_dir / "telegram/miniapp/f1-1.json").st_mode) & 0o022, 0)
        # the ledger knows the scanner by its fixed name
        self.assertEqual(self.notes, [("telegram", {"scanner": "tg-miniapp", "status": "ran", "exit": 0, "results": 1, "seconds": self.notes[0][1]["seconds"]})])
        # a second attempt is its own file; the same attempt again replaces its file
        self.report(run_document(), attempt=2)
        self.assertEqual(self.collect("--attempt", "2").returncode, 0)
        self.assertEqual(self.result("f1-2.json")["status"], "clean")
        self.assertEqual(self.result()["status"], "findings")

    def test_what_the_page_sent_is_hostile_and_leaves_bounded_clean_text(self):
        evil = "A" + ESC + "]52;c;ZGVtbw==\x07" + ESC + "[31m" + "\u202e" + "reversed" + chr(0x9b) + "2J" + "\u200b" + "\U000e0041"
        calls = [{"n": i, "m": evil + "x" * 100, "a": [evil, {"k" * 100: [evil] * 2, "deep": {"a": {"b": {"c": {"d": 1}}}}}, 1e308, float("1e400") if False else 5, True, None, [1] * 8, "z", "y"], "x": evil} for i in range(520)]
        calls.append("not a call")
        calls.append({"m": 5})
        hits = [{"method": "GET" * 9, "same_origin": True, "path": "/" + evil * 4, "where": "query", "name": evil, "prefix": evil} for _ in range(120)] + [{"where": "unknown"}, "x", {"where": "path", "path": "/p"}]
        links = [{"origin": evil * 6, "via": [evil, 5, "a"] * 6, "count": 10 ** 12, "telegram_own": "yes"}] * 90
        doc = run_document(calls=calls, init_data_requests=hits, foreign_links=links, requests_seen=10 ** 15, calls_dropped=-4, launch={"platform": evil, "version": evil * 9, "has_init_data": True,
                                                                                                                                   "init_data": evil * 40, "launch_error": evil * 9}, extra_key={"nested": evil}, app_origin=evil * 99)
        self.report(doc)
        done = self.collect()
        self.assertEqual(done.returncode, 0, done.stderr)
        text = (self.run_dir / "telegram/miniapp/f1-1.json").read_text(encoding="utf-8")
        for needle in (ESC, "\x07", "\u202e", "\u200b", chr(0x9b), "\U000e0041", "extra_key", "nested"):
            self.assertNotIn(needle, text, repr(needle))                                                            # escape sequences, bidi, zero-width and tag characters never reach the file
        self.assertIn("<U+202E>", text)                                                                            # they are shown as visible tokens
        out = json.loads(text)
        self.assertEqual(len(out["calls"]), 500)
        self.assertTrue(all(len(c["m"]) <= 80 and len(c["a"]) <= 4 for c in out["calls"]))
        self.assertTrue(all(len(json.dumps(c)) < 3000 for c in out["calls"]))
        self.assertEqual(len(out["init_data_requests"]) + len(out["in_url"]), 50)
        self.assertLessEqual(len(out["findings"]), 20)
        self.assertLessEqual(len(out["manual"][0]["origins"]), 50)
        self.assertEqual((out["calls_dropped"], out["requests_seen"]), (0, 0))                                       # numbers out of range are zero, not trusted
        self.assertLess(len(text), 600000)
        self.assertEqual(out["status"], "findings")
        self.assertFalse(out["complete"] and out["launch"]["launch_error"] is not None)
        self.assertIn("notes", out)

    def test_a_run_that_left_no_result_is_exit_five_and_a_failed_note(self):
        self.assertEqual(self.collect().returncode, 5)                                                              # no report at all
        self.report(run_document(), name="deep-qa-oracles")
        r = self.collect()
        self.assertEqual(r.returncode, 5, r.stderr)                                                                  # a report without the attachment
        self.assertIn("not a pass", r.stderr)
        self.report(run_document(schema="other"))
        self.assertEqual(self.collect().returncode, 5)
        self.report(run_document(mode="sideways"))
        self.assertEqual(self.collect().returncode, 5)
        self.assertFalse((self.run_dir / "telegram/miniapp/f1-1.json").exists())
        self.assertTrue(self.notes and all(n[1]["scanner"] == "tg-miniapp" and n[1]["status"] == "failed" and n[1]["exit"] == 5 for n in self.notes))
        for flow in ("../x", "A B", "x" * 90):
            self.assertEqual(self.cli("collect", "--run", RUN, "--flow", flow).returncode, 2, flow)
        self.assertEqual(self.collect("--attempt", "0").returncode, 2)
        self.assertEqual(self.collect("--project", "../x").returncode, 2)
        # a report that is a link is never read
        (self.project() / "results/f1-1.json").unlink()
        target = self.root / "elsewhere.json"
        target.write_text("{}")
        (self.project() / "results/f1-1.json").symlink_to(target)
        self.assertEqual(self.collect().returncode, 5)

    def test_a_test_that_failed_or_a_launch_that_broke_is_incomplete_not_clean(self):
        self.report(run_document(), status="failed")
        self.assertEqual(self.collect().returncode, 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"], doc["test_status"]), ("incomplete", False, "failed"))
        self.assertTrue(any("did not pass" in n for n in doc["notes"]))
        broken = run_document()
        broken["launch"]["launch_error"] = "no-sdk"
        self.report(broken)
        self.assertEqual(self.collect().returncode, 0)
        doc = self.result()
        self.assertEqual((doc["status"], doc["complete"]), ("incomplete", False))
        self.assertEqual(doc["launch"]["launch_error"], "no-sdk")
        # a finding stays a finding when the test failed after it
        in_url = {"method": "GET", "same_origin": True, "path": "/a", "where": "path", "name": "", "prefix": ""}
        self.report(run_document(init_data_requests=[in_url]), status="failed")
        self.assertEqual(self.collect().returncode, 0)
        self.assertEqual((self.result()["status"], self.result()["complete"]), ("findings", False))

    def test_the_whole_pipeline_a_library_run_collected(self):
        """The attachment the library really builds (run in Node) is what `collect` reads."""
        body = r"""
          const attached = []; let n = 0; const handlers = {};
          const page = { route: async () => {}, addInitScript: async () => {}, on: (name, fn) => { handlers[name] = fn; },
            evaluate: async () => { n += 1; return n === 1 ? { calls: [{ n: 0, m: 'MainButton.show', a: [] }, { n: 1, m: 'openInvoice', a: ['https://pay.example.test/i/1'] }], dropped: 0, error: null } : [{ via: 'a', url: 'https://ads.example.test/' }]; } };
          const cfg = { mode: 'direct-link', url: 'https://shop.example.test/', sdk: false, launch: { initData: input.init, platform: 'tdesktop', version: '9.0' } };
          const watch = await lib.begin(page, cfg, { stub: '', env: '', sdk: '' });
          handlers.request({ method: () => 'GET', url: () => 'https://shop.example.test/api/me?initData=' + input.hash, allHeaders: async () => ({}), headers: () => ({}), postData: () => null });
          await lib.finish(page, { attach: async (name, o) => attached.push(o.body) }, cfg, watch);
          say(attached[0]);"""
        init = tg_miniapp.init_data_for("direct-link")
        text = run_lib_with(body, init=init, hash=dict(parse_qsl(init))["hash"])
        self.report(json.loads(text))
        self.assertEqual(self.collect().returncode, 0)
        doc = self.result()
        self.assertEqual([f["oracle"] for f in doc["findings"]], ["initdata-in-url"])
        self.assertEqual(doc["call_counts"], {"MainButton.show": 1, "openInvoice": 1})
        self.assertEqual(doc["manual"][0]["origins"][0]["origin"], "https://ads.example.test")
        self.assertNotIn(dict(parse_qsl(init))["hash"], (self.run_dir / "telegram/miniapp/f1-1.json").read_text())


class Documentation(unittest.TestCase):
    def test_the_main_button_route_of_the_reference_still_matches_the_stub(self):             # docs R14: miniapp.md says how a spec presses a hidden submit button
        stub = (ASSETS / "stub-webapp.js").read_text(encoding="utf-8")
        for needle in ("onClick: function (callback)", "addHandler(event, callback)", "root.__tgFire = fire", "MainButton.setParams"):
            self.assertIn(needle, stub, needle)
        text = (REFERENCES / "miniapp.md").read_text(encoding="utf-8")
        self.assertIn("window.__tgFire('mainButtonClicked')", text)

    def test_the_reference_documents_the_shape_the_importer_reads_and_the_sdk_build(self):
        text = (REFERENCES / "miniapp.md").read_text(encoding="utf-8")
        for needle in ("index.iife.js", "tmajs.sdk", "mockTelegramEnv", "telegram/miniapp/", RUN_SCHEMA_TEXT, "initdata-in-url", "miniapp-foreign-origin-links", "auth_call", "keyboard-button",
                       "attachment-menu", "direct-link", "FAKE_TOKEN" if False else "fake", "resetPostMessage", "signature", "UNVERIFIED", "createRequire"):
            self.assertIn(needle, text, needle)
        # every key of the result the importer reads is named, and every oracle the script can emit is registered
        sample = shaped_in(self, run_document())
        for key in sample:
            self.assertIn("`%s`" % key, text, key)
        import findings
        for oracle in (tg_miniapp.ORACLE_IN_URL, tg_miniapp.ORACLE_FOREIGN):
            self.assertIn(oracle, findings.DYNAMIC_ORACLES)
        import report
        self.assertIn(tg_miniapp.SCANNER, report.DYNAMIC_SCANNERS)

    def test_the_documented_wrapper_lines_are_found_by_the_wrapper_documentation_scan(self):
        line_re = re.compile(r'^\s*(?:\$ )?python3(?: -B)? "?[^ "]*/(?:tg_miniapp)\.py"?(.*)$')
        found = []
        for path in sorted(PLUGIN.glob("skills/*/references/**/*.md")) + sorted(PLUGIN.glob("skills/*/SKILL.md")):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = line_re.match(line)
                if match:
                    found.append(line)
                    words = {tools._base(w).split("@")[0] for w in __import__("shlex").split(match.group(1))}
                    self.assertFalse(words & {"bats", "inspector", "conformance", "tmux", "tui-test", "mcp-proxy"}, line)
        self.assertGreaterEqual(len(found), 3)                                                                     # the scan sees the lines, so the test in test_tools.py bites on them
        self.assertTrue(any("write-project" in line for line in found) and any("collect" in line for line in found))
        planted = 'python3 "${CLAUDE_SKILL_DIR}/scripts/tg_miniapp.py" write-project --tool conformance'
        self.assertIn("conformance", {tools._base(w) for w in __import__("shlex").split(line_re.match(planted).group(1))})

    def test_the_sandbox_env_file_takes_the_fake_token_as_the_value_of_bot_token(self):                  # the way the reference gives the app the fake token
        import sandbox
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "qa-bot.env")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write("BOT_TOKEN=%s\n" % tg_miniapp.FAKE_TOKEN)
            self.assertEqual(sandbox.read_env_file(path, warn_short=False), {"BOT_TOKEN": tg_miniapp.FAKE_TOKEN})
            self.assertIsNone(sandbox._env_file_refusal("BOT_TOKEN"))
        self.assertIsNotNone(sandbox._env_file_refusal("COMPOSE_FILE"))                                      # a name the Compose environment owns is the one thing it refuses

    def test_the_assets_carry_no_host_token_or_real_account(self):
        for path in sorted(ASSETS.iterdir()) + [PLUGIN / "skills/telegram-qa/scripts/tg_miniapp.py", REFERENCES / "miniapp.md"]:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(TOKEN_SHAPED.search(text), path.name)
            self.assertNotRegex(text, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", path.name)
            self.assertNotRegex(text, "[\u0400-\u04ff]", path.name)                                                # English only


RUN_SCHEMA_TEXT = "deep-qa/tg-miniapp@1"


if __name__ == "__main__":
    unittest.main()
