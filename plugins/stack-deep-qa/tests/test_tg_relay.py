"""Plan 5, Task 13: the Telegram relay (`relay_server.py`), its networks and its wrapper (`tg_relay.py`).

No live Docker and no network: the relay logic runs in process on local sockets, the upstream and the SOCKS target are seams, and the container commands are read from a fake runner. A fake
token is built at run time (an id and a tail joined here), never written as one literal.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import socket
import ssl
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import relay_server
import sandbox
import tg_relay

RUN = "20261214-120000-abcd"
OTHER_RUN = "20261214-120000-abce"
TELEGRAM = PLUGIN / "skills/telegram-qa"


def fake_token(tail: str = "q") -> str:
    """An id and a tail joined here from fragments (a literal of this shape would be a secret to the gate)."""
    return "%d:%s" % (111111, "-".join(("fake", tail * 8, "w" * 8, "e" * 8)))


def pinned() -> relay_server.Pins:
    return relay_server.load_pins(str(TGASSETS / "test-dcs.json"))


def other_address(address: str) -> str:
    """An address next to a pinned one (joined here from its octets): public, and not in the table."""
    first, second, third, fourth = (int(part) for part in address.split("."))
    return "%d.%d.%d.%d" % (first, second, third, (fourth + 1) % 250 or 1)


def ok_answer(body: bytes = b'{"ok":true,"result":true}') -> relay_server.UpstreamResponse:
    return relay_server.UpstreamResponse(200, "OK", (("Content-Type", "application/json"),), body)


class FakeUpstream:
    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or ok_answer()

    def __call__(self, method, target, headers, body):
        self.calls.append((method, target, list(headers), body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def write_bot_file(folder, token=None, **over):
    """The file that tells the relay which test bot is the run's (the format of `relay_server.BotBinding`): the id and the SHA-256 of `token`, mode 0600."""
    import hashlib
    token = fake_token() if token is None else token
    document = {"schema": relay_server.BOT_SCHEMA, "bot_id": token.partition(":")[0], "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
    document.update(over)
    path = Path(folder) / "allowed-bot.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(str(path), 0o600)
    return path


class Served:
    """A relay on the loopback, on ports the system chose, running in a thread that the test joins. In forward mode it is bound to `fake_token()` as the run's test bot unless the test says
    `bound=None` (nothing bound) or names another token."""

    def __init__(self, test: unittest.TestCase, mode: str = "forward", bound="default", **kwargs):
        if mode == "forward" and bound is not None and "bot_file" not in kwargs:
            tmp = tempfile.TemporaryDirectory()
            test.addCleanup(tmp.cleanup)
            self.bot_file = write_bot_file(tmp.name, None if bound == "default" else bound)
            kwargs["bot_file"] = str(self.bot_file)
        self.relay = relay_server.Relay(mode, listen="127.0.0.1", http_port=0, socks_port=0, **kwargs)
        self.ports = {}
        self.stop = threading.Event()
        ready = threading.Event()
        self.thread = threading.Thread(target=relay_server.serve, args=(self.relay,), kwargs={"ready": ready, "stop": self.stop, "ports": self.ports}, daemon=True)
        self.thread.start()
        test.addCleanup(self.close)
        assert ready.wait(5), "the relay did not start"

    def close(self):
        self.stop.set()
        self.thread.join(10)
        assert not self.thread.is_alive(), "the relay thread did not stop"

    def raw(self, payload: bytes, port: str = "http", shut: bool = False, limit: int = 1 << 20) -> bytes:
        with socket.create_connection(("127.0.0.1", self.ports[port]), timeout=5) as sock:
            sock.sendall(payload)
            if shut:
                sock.shutdown(socket.SHUT_WR)
            data = b""
            while len(data) < limit:
                try:
                    chunk = sock.recv(65536)
                except (socket.timeout, ConnectionError):
                    break
                if not chunk:
                    break
                data += chunk
            return data

    def request(self, method: str, target: str, headers=(), body: bytes = b"") -> bytes:
        head = "%s %s HTTP/1.1\r\nHost: unused.example\r\n" % (method, target)
        for name, value in headers:
            head += "%s: %s\r\n" % (name, value)
        if body or method == "POST":
            head += "Content-Length: %d\r\n" % len(body)
        return self.raw(head.encode("latin-1") + b"\r\n" + body)


def status_of(response: bytes) -> int:
    return int(response.split(b" ", 2)[1]) if response.startswith(b"HTTP/1.1 ") else 0


def body_of(response: bytes) -> bytes:
    return response.partition(b"\r\n\r\n")[2]


class QuietMixin:
    def setUp(self):
        super().setUp()
        self.stderr = io.StringIO()
        patcher = mock.patch("sys.stderr", self.stderr)
        patcher.start()
        self.addCleanup(patcher.stop)


# ---------------------------------------------------------------- the pure rules

class Routing(QuietMixin, unittest.TestCase):
    def test_relay_forwards_only_test_paths(self):
        token = fake_token()
        for method in ("GET", "POST"):
            decision = relay_server.route(method, "/bot%s/test/getMe" % token)
            self.assertEqual((decision.kind, decision.upstream), ("forward", "%s:%d" % (relay_server.UPSTREAM_HOST, 443)))
        self.assertEqual(relay_server.route("POST", "/bot%s/test/sendMessage?chat_id=1&text=hi%%20there" % token).kind, "forward")
        self.assertEqual(relay_server.route("POST", "/bot%s/test/getUpdates" % token, "record"), relay_server.Route("record", ""))   # the record mode never names an upstream
        self.assertEqual(relay_server.route("GET", "/bot%s/test/getMe?%s" % (token, "a" * 8192)).kind, "forward")                   # a query of 8 KiB
        with self.assertRaises(ValueError):
            relay_server.route("GET", "/x", "other")

    def test_relay_refuses_a_non_test_path(self):
        token = fake_token()
        hostile = [
            "/bot%s/getMe", "/bot%s/sendMessage", "/file/bot%s/test/photo.jpg", "/file/bot%s/photo.jpg", "/bot%s/test/../getMe", "/bot%s/test/..%%2fgetMe",
            "/bot%s/test/get%%2fMe", "/bot%s/test/get%%2FMe", "/bot%s/test/get%%5cMe", "/bot%s/test/get%%5CMe", "/bot%s%%2ftest/getMe", "//bot%s/test/getMe",
            "/bot%s//test/getMe", "/bot%s/test//getMe", "/bot%s/test/getMe/", "/bot%s/test/getMe/extra", "/BOT%s/test/getMe", "/bot%s/TEST/getMe", "/bot%s/test/",
            "/bot%s/test/get_Me", "/bot%s/test/get.Me", "/bot%s/test/getMe%%00", "/bot%s/test/getMe\n", " /bot%s/test/getMe", "/bot%s/test/%%67etMe",
            "http://other.example/bot%s/test/getMe", "https://" + relay_server.UPSTREAM_HOST + "/bot%s/test/getMe", "bot%s/test/getMe", "*", relay_server.UPSTREAM_HOST + ":443",
            "/x/bot%s/test/getMe", "/bot%s/test/getMe;x", "/bot%s/test/" + "a" * 65,
        ]
        for pattern in hostile:
            path = pattern % token if "%s" in pattern else pattern
            self.assertEqual(relay_server.route("POST", path).kind, "refuse", path)
        for bad in ("/bot12:short/test/getMe", "/botabc:%s/test/getMe" % ("x" * 25), "/bot1234567890123:%s/test/getMe" % ("x" * 25), "/bot:%s/test/getMe" % ("x" * 25),
                    "/bot12:%s/test/getMe" % ("x" * 19), "/bot12:%s.%s/test/getMe" % ("x" * 12, "y" * 12)):
            self.assertEqual(relay_server.route("GET", bad).kind, "refuse", bad)
        for query in ("a b", "a#b", "a\\b", "a" * 8193, "a\x00b", "é"):
            self.assertEqual(relay_server.route("GET", "/bot%s/test/getMe?%s" % (token, query)).kind, "refuse", repr(query))
        for method in ("PUT", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT", "PATCH", "post", "", "GET "):
            self.assertEqual(relay_server.route(method, "/bot%s/test/getMe" % token).kind, "refuse", repr(method))

    def test_the_route_pattern_is_the_one_of_the_brief_and_judges_ascii_only(self):
        self.assertEqual(relay_server.ROUTE_RE.pattern, r"/bot(\d{1,12}:[A-Za-z0-9_-]{20,})/test/([A-Za-z]{1,64})")
        self.assertTrue(relay_server.ROUTE_RE.flags & re.ASCII)
        self.assertEqual(relay_server.route("GET", "/bot%s/test/getMe" % fake_token().replace("1", "\u0661", 1)).kind, "refuse")       # an Arabic-Indic digit is no digit here

    def test_relay_log_masks_the_bot_token(self):
        token = fake_token()
        secret = token.split(":", 1)[1]
        self.assertEqual(relay_server.mask_path("/bot%s/test/getMe?offset=1" % token), "/bot111111:***/test/getMe")
        for path in ("/bot%s/getMe" % token, "/file/bot%s/test/x.jpg" % token, "/%s/x" % secret, "/bot%s%%2ftest/getMe" % token, "/bot%s/test/getMe\nforged line" % token, "/" + secret + "/" + secret):
            shown = relay_server.mask_path(path)
            self.assertNotIn(secret, shown, path)
            self.assertNotIn(token, shown, path)
            self.assertNotIn("\n", shown)
        self.assertLessEqual(len(relay_server.mask_path("/" + "a" * 500)), 120)
        self.assertEqual(relay_server.mask_path(None), "?")

    def test_the_relay_holds_no_dc_address_and_uses_the_standard_library_only(self):
        source = (TGASSETS / "relay_server.py").read_text(encoding="utf-8")
        for found in re.findall(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", source):
            self.assertIn(found, ("0.0.0.0", "127.0.0.1"), "the table comes from test-dcs.json only")
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        import sys as _sys
        self.assertEqual({name for name in imported if name not in _sys.stdlib_module_names}, set())

    def test_the_ports_are_named_constants_and_equal_in_the_server_and_the_wrapper(self):
        self.assertEqual((tg_relay.HTTP_PORT, tg_relay.SOCKS_PORT), (relay_server.HTTP_PORT, relay_server.SOCKS_PORT))
        self.assertEqual(tg_relay.api_root(), "http://tgrelay:%d" % tg_relay.HTTP_PORT)
        self.assertEqual(provision.RELAY_ALIAS, "tgrelay")


# ---------------------------------------------------------------- the run's one test bot (final fix wave B1)

class BotBinding(QuietMixin, unittest.TestCase):
    def served(self, **kwargs):
        refused = relay_server.JsonlLog(str(self.folder / "refused.jsonl"), relay_server.MAX_REFUSED_BYTES, relay_server.MAX_REFUSED_LINES)
        self.upstream = FakeUpstream()
        return Served(self, upstream=self.upstream, refused_log=refused, **kwargs)

    def setUp(self):
        super().setUp()
        self.folder = make_project(self, {"x": ""})
        self.folder = self.folder / "bind"
        self.folder.mkdir()

    def lines(self):
        return [json.loads(line) for line in (self.folder / "refused.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_the_relay_forwards_the_runs_token_and_refuses_every_other_one_before_anything_leaves(self):
        own = fake_token()
        other_secret = fake_token("z")
        same_id_other_secret = own.partition(":")[0] + ":" + other_secret.partition(":")[2]
        other_id_same_secret = "222222:" + own.partition(":")[2]
        served = self.served(bound=own)
        self.assertEqual(status_of(served.request("POST", "/bot%s/test/getMe" % own)), 200)
        self.assertEqual(len(self.upstream.calls), 1)
        for label, token in (("another token", other_secret), ("the same id, another secret", same_id_other_secret), ("another id, the same secret", other_id_same_secret),
                             ("a longer token", own + "x"), ("a shorter token", own[:-1])):
            answer = served.request("POST", "/bot%s/test/sendMessage?chat_id=1&text=hi" % token, body=b"text=hi")
            self.assertEqual(status_of(answer), 403, label)
            self.assertIn(b"the run's test bot only", body_of(answer), label)
            self.assertNotIn(token.partition(":")[2].encode(), answer, label)                          # the answer does not echo what was sent
        self.assertEqual(len(self.upstream.calls), 1, "a refused token never reaches the upstream")
        for label in ("GET",):
            self.assertEqual(status_of(served.request(label, "/bot%s/test/getMe" % other_secret)), 403)
        served.relay.refused_log.close()
        text = (self.folder / "refused.jsonl").read_text(encoding="utf-8")
        for token in (other_secret, same_id_other_secret, other_id_same_secret):
            self.assertNotIn(token.partition(":")[2], text, "the log holds the id of a refused bot, never its secret")
        rows = [r for r in self.lines() if r.get("kind") == "bot-token"]
        self.assertEqual({(r["why"], r["method"], r["reply"]) for r in rows}, {("not-the-runs-bot", "sendMessage", 403), ("not-the-runs-bot", "getMe", 403)})
        self.assertEqual(len(rows), len({(r["bot_id"], r["method"]) for r in rows}), "one line per distinct bot id and method")
        self.assertIn("111111", {r["bot_id"] for r in rows})
        self.assertIn("222222", {r["bot_id"] for r in rows})
        self.assertNotIn(own.partition(":")[2], self.stderr.getvalue())

    def test_until_a_bot_is_set_every_bot_api_path_is_refused_and_a_bot_set_later_is_picked_up(self):
        served = self.served(bot_file=str(self.folder / "allowed-bot.json"), bound=None)
        own = fake_token()
        answer = served.request("POST", "/bot%s/test/getMe" % own)
        self.assertEqual(status_of(answer), 403)
        self.assertEqual(self.upstream.calls, [])
        write_bot_file(self.folder, own)                                                               # `allow-bot` writes it after the relay is up
        self.assertEqual(status_of(served.request("POST", "/bot%s/test/getMe" % own)), 200)
        self.assertEqual(len(self.upstream.calls), 1)
        (self.folder / "allowed-bot.json").unlink()                                                    # and the bot is gone again when the file is
        self.assertEqual(status_of(served.request("POST", "/bot%s/test/getMe" % own)), 403)
        served.relay.refused_log.close()
        self.assertIn("no-bot-allowed", {r.get("why") for r in self.lines()})

    def test_a_bot_file_that_is_not_exactly_the_documented_one_binds_nothing(self):
        import hashlib
        own = fake_token()
        digest = hashlib.sha256(own.encode()).hexdigest()
        path = self.folder / "allowed-bot.json"
        binding = relay_server.BotBinding(str(path))
        self.assertIsNone(binding.current())                                                           # no file
        good = {"schema": relay_server.BOT_SCHEMA, "bot_id": "111111", "token_sha256": digest}
        path.write_text(json.dumps(good))
        self.assertEqual(binding.current(), ("111111", digest))
        self.assertEqual((binding.verdict(own), binding.verdict(fake_token("z")), binding.verdict(None), binding.verdict("nocolon")), ("ok", "not-the-runs-bot", "not-the-runs-bot", "not-the-runs-bot"))
        bad = {"another schema": dict(good, schema="deep-qa/other@1"), "no id": {k: v for k, v in good.items() if k != "bot_id"}, "a non-numeric id": dict(good, bot_id="12a"),
               "a 13 digit id": dict(good, bot_id="1" * 13), "an id that is a number": dict(good, bot_id=111111), "an upper-case digest": dict(good, token_sha256=digest.upper()),
               "a short digest": dict(good, token_sha256=digest[:63]), "no digest": {k: v for k, v in good.items() if k != "token_sha256"}, "a list": [good], "a string": "x"}
        for label, document in bad.items():
            path.write_text(json.dumps(document))
            self.assertIsNone(binding.current(), label)
            self.assertEqual(binding.verdict(own), "no-bot-allowed", label)
        for label, text in (("not JSON", "{nope"), ("empty", ""), ("over 4 KiB", json.dumps(dict(good, pad="x" * 5000)))):
            path.write_text(text)
            self.assertIsNone(binding.current(), label)
        path.unlink()
        path.mkdir()
        self.assertIsNone(binding.current())                                                           # a folder in its place
        path.rmdir()
        elsewhere = self.folder / "elsewhere.json"
        elsewhere.write_text(json.dumps(good))
        path.symlink_to(elsewhere)
        self.assertIsNone(binding.current())                                                           # a link is never followed
        self.assertIsNone(relay_server.BotBinding(None).current())
        self.assertEqual(relay_server.BotBinding(None).verdict(own), "no-bot-allowed")

    def test_the_record_mode_binds_nothing_because_it_forwards_nothing(self):
        record = relay_server.JsonlLog(None, relay_server.MAX_RECORD_BYTES, relay_server.MAX_RECORD_LINES)
        served = Served(self, "record", record_log=record, record_sleep_max=0.05)
        self.assertEqual(status_of(served.request("POST", "/bot%s/test/getMe" % fake_token())), 200)

    def test_the_variable_the_relay_reads_the_file_name_from_is_the_wrappers(self):
        self.assertEqual(relay_server.BOT_FILE_VAR, tg_relay.BOT_FILE_VAR)
        self.assertEqual(relay_server.BOT_SCHEMA, tg_relay.BOT_SCHEMA)
        self.assertEqual(tg_relay.bot_document(fake_token())["token_sha256"], __import__("hashlib").sha256(fake_token().encode()).hexdigest())
        source = (TGASSETS / "relay_server.py").read_text(encoding="utf-8")
        self.assertNotIn("--bot-file", source)                                                         # the bot is never an argument: a command line is visible to every process

    def test_main_reads_the_bot_file_from_the_environment_and_only_there(self):
        seen = {}

        def fake_serve(relay, **_kwargs):
            seen["file"] = relay.binding.path
            seen["socks"] = relay.socks_listen

        with mock.patch.object(relay_server, "serve", fake_serve), mock.patch.dict(os.environ, {relay_server.BOT_FILE_VAR: "/bind/allowed-bot.json"}):
            self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(TGASSETS / "test-dcs.json"), "--socks-listen", "192.0.2.9", "--socks-subnet", "192.0.2.0/24", "--http-port", "18081", "--socks-port", "11080"]), 0)
        self.assertEqual(seen, {"file": "/bind/allowed-bot.json", "socks": "192.0.2.9"})
        with mock.patch.object(relay_server, "serve", fake_serve), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(relay_server.BOT_FILE_VAR, None)
            self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(TGASSETS / "test-dcs.json"), "--socks-listen", "192.0.2.9", "--socks-subnet", "192.0.2.0/24", "--http-port", "18081", "--socks-port", "11080"]), 0)
        self.assertIsNone(seen["file"])                                                                # nothing bound: every Bot API path is refused


class SocksAddress(QuietMixin, unittest.TestCase):
    def test_socks_listens_on_its_own_address_and_the_http_address_has_no_socks(self):
        served = Served(self, pins=pinned(), upstream=FakeUpstream(), socks_listen="127.0.0.2")                                  # two addresses of the loopback stand for the driver's network and the bot's
        port = served.ports["socks"]
        with socket.create_connection(("127.0.0.2", port), timeout=5) as sock:
            sock.sendall(b"\x05\x01\x00")
            self.assertEqual(sock.recv(2), b"\x05\x00")                                                 # the SOCKS side answers on its own address
        # and the address the Bot API listens on has no SOCKS of the relay's. Another process of a busy host may hold that number on 127.0.0.1: a refusal and a stranger that does not
        # speak SOCKS both pass, and only the relay's own greeting answer (it would be listening on 127.0.0.1 or on every address) fails.
        try:
            probe = socket.create_connection(("127.0.0.1", port), timeout=5)
        except OSError:
            answer = b""                                                                                  # refused, or nobody there
        else:
            with probe:
                probe.settimeout(2)
                try:
                    probe.sendall(b"\x05\x01\x00")
                    answer = probe.recv(2)
                except OSError:
                    answer = b""                                                                          # a stranger that does not talk SOCKS
        self.assertNotEqual(answer, b"\x05\x00")
        self.assertEqual(status_of(served.request("POST", "/bot%s/test/getMe" % fake_token())), 200)    # the Bot API port is still there for the bot

    def test_the_default_is_the_loopback_and_never_every_interface(self):
        self.assertEqual(relay_server.Relay("forward", pins=pinned()).socks_listen, "127.0.0.1")        # a relay built with the default `0.0.0.0` for HTTP still keeps SOCKS off it
        self.assertEqual(relay_server.Relay("forward", pins=pinned(), listen="127.0.0.1").socks_listen, "127.0.0.1")
        self.assertEqual(relay_server.Relay("forward", pins=pinned(), socks_listen="192.0.2.7").socks_listen, "192.0.2.7")
        multicast, padded = ".".join(("224", "0", "0", "1")), ".".join(("01", "2", "3", "4"))                    # joined here: no routable address stands in the file as one literal
        for bad in ("0.0.0.0", "", "localhost", "::1", multicast, "127.1", padded, "192.0.2.7 ", None):
            if bad is None:
                continue
            with self.assertRaises(ValueError, msg=repr(bad)):
                relay_server.check_socks_listen(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                relay_server.Relay("forward", pins=pinned(), socks_listen=bad)

    def test_auto_is_the_address_the_container_host_name_resolves_to_and_nothing_else(self):
        resolve = lambda found: (lambda name: found)
        self.assertEqual(relay_server.own_address(lambda: "abc123", resolve("192.0.2.9")), "192.0.2.9")
        seen = []
        relay_server.own_address(lambda: "abc123", lambda name: seen.append(name) or "192.0.2.9")
        self.assertEqual(seen, ["abc123"])
        for label, found in (("loopback", "127.0.0.1"), ("unspecified", "0.0.0.0"), ("a public address", "8.8.8.8"), ("not an address", "not-an-ip"), ("IPv6", "::1")):
            with self.assertRaises(ValueError, msg=label):
                relay_server.own_address(lambda: "abc123", resolve(found))
        with mock.patch.object(relay_server, "own_address", side_effect=OSError("no host name")):
            self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(TGASSETS / "test-dcs.json"), "--socks-subnet", "192.0.2.0/24", "--http-port", "18081", "--socks-port", "11080"]), 2)      # no address: the relay does not start
        self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(TGASSETS / "test-dcs.json"), "--socks-listen", "0.0.0.0", "--socks-subnet", "192.0.2.0/24", "--http-port", "18081", "--socks-port", "11080"]), 2)

    def test_an_address_outside_the_drivers_subnet_makes_the_relay_refuse_to_start(self):                # closing round R2
        subnet = "172.30.0.0/24"                                                                        # what the engine says `tg_in` is
        resolve = lambda found: (lambda name: found)
        self.assertEqual(relay_server.socks_address("auto", subnet, lambda: "abc123", resolve("172.30.0.2")), "172.30.0.2")
        for label, found in (("the bot's network", "172.19.0.7"), ("a 10 net", "10.20.0.3"), ("a 192.168 net", "192.168.5.9"), ("next to the subnet", "172.30.1.2")):
            with self.assertRaises(ValueError, msg=label) as raised:
                relay_server.socks_address("auto", subnet, lambda: "abc123", resolve(found))
            self.assertIn("not inside", str(raised.exception), label)
        for bad in ("", None, "not a network", "172.30.0.5/24", "127.0.0.0/8", "0.0.0.0/0", ".".join(("224", "0", "0", "0")) + "/4", "172.30.0.2/32", "::1/128", "10.0.0.0/7"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                relay_server.socks_address("auto", bad, lambda: "abc123", resolve("172.30.0.2"))       # no usable subnet: nothing to fall back to
        self.assertEqual(relay_server.socks_address("172.30.0.9", subnet), "172.30.0.9")
        with self.assertRaises(ValueError):
            relay_server.socks_address("172.19.0.7", subnet)                                             # an explicit address is judged the same way
        with self.assertRaises(ValueError):
            relay_server.Relay("forward", pins=pinned(), socks_listen="172.19.0.7", socks_subnet=subnet)
        self.assertEqual(relay_server.Relay("forward", pins=pinned(), socks_listen="172.30.0.9", socks_subnet=subnet).socks_listen, "172.30.0.9")
        # main: the real start-up path exits 2 for each of them, and never reaches `serve`
        calls = []
        with mock.patch.object(relay_server, "serve", lambda *a, **k: calls.append(1)):
            base = ["--mode", "forward", "--pins", str(TGASSETS / "test-dcs.json"), "--http-port", "18081", "--socks-port", "11080"]
            with mock.patch.object(relay_server, "own_address", return_value="172.19.0.7"):
                self.assertEqual(relay_server.main(base + ["--socks-subnet", subnet]), 2)             # auto resolves to the bot's network
            self.assertEqual(relay_server.main(base + ["--socks-listen", "172.19.0.7", "--socks-subnet", subnet]), 2)
            self.assertEqual(relay_server.main(base), 2)                                                # forward mode with no subnet at all
            with mock.patch.object(relay_server, "own_address", return_value="172.30.0.2"):
                self.assertEqual(relay_server.main(base + ["--socks-subnet", subnet]), 0)
        self.assertEqual(calls, [1])                                                                    # only the last one started

    def test_the_wrapper_reads_the_subnet_of_tg_in_from_the_engine_and_stops_without_one(self):        # closing round R2, the wrapper's half
        described = {"IPAM": {"Config": [{"Subnet": "172.30.0.0/24", "Gateway": "172.30.0.1"}, {"Subnet": "fd00::/64"}]}}
        self.assertEqual(tg_relay.socks_subnet_of(described), "172.30.0.0/24")
        for bad in (None, {}, {"IPAM": None}, {"IPAM": {"Config": []}}, {"IPAM": {"Config": [{"Subnet": "fd00::/64"}]}},
                    {"IPAM": {"Config": [{"Subnet": "172.30.0.0/24"}, {"Subnet": "172.31.0.0/24"}]}}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                tg_relay.socks_subnet_of(bad)

    def test_the_wrapper_asks_for_auto_and_the_relay_is_told_where_its_bot_file_is(self):
        args = tg_relay.server_args("forward", "172.30.0.0/24")
        self.assertEqual(args[args.index("--socks-listen") + 1], "auto")
        self.assertEqual(args[args.index("--socks-subnet") + 1], "172.30.0.0/24")
        with self.assertRaises(ValueError):
            tg_relay.server_args("forward")                                                         # no subnet: no command
        self.assertNotIn("--bot-file", args)


# ---------------------------------------------------------------- SOCKS decisions

class Socks(QuietMixin, unittest.TestCase):
    def test_socks_allows_only_the_pinned_test_dc_addresses_and_ports(self):
        pins = pinned()
        self.assertEqual(len(pins.addresses), 3)
        self.assertEqual(pins.ports, frozenset((443, 80)))
        for address in sorted(pins.addresses):
            for port in (443, 80):
                self.assertTrue(relay_server.socks_decide(1, address, port, pins), (address, port))
            self.assertFalse(relay_server.socks_decide(1, address, 22, pins))
            self.assertFalse(relay_server.socks_decide(1, address, 8443, pins))
            self.assertFalse(relay_server.socks_decide(1, other_address(address), 443, pins))       # a production-looking neighbour
        for address in ("127.0.0.1", "10.0.0.1", "192.0.2.1", "0.0.0.0", "255.255.255.255"):
            self.assertFalse(relay_server.socks_decide(1, address, 443, pins))
        self.assertFalse(relay_server.socks_decide(1, next(iter(pins.addresses)), True, pins))
        relay_server._PINS = None                                                                  # nothing is read yet: nothing is allowed
        self.assertFalse(relay_server.socks_decide(1, next(iter(pins.addresses)), 443))
        self.addCleanup(setattr, relay_server, "_PINS", None)
        relay_server.init_pins(str(TGASSETS / "test-dcs.json"))
        self.assertTrue(relay_server.socks_decide(1, next(iter(pins.addresses)), 443))

    def test_socks_refuses_a_domain_name_ipv6_bind_and_udp(self):
        pins = pinned()
        address = next(iter(pins.addresses))
        self.assertFalse(relay_server.socks_decide(3, address, 443, pins))                         # a domain name, even one that spells a pinned address
        self.assertFalse(relay_server.socks_decide(4, "2001:db8::1", 443, pins))
        self.assertFalse(relay_server.socks_decide(4, address, 443, pins))
        self.assertEqual(relay_server.socks_reply_code(1, 1, address, 443, pins), 0)
        self.assertEqual(relay_server.socks_reply_code(2, 1, address, 443, pins), 7)               # BIND
        self.assertEqual(relay_server.socks_reply_code(3, 1, address, 443, pins), 7)               # UDP ASSOCIATE
        self.assertEqual(relay_server.socks_reply_code(1, 3, "example.test", 443, pins), 8)
        self.assertEqual(relay_server.socks_reply_code(1, 4, "2001:db8::1", 443, pins), 8)
        self.assertEqual(relay_server.socks_reply_code(1, 9, "", 443, pins), 8)
        self.assertEqual(relay_server.socks_reply_code(1, 1, other_address(address), 443, pins), 2)

    def test_the_dc_table_names_its_sources_and_the_date_read(self):
        table = json.loads((TGASSETS / "test-dcs.json").read_text(encoding="utf-8"))
        self.assertEqual(table["read"], "2026-12-13")
        text = " ".join(table["sources"])
        for name in ("Kurigram 2.2.28", "sqlite_storage.py", "@mtcute/core 0.32.9", "dcs.js", "Telethon"):
            self.assertIn(name, text)
        self.assertEqual(sorted(table["dcs"]), ["1", "2", "3"])
        self.assertEqual(table["ports"], [443, 80])

    def test_the_table_loader_refuses_what_is_not_a_public_ipv4_table(self):
        folder = make_project(self, {})
        for number, text in enumerate((
                "not json", "[]", '{"dcs": {}, "ports": [443]}', '{"dcs": {"1": "127.0.0.1"}, "ports": [443]}', '{"dcs": {"1": "10.1.2.3"}, "ports": [443]}',
                '{"dcs": {"1": "example.test"}, "ports": [443]}', '{"dcs": {"1": "2001:db8::1"}, "ports": [443]}', '{"dcs": {"1": "8.8.8.8"}, "ports": []}',
                '{"dcs": {"1": "8.8.8.8"}, "ports": [0]}', '{"dcs": {"1": "8.8.8.8"}, "ports": [true]}', '{"dcs": {"1": "%s"}, "ports": [443]}' % ".".join(("008", "8", "8", "8")), "x" * 5000)):        # "008..." is joined here: a leading zero is no plain form
            path = folder / ("t%d.json" % number)
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError, msg=text[:40]):
                relay_server.load_pins(str(path))

    def test_a_refused_destination_is_logged_for_the_human_without_widening_the_table(self):
        pins = pinned()
        address = next(iter(sorted(pins.addresses)))
        elsewhere = other_address(address)
        folder = make_project(self, {})
        log = relay_server.JsonlLog(str(folder / "relay.refused.jsonl"), relay_server.MAX_REFUSED_BYTES, relay_server.MAX_REFUSED_LINES)
        opened = []

        async def open_target(host, port):
            opened.append((host, port))
            raise OSError("no route in a test")

        served = Served(self, pins=pins, refused_log=log, open_target=open_target)

        def socks(request: bytes) -> bytes:
            return served.raw(b"\x05\x01\x00" + request, port="socks", limit=12)

        def ipv4(host, port, cmd=1):
            return bytes([5, cmd, 0, 1]) + socket.inet_aton(host) + struct.pack("!H", port)

        reply = socks(ipv4(elsewhere, 443))
        self.assertEqual(reply[:2], b"\x05\x00")
        self.assertEqual(reply[2:4], b"\x05\x02")                                                   # not allowed by the ruleset
        self.assertEqual(socks(ipv4(address, 22))[2:4], b"\x05\x02")
        self.assertEqual(socks(ipv4(address, 443, cmd=2))[2:4], b"\x05\x07")                        # BIND
        self.assertEqual(socks(ipv4(address, 443, cmd=3))[2:4], b"\x05\x07")                        # UDP ASSOCIATE
        domain = b"example.test"
        self.assertEqual(socks(bytes([5, 1, 0, 3, len(domain)]) + domain + struct.pack("!H", 443))[2:4], b"\x05\x08")
        self.assertEqual(socks(bytes([5, 1, 0, 4]) + socket.inet_pton(socket.AF_INET6, "2001:db8::1") + struct.pack("!H", 443))[2:4], b"\x05\x08")
        self.assertEqual(opened, [], "a refused destination is never connected to")
        self.assertEqual(socks(ipv4(address, 443))[2:4], b"\x05\x05")                              # allowed: the seam is asked (and refuses here)
        self.assertEqual(opened, [(address, 443)])
        served.close()
        lines = [json.loads(line) for line in (folder / "relay.refused.jsonl").read_text(encoding="utf-8").splitlines()]
        refused = [line for line in lines if "addr" in line]
        self.assertEqual([(line["addr"], line["port"]) for line in refused], [(elsewhere, 443), (address, 22), (address, 443), (address, 443), ("example.test", 443), ("2001:db8::1", 443)])
        self.assertTrue(all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", line["t"]) for line in refused))
        self.assertEqual(lines[-1]["end"], True)
        self.assertEqual(served.relay.pins, pins)                                                   # the table is what it was
        self.assertEqual(pinned(), pins)

    def test_the_socks_listener_pipes_bytes_to_a_pinned_destination_and_closes_cleanly(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        self.addCleanup(echo.close)
        port = echo.getsockname()[1]
        threading.Thread(target=lambda: (lambda c: (c.sendall(c.recv(1024).upper()), c.close()))(echo.accept()[0]), daemon=True).start()
        served = Served(self, pins=relay_server.Pins(frozenset(("127.0.0.1",)), frozenset((port,))))
        with socket.create_connection(("127.0.0.1", served.ports["socks"]), timeout=5) as sock:
            sock.sendall(b"\x05\x02\x02\x00")                                                       # two methods, no-auth among them
            self.assertEqual(sock.recv(2), b"\x05\x00")
            sock.sendall(bytes([5, 1, 0, 1]) + socket.inet_aton("127.0.0.1") + struct.pack("!H", port))
            self.assertEqual(sock.recv(10)[:2], b"\x05\x00")
            sock.sendall(b"ping")
            self.assertEqual(sock.recv(16), b"PING")

    def test_the_socks_listener_wants_no_authentication_and_version_five(self):
        served = Served(self, pins=pinned())
        self.assertEqual(served.raw(b"\x05\x01\x02", port="socks", limit=2), b"\x05\xff")          # only user/password offered
        self.assertEqual(served.raw(b"\x04\x01\x00\x00\x50\x01\x01\x01\x01\x00", port="socks", limit=10), b"")      # SOCKS4
        self.assertEqual(served.raw(b"\x05\x00", port="socks", limit=10), b"")                      # no methods
        self.assertEqual(served.raw(b"\x05\x01\x00\x05\x01\x01\x01", port="socks", limit=12)[2:4], b"\x05\x01")      # a reserved byte that is not zero

    def test_socks_connections_are_capped_and_a_stalled_handshake_ends(self):
        with mock.patch.object(relay_server, "MAX_SOCKS_CONNECTIONS", 1), mock.patch.object(relay_server, "SOCKS_HANDSHAKE", 0.5):
            served = Served(self, pins=pinned())
            first = socket.create_connection(("127.0.0.1", served.ports["socks"]), timeout=5)
            self.addCleanup(first.close)
            time.sleep(0.1)
            second = socket.create_connection(("127.0.0.1", served.ports["socks"]), timeout=5)
            self.addCleanup(second.close)
            self.assertEqual(second.recv(10), b"")                                                  # over the cap: closed at once
            self.assertEqual(first.recv(10), b"")                                                   # no handshake: closed after the timeout


# ---------------------------------------------------------------- the HTTP side

class HttpSide(QuietMixin, unittest.TestCase):
    def test_a_test_path_goes_upstream_with_the_headers_the_relay_chose_and_the_body_unchanged(self):
        upstream = FakeUpstream(ok_answer(b'{"ok":true,"result":{"id":1}}'))
        served = Served(self, upstream=upstream)
        token = fake_token()
        response = served.request("POST", "/bot%s/test/sendMessage?x=1" % token, [("Content-Type", "application/json"), ("Cookie", "a=b"), ("Authorization", "Bearer abc"), ("User-Agent", "unit")], b'{"chat_id":1}')
        self.assertEqual(status_of(response), 200)
        self.assertEqual(body_of(response), b'{"ok":true,"result":{"id":1}}')
        self.assertEqual(len(upstream.calls), 1)
        method, target, headers, body = upstream.calls[0]
        self.assertEqual((method, target, body), ("POST", "/bot%s/test/sendMessage?x=1" % token, b'{"chat_id":1}'))
        self.assertEqual(sorted(name for name, _v in headers), ["content-type", "user-agent"])      # no cookie, no credential, no Host of the bot's choosing

    def test_relay_upstream_host_is_fixed_and_verified(self):
        upstream = FakeUpstream()
        served = Served(self, upstream=upstream)
        token = fake_token()
        for target in ("http://other.example/bot%s/test/getMe" % token, "https://other.example:8443/bot%s/test/getMe" % token, "//other.example/bot%s/test/getMe" % token):
            self.assertEqual(status_of(served.request("GET", target)), 404, target)               # an absolute-URI target is refused
        self.assertEqual(status_of(served.request("GET", "/bot%s/test/getMe" % token, [("Host", "other.example"), ("X-Forwarded-Host", "other.example")])), 200)
        self.assertEqual([call[1] for call in upstream.calls], ["/bot%s/test/getMe" % token])        # only the path went upstream, and no header names a host
        self.assertTrue(all(name not in ("host", "x-forwarded-host") for _m, _t, headers, _b in upstream.calls for name, _v in headers))
        # the real upstream: a constant host and port, SNI, a verified certificate, a public address
        self.assertEqual((relay_server.UPSTREAM_HOST, relay_server.UPSTREAM_PORT), ("api.telegram.org", 443))
        context = relay_server.make_ssl_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        made = {}

        class Recorder:
            def __init__(self, host, port, timeout, context):
                made.update(host=host, port=port, context=context)

            def putrequest(self, method, target, skip_host, skip_accept_encoding):
                made["request"] = (method, target, skip_host)

            def putheader(self, name, value):
                made.setdefault("headers", []).append((name, value))

            def endheaders(self, body=None):
                made["body"] = body

            def getresponse(self):
                return mock.Mock(status=302, reason="Found", getheaders=lambda: [("Location", "https://other.example/")], read=lambda n: b"")

            def close(self):
                made["closed"] = True

        with mock.patch.object(relay_server, "_VerifiedConnection", Recorder):
            answer = relay_server.https_upstream("GET", "/bot%s/test/getMe" % token, [], b"")
        self.assertEqual((made["host"], made["port"]), ("api.telegram.org", 443))
        self.assertTrue(made["context"].check_hostname)
        self.assertEqual(made["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertIn(("Host", "api.telegram.org"), made["headers"])
        self.assertEqual(answer.status, 302)
        self.assertTrue(made["closed"])

    def test_the_https_connection_connects_to_a_public_address_only_and_names_the_host_in_sni(self):
        wrapped = []

        class Context:
            verify_mode = ssl.CERT_REQUIRED               # what a real ssl.SSLContext carries: http.client reads both when it builds the connection (Python 3.10)
            check_hostname = True

            def wrap_socket(self, sock, server_hostname=None):
                wrapped.append(server_hostname)
                return sock

        connection = relay_server._VerifiedConnection("api.telegram.org", 443, timeout=1, context=Context())
        private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in ("10.1.2.3", "127.0.0.1", "169.254.1.1", "192.168.1.1")]
        with mock.patch("socket.getaddrinfo", return_value=private), mock.patch("socket.socket") as made:
            with self.assertRaises(OSError):
                connection.connect()
            made.assert_not_called()                                                                 # not one connection attempt to a private address
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", (other_address(next(iter(pinned().addresses))), 443))]
        with mock.patch("socket.getaddrinfo", return_value=private + public), mock.patch("socket.socket") as made:
            connection.connect()
            self.assertEqual(wrapped, ["api.telegram.org"])
            made.return_value.connect.assert_called_once()
            self.assertEqual(made.return_value.connect.call_args[0][0][0], public[1][4][0])        # the documentation address is not a public one, the second is

    def test_an_upstream_redirect_is_returned_as_it_came_and_never_followed(self):
        answer = relay_server.UpstreamResponse(302, "Found", (("Location", "https://other.example/x"), ("Set-Cookie", "a=b"), ("Content-Type", "text/plain")), b"moved")
        upstream = FakeUpstream(answer)
        served = Served(self, upstream=upstream)
        response = served.request("GET", "/bot%s/test/getMe" % fake_token())
        self.assertEqual(status_of(response), 302)
        self.assertIn(b"Location: https://other.example/x\r\n", response)
        self.assertNotIn(b"Set-Cookie", response)
        self.assertEqual(body_of(response), b"moved")
        self.assertEqual(len(upstream.calls), 1)
        self.assertNotIn("HTTPRedirectHandler", (TGASSETS / "relay_server.py").read_text(encoding="utf-8"))

    def test_an_upstream_failure_is_a_generic_502_that_does_not_echo_the_request(self):
        token = fake_token()
        upstream = FakeUpstream(OSError("failed for /bot%s/test/getMe" % token))
        served = Served(self, upstream=upstream)
        response = served.request("POST", "/bot%s/test/getMe" % token, body=b"payload")
        self.assertEqual(status_of(response), 502)
        self.assertNotIn(token.split(":")[1].encode(), response)
        self.assertNotIn(token.split(":")[1], self.stderr.getvalue())

    def test_a_refused_request_is_answered_and_nothing_goes_upstream(self):
        upstream = FakeUpstream()
        served = Served(self, upstream=upstream)
        token = fake_token()
        for method, target in (("GET", "/bot%s/getMe" % token), ("POST", "/bot%s/test/get%%2fMe" % token), ("GET", "/file/bot%s/test/x" % token), ("PUT", "/bot%s/test/getMe" % token),
                               ("GET", "/bot%s/test/getMe?%s" % (token, "a" * 9000))):
            self.assertIn(status_of(served.request(method, target)), (404, 405, 414, 431), (method, target[:40]))
        self.assertEqual(upstream.calls, [])
        self.assertNotIn(token.split(":")[1], self.stderr.getvalue())

    def test_hostile_requests_are_bounded_and_refused(self):
        upstream = FakeUpstream()
        served = Served(self, upstream=upstream)
        line = "POST /bot%s/test/sendMessage HTTP/1.1\r\n" % fake_token()
        cases = {
            "CR in a header value": line.encode() + b"X-A: one\rX-B: two\r\n\r\n",
            "bare LF header": line.encode() + b"X-A: one\nX-B: two\r\n\r\n",
            "NUL in a value": line.encode() + b"X-A: one\x00two\r\n\r\n",
            "folded header": line.encode() + b"X-A: one\r\n two\r\n\r\n",
            "no colon": line.encode() + b"garbage\r\n\r\n",
            "space in the name": line.encode() + b"X A: one\r\n\r\n",
            "two lengths": line.encode() + b"Content-Length: 1\r\nContent-Length: 1\r\n\r\nx",
            "length and chunked": line.encode() + b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            "other coding": line.encode() + b"Transfer-Encoding: gzip\r\n\r\nx",
            "a negative length": line.encode() + b"Content-Length: -1\r\n\r\n",
            "a length that is no number": line.encode() + b"Content-Length: 1e3\r\n\r\n",
            "a huge length": line.encode() + b"Content-Length: %d\r\n\r\n" % (relay_server.MAX_BODY + 1),
            "chunk extension": line.encode() + b"Transfer-Encoding: chunked\r\n\r\n1;x=y\r\na\r\n0\r\n\r\n",
            "chunk size not hex": line.encode() + b"Transfer-Encoding: chunked\r\n\r\nzz\r\n",
            "a request line of two words": b"GET /x\r\n\r\n",
            "http 2": b"GET /x HTTP/2.0\r\n\r\n",
            "a space in the target": b"GET /bot x HTTP/1.1\r\n\r\n",
            "lower-case method": b"get /x HTTP/1.1\r\n\r\n",
            "a bare LF request line": b"GET /x HTTP/1.1\n\n",
        }
        for label, payload in cases.items():
            response = served.raw(payload, shut=True)
            self.assertIn(status_of(response), (400, 413, 431, 501), (label, response[:60]))
        self.assertEqual(upstream.calls, [], "no refused request reaches the upstream")
        many = line.encode() + b"".join(b"X-H%d: v\r\n" % n for n in range(relay_server.MAX_HEADERS + 1)) + b"\r\n"
        self.assertEqual(status_of(served.raw(many, shut=True)), 431)
        long_value = line.encode() + b"X-A: " + b"a" * (relay_server.MAX_HEADER_LINE + 10) + b"\r\n\r\n"
        self.assertEqual(status_of(served.raw(long_value, shut=True)), 431)
        long_line = b"GET /" + b"a" * (relay_server.MAX_REQUEST_LINE + 10) + b" HTTP/1.1\r\n\r\n"
        self.assertIn(status_of(served.raw(long_line, shut=True)), (400, 431))
        self.assertEqual(upstream.calls, [])

    def test_a_header_cannot_inject_a_second_request(self):
        upstream = FakeUpstream()
        served = Served(self, upstream=upstream)
        token = fake_token()
        smuggled = "GET /bot%s/test/getMe HTTP/1.1\r\n\r\n" % token
        for value in ("a\r\n" + smuggled, "a\n" + smuggled, "a\r" + smuggled):
            payload = ("POST /bot%s/test/sendMessage HTTP/1.1\r\nContent-Type: %s\r\nContent-Length: 0\r\n\r\n" % (token, value)).encode()
            self.assertEqual(status_of(served.raw(payload, shut=True)), 400, repr(value[:6]))
        self.assertEqual(upstream.calls, [], "neither the request nor the smuggled one went upstream")
        two = (("POST /bot%s/test/sendMessage HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}" % token) + smuggled).encode()
        self.assertEqual(status_of(served.raw(two, shut=True)), 200)
        self.assertEqual(len(upstream.calls), 1, "a second request in the same connection is never read: one request per connection")

    def test_a_chunked_body_is_read_whole_and_a_body_over_the_cap_is_refused(self):
        upstream = FakeUpstream()
        served = Served(self, upstream=upstream)
        token = fake_token()
        head = "POST /bot%s/test/sendDocument HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" % token
        self.assertEqual(status_of(served.raw(head.encode() + b"5\r\nhello\r\n6\r\n world\r\n0\r\nX-T: v\r\n\r\n")), 200)
        self.assertEqual(upstream.calls[0][3], b"hello world")
        with mock.patch.object(relay_server, "MAX_BODY", 8):
            self.assertEqual(status_of(served.raw(head.encode() + b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")), 413)
            self.assertEqual(status_of(served.raw(("POST /bot%s/test/x HTTP/1.1\r\nContent-Length: 9\r\n\r\n123456789" % token).encode())), 413)
        self.assertEqual(len(upstream.calls), 1)

    def test_a_chunked_body_has_an_idle_deadline_per_line_and_a_total_one(self):               # plan 5, task 13 fix round 1
        token = fake_token()
        head = ("POST /bot%s/test/sendDocument HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" % token).encode()

        def slow(served, gap, chunks):
            sock = socket.create_connection(("127.0.0.1", served.ports["http"]), timeout=5)
            self.addCleanup(sock.close)
            try:
                sock.sendall(head)
                for _ in range(chunks):
                    time.sleep(gap)
                    sock.sendall(b"1\r\nx\r\n")
                time.sleep(gap)
                sock.sendall(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):                 # the relay has ended it already
                pass
            data = b""
            while True:
                part = sock.recv(4096)
                if not part:
                    return data
                data += part

        with mock.patch.object(relay_server, "BODY_IDLE", 0.5), mock.patch.object(relay_server, "BODY_TOTAL", 30.0):
            upstream = FakeUpstream()
            served = Served(self, upstream=upstream)
            answer = slow(served, 0.3, 4)                                       # 1.5 s in all, never 0.5 s without a byte: the old deadline (0.5 s from the start) refused it
            self.assertEqual(status_of(answer), 200)
            self.assertEqual(upstream.calls[0][3], b"xxxx")
            stalled = socket.create_connection(("127.0.0.1", served.ports["http"]), timeout=5)
            self.addCleanup(stalled.close)
            stalled.sendall(head + b"1\r\nx\r\n")
            self.assertEqual(status_of(stalled.recv(300)), 408)                  # no byte for the idle time: ended
        with mock.patch.object(relay_server, "BODY_IDLE", 5.0), mock.patch.object(relay_server, "BODY_TOTAL", 0.6):
            upstream = FakeUpstream()
            served = Served(self, upstream=upstream)
            self.assertEqual(status_of(slow(served, 0.2, 6)), 408)               # a byte now and then, but the total is over
            self.assertEqual(upstream.calls, [])

    def test_the_status_and_the_error_body_of_a_refusal_agree(self):
        served = Served(self, upstream=FakeUpstream())
        token = fake_token()
        for method, target, status in (("PUT", "/bot%s/test/getMe" % token, 405), ("DELETE", "/bot%s/test/getMe" % token, 405), ("GET", "/bot%s/getMe" % token, 404), ("POST", "/file/bot%s/test/x" % token, 404)):
            answer = served.request(method, target)
            self.assertEqual(status_of(answer), status, (method, target))
            self.assertEqual(json.loads(body_of(answer))["error_code"], status, (method, target))

    def test_the_memory_budget_refuses_what_it_cannot_hold(self):
        upstream = FakeUpstream()
        with mock.patch.object(relay_server, "MAX_INFLIGHT", 10):
            served = Served(self, upstream=upstream)
            response = served.request("POST", "/bot%s/test/sendMessage" % fake_token(), body=b"x" * 11)
        self.assertEqual(status_of(response), 503)
        self.assertEqual(upstream.calls, [])
        self.assertEqual(served.relay.budget.used, 0, "what a request held is given back")

    def test_a_slow_head_times_out_and_http_connections_are_capped(self):
        with mock.patch.object(relay_server, "HEAD_TIMEOUT", 0.4), mock.patch.object(relay_server, "MAX_HTTP_CONNECTIONS", 1):
            served = Served(self, upstream=FakeUpstream())
            slow = socket.create_connection(("127.0.0.1", served.ports["http"]), timeout=5)
            self.addCleanup(slow.close)
            slow.sendall(b"GET /x HTTP/1.1\r\nX-A: b")
            time.sleep(0.1)
            self.assertEqual(status_of(served.raw(b"GET /x HTTP/1.1\r\n\r\n")), 503)             # over the cap
            self.assertEqual(status_of(slow.recv(200)), 408)                                       # the slow head is ended

    def test_a_body_that_stalls_is_ended(self):
        with mock.patch.object(relay_server, "BODY_IDLE", 0.3):
            upstream = FakeUpstream()
            served = Served(self, upstream=upstream)
            sock = socket.create_connection(("127.0.0.1", served.ports["http"]), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(("POST /bot%s/test/sendMessage HTTP/1.1\r\nContent-Length: 10\r\n\r\nabc" % fake_token()).encode())
            self.assertEqual(status_of(sock.recv(200)), 408)
            self.assertEqual(upstream.calls, [])


# ---------------------------------------------------------------- record mode and the logs

class RecordMode(QuietMixin, unittest.TestCase):
    def _served(self, **kwargs):
        folder = make_project(self, {})
        record = relay_server.JsonlLog(str(folder / "recorded.jsonl"), relay_server.MAX_RECORD_BYTES, relay_server.MAX_RECORD_LINES)

        def never(*_args, **_kwargs):
            raise AssertionError("the record mode has no outbound network")

        async def never_open(*_args, **_kwargs):
            raise AssertionError("the record mode has no outbound network")

        served = Served(self, "record", record_log=record, upstream=never, open_target=never_open, record_sleep_max=0.05, **kwargs)
        return folder, served

    def test_record_mode_answers_a_fake_api_logs_calls_and_has_no_outbound_network(self):
        folder, served = self._served()
        self.assertEqual(sorted(served.ports), ["http"], "no SOCKS listener in the record mode")
        token = fake_token()
        secret = token.split(":", 1)[1]
        me = json.loads(body_of(served.request("GET", "/bot%s/test/getMe" % token)))
        self.assertEqual((me["ok"], me["result"]["is_bot"]), (True, True))
        sent = json.loads(body_of(served.request("POST", "/bot%s/test/sendMessage?parse_mode=HTML" % token, [("Content-Type", "application/json")],
                                                 json.dumps({"chat_id": 7, "text": "hello", "leak": secret}).encode())))
        self.assertTrue(sent["ok"] and "message_id" in sent["result"])
        self.assertEqual(json.loads(body_of(served.request("GET", "/bot%s/test/getUpdates?timeout=30" % token))), {"ok": True, "result": []})
        self.assertEqual(status_of(served.request("POST", "/bot%s/getMe" % token)), 404)             # a path that is not a test path is no call
        served.close()
        lines = [json.loads(line) for line in (folder / "recorded.jsonl").read_text(encoding="utf-8").splitlines()]
        calls = [line for line in lines if "method" in line]
        self.assertEqual([c["method"] for c in calls], ["getMe", "sendMessage", "getUpdates"])
        self.assertEqual(calls[1]["path"], "/bot111111:***/test/sendMessage")
        self.assertEqual(calls[1]["query"], "parse_mode=HTML")
        self.assertEqual(json.loads(calls[1]["body"]), {"chat_id": 7, "text": "hello", "leak": "***"})
        self.assertEqual(lines[-1], {"end": True, "records": 3, "dropped": 0})
        raw = (folder / "recorded.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn(secret, self.stderr.getvalue())
        self.assertEqual(tg_relay.read_log_state(folder / "recorded.jsonl")["state"], "complete")

    def test_a_recorded_payload_is_clipped_escaped_and_never_a_second_line(self):
        folder, served = self._served()
        hostile = ("line one\n" + '{"end": true, "records": 0, "dropped": 0}' + "\x1b]52;c;ZGF0YQ==\x07" + "é\u202e" + "x" * (relay_server.RECORD_BODY_CHARS + 5)).encode("utf-8")
        served.request("POST", "/bot%s/test/sendMessage" % fake_token(), body=hostile)
        served.close()
        raw = (folder / "recorded.jsonl").read_bytes()
        self.assertTrue(raw.isascii(), "every byte of a payload is escaped")
        lines = raw.decode("ascii").splitlines()
        self.assertEqual(len(lines), 2)                                                              # the call and the end: the payload cannot add a line
        call = json.loads(lines[0])
        self.assertTrue(call["body_clipped"])
        self.assertLessEqual(len(call["body"]), relay_server.RECORD_BODY_CHARS)
        self.assertEqual(call["body_bytes"], len(hostile))

    def test_a_log_that_reached_its_cap_reads_as_incomplete_never_complete(self):
        folder = make_project(self, {})
        path = folder / "recorded.jsonl"
        log = relay_server.JsonlLog(str(path), 1500, 100)
        written = [log.append({"n": n, "pad": "x" * 100}) for n in range(40)]
        self.assertTrue(written[0] and not written[-1])
        self.assertGreater(log.dropped, 0)
        log.close()
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(1 for line in lines if line.get("incomplete")), 1)
        self.assertEqual(lines[-1]["end"], True)
        self.assertGreater(lines[-1]["dropped"], 0)
        self.assertLessEqual(path.stat().st_size, 1500 + relay_server.RESERVE)
        state = tg_relay.read_log_state(path)
        self.assertEqual(state["state"], "incomplete")
        by_lines = folder / "by-lines.jsonl"
        log = relay_server.JsonlLog(str(by_lines), 10 ** 6, 3)
        for n in range(5):
            log.append({"n": n})
        log.close()
        self.assertEqual(tg_relay.read_log_state(by_lines)["state"], "incomplete")

    def test_a_log_is_complete_only_when_it_ends_with_its_own_end_line(self):
        folder = make_project(self, {})
        path = folder / "a.jsonl"
        self.assertEqual(tg_relay.read_log_state(path)["state"], "absent")
        path.write_text("", encoding="utf-8")
        self.assertEqual(tg_relay.read_log_state(path)["state"], "empty")
        log = relay_server.JsonlLog(str(path), 10 ** 6, 100)
        log.append({"a": 1})
        self.assertEqual(tg_relay.read_log_state(path)["state"], "incomplete", "a log that was not closed (the relay was killed) is not the whole story")
        log.close()
        self.assertEqual(tg_relay.read_log_state(path), {"state": "complete", "records": 1, "dropped": 0})
        path.write_text(path.read_text(encoding="utf-8") + '{"a":2}\n', encoding="utf-8")           # a line after the end line
        self.assertEqual(tg_relay.read_log_state(path)["state"], "incomplete")
        forged = folder / "b.jsonl"
        forged.write_text('{"end":true,"records":0,"dropped":0}\n{"end":true,"records":0,"dropped":0}\n', encoding="utf-8")
        self.assertEqual(tg_relay.read_log_state(forged)["state"], "complete")                      # the shape alone is all a reader can check; the importer masks everything else
        link = folder / "c.jsonl"
        link.symlink_to(path)
        self.assertEqual(tg_relay.read_log_state(link)["state"], "incomplete")

    def test_a_log_is_not_opened_through_a_link(self):
        folder = make_project(self, {"target.txt": "keep"})
        (folder / "log.jsonl").symlink_to(folder / "target.txt")
        with self.assertRaises(OSError):
            relay_server.JsonlLog(str(folder / "log.jsonl"), 1000, 10)
        self.assertEqual((folder / "target.txt").read_text(encoding="utf-8"), "keep")

    def test_the_relay_main_refuses_a_bad_port_and_a_bad_table_and_stops_on_a_signal(self):
        folder = make_project(self, {"bad.json": "[]"})
        self.assertEqual(relay_server.main(["--mode", "record", "--http-port", "0"]), 2)
        self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(folder / "bad.json")]), 2)
        self.assertEqual(relay_server.main(["--mode", "forward", "--pins", str(folder / "none.json")]), 2)
        self.assertEqual(relay_server.main(["--mode", "other"]), 2)


# ---------------------------------------------------------------- the admission of the networks and the container

TG_IN = "qa-%s_tg_in" % RUN
TG_OUT = "qa-%s_tg_out" % RUN
RELAY = "qa-%s-tgrelay" % RUN
USER = "qa-%s-tguser" % RUN


class Admission(unittest.TestCase):
    def setUp(self):
        self.lock = provision.load_lock()

    def test_relay_container_argv_is_hardened_and_only_it_has_the_out_network(self):
        folder = make_project(self, {"x/relay_server.py": "", "x/test-dcs.json": "{}", "t/recorded.jsonl": ""})
        sources = {"relay.refused.jsonl": folder / "t/recorded.jsonl"}
        argv = tg_relay.relay_argv(RUN, "forward", self.lock, folder / "x", sources, provision.FALLBACK_USER, None, "172.30.0.0/24")
        text = " ".join(argv)
        for needle in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 512", "--memory 512m", "--memory-swap 512m", "--cpus 1", "--network " + TG_IN,
                       "--network-alias=tgrelay", "--name " + RELAY, "--user %s" % provision.FALLBACK_USER, "--label deep-qa.run=" + RUN, "--label deep-qa.tool=tg-relay", "-e DO_NOT_TRACK=1",
                       "--entrypoint python3", "--pull never", "--rm", "-d"):
            self.assertIn(needle, text)
        self.assertNotIn(TG_OUT, text, "the outbound side is joined afterwards, by connect_argv")
        self.assertNotIn(" -p ", text)                                                               # no host port
        self.assertNotIn("--privileged", text)
        mounts = [argv[i + 1] for i, word in enumerate(argv) if word == "-v"]
        self.assertEqual(mounts, ["%s:/relay:ro" % (folder / "x"), "%s:/log/relay.refused.jsonl:rw" % (folder / "t/recorded.jsonl")])
        self.assertNotIn("TOKEN", text.upper().replace("TOKEN-", ""))                              # no variable carries a credential
        self.assertEqual([argv[i + 1] for i, w in enumerate(argv) if w == "-e"], ["DO_NOT_TRACK=1"])
        self.assertTrue(argv[argv.index("--user") + 1] != "0:0")
        self.assertEqual(argv[argv.index(self.lock["python-slim"]["image"] if False else provision.image_ref("python-slim", self.lock)) + 1:][:2], ["-B", "/relay/relay_server.py"])
        # the forward relay is told where its bot file is: one folder, read-only, and the variable that names the file; never the token
        bound = tg_relay.relay_argv(RUN, "forward", self.lock, folder / "x", sources, provision.FALLBACK_USER, folder / "t", "172.30.0.0/24")
        self.assertEqual([bound[i + 1] for i, word in enumerate(bound) if word == "-v"], ["%s:/relay:ro" % (folder / "x"), "%s:/log/relay.refused.jsonl:rw" % (folder / "t/recorded.jsonl"), "%s:/bind:ro" % (folder / "t")])
        self.assertEqual([bound[i + 1] for i, word in enumerate(bound) if word == "-e"], ["DO_NOT_TRACK=1", "TG_RELAY_BOT_FILE=/bind/allowed-bot.json"])
        self.assertNotIn("--bot-file", bound)
        self.assertEqual(bound[bound.index("--socks-listen") + 1], "auto")
        self.assertEqual(bound[bound.index("--socks-subnet") + 1], "172.30.0.0/24")                 # the relay is told where SOCKS may listen: inside the driver's network
        # a record-mode relay has the same shape with its own log
        record = tg_relay.relay_argv(RUN, "record", self.lock, folder / "x", {"recorded.jsonl": folder / "t/recorded.jsonl"}, provision.FALLBACK_USER)
        self.assertIn("--record-log", record)
        self.assertNotIn("--socks-port-off", record)
        # the networks: tg_in internal and isolated, tg_out plain
        make_in = tg_relay.create_network_argv(RUN, "in")
        self.assertIn("--internal", make_in)
        self.assertIn("com.docker.network.bridge.gateway_mode_ipv4=isolated", make_in)
        make_out = tg_relay.create_network_argv(RUN, "out")
        self.assertNotIn("--internal", make_out)
        for argv_ in (make_in, make_out):
            self.assertIn("deep-qa.run=" + RUN, argv_)
        # the one name that may be the relay, and the alias only for it
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", ["x"], lock=self.lock, network="none", name="qa-%s-fwd" % RUN, aliases=("tgrelay",))
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", ["x"], lock=self.lock, network=TG_IN, name=RELAY, aliases=("other",))
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["x"], lock=self.lock, network="none", name=RELAY, aliases=("tgrelay",))

    def test_a_scanner_or_the_bot_service_may_never_join_tg_out(self):
        hostile = (OTHER_RUN, RUN)
        names = ["qa-%s-tgrelay" % OTHER_RUN, "QA-%s-TGRELAY" % RUN, "qa-%s-TgRelay" % RUN, "qa-%s-tgrelay2" % RUN, "qa-%s-tgrelay-x" % RUN, "qa-%s-tgrelay " % RUN, " qa-%s-tgrelay" % RUN,
                 "xqa-%s-tgrelay" % RUN, "qa-%s-tgrelay\n" % RUN, "qa-%s-tguser" % RUN, "qa-%s-fwd" % RUN, "qa-%s-pub" % RUN, "qa-%s-canary" % RUN, "qa-%s-egress" % RUN,
                 "qa-%s-node-inspector" % RUN, "tgrelay", "bot", "app", "web", "", None, "qa-%s-" % RUN, "qa--tgrelay"]
        for network in (TG_OUT, TG_IN):
            tools = ("python-slim", "debian-slim", "zap", "nuclei", "schemathesis", "hurl", "dalfox", "squid", "mobsf", "node", "tui-test", "bats")
            for tool in tools:
                for name in names + [RELAY, USER]:
                    if tool == "python-slim" and name == RELAY:
                        continue
                    if tool == "python-slim" and name == USER and network == TG_IN:
                        continue
                    with self.assertRaises(ValueError, msg=(network, tool, name)):
                        provision._check_network(tool, network, name)
        self.assertIsNone(provision._check_network("python-slim", TG_OUT, RELAY))
        self.assertIsNone(provision._check_network("python-slim", TG_IN, RELAY))
        # another run's network, the right container
        for network in ("qa-%s_tg_out" % OTHER_RUN, "qa-%s_tg_in" % OTHER_RUN, "QA-%s_TG_OUT" % RUN, "qa-%s_tg_out2" % RUN, "qa-%s_tg_outx" % RUN, "qa-%s_tg_in " % RUN, "qa-%s_tg" % RUN):
            with self.assertRaises(ValueError, msg=network):
                provision._check_network("python-slim", network, RELAY)
        for network in (TG_OUT, TG_IN):                                                              # a container namespace of the relay is not a network to join either
            with self.assertRaises(ValueError):
                provision._check_network("python-slim", "container:" + RELAY, "qa-%s-canary" % RUN)
        del hostile

    def test_the_telethon_container_joins_tg_in_only(self):
        self.assertIsNone(provision._check_network("python-slim", TG_IN, USER))
        for name in (USER + "2", USER + "-x", "QA-%s-TGUSER" % RUN, "qa-%s-tguser" % OTHER_RUN, "", None, "qa-%s-tgrelay2" % RUN):
            with self.assertRaises(ValueError, msg=name):
                provision._check_network("python-slim", TG_IN, name)
        with self.assertRaises(ValueError):
            provision._check_network("python-slim", TG_OUT, USER)
        with self.assertRaises(ValueError):
            provision._check_network("python-slim", "qa-%s_tg_in" % OTHER_RUN, USER)
        with self.assertRaises(ValueError):
            provision._check_network("debian-slim", TG_IN, USER)
        good = provision.docker_argv("python-slim", ["x"], lock=self.lock, network=TG_IN, name=USER)          # task 17: docker_argv admits the name, on its own network and run only
        self.assertEqual(good[good.index("--name") + 1], USER)
        for network, name in ((TG_OUT, USER), ("none", USER + "2"), (TG_IN, "qa-%s-tguser" % OTHER_RUN), ("qa-%s_tg_in" % OTHER_RUN, USER)):
            with self.assertRaises(ValueError, msg=(network, name)):
                provision.docker_argv("python-slim", ["x"], lock=self.lock, network=network, name=name)
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["x"], lock=self.lock, network=TG_IN, name=USER)

    def test_only_the_relay_joins_the_telegram_networks_and_the_project_ones_with_the_alias(self):
        self.assertEqual(provision.connect_argv(TG_OUT, RELAY, alias="tgrelay"), ["docker", "network", "connect", "--alias=tgrelay", TG_OUT, RELAY])
        self.assertEqual(provision.connect_argv("qa-%s_default" % RUN, RELAY, alias="tgrelay")[-2:], ["qa-%s_default" % RUN, RELAY])
        self.assertEqual(provision.connect_argv("shop_net", RELAY)[-2:], ["shop_net", RELAY])
        self.assertEqual(provision.disconnect_argv("shop_net", RELAY)[-2:], ["shop_net", RELAY])
        for bad in ("qa-%s_egress_out" % RUN, "qa-%s_egress_in" % RUN, "qa-%s_publish" % RUN, "qa-%s_mobsf" % RUN, "qa-%s_qa_scan" % RUN, "qa-%s_default" % OTHER_RUN, TG_OUT.replace(RUN, OTHER_RUN),
                    "bridge", "host", "none", "qa-other", ""):
            with self.assertRaises(ValueError, msg=bad):
                provision.connect_argv(bad, RELAY)
        for container in ("qa-%s-tgrelay2" % RUN, "QA-%s-TGRELAY" % RUN, "qa-%s-tgrelay" % OTHER_RUN if False else "qa-%s-tguser" % RUN, "qa-%s-fwd" % RUN, "", "bot"):
            with self.assertRaises(ValueError, msg=container):
                provision.connect_argv(TG_OUT, container)
        publisher = "qa-%s-pub" % RUN
        for network in (TG_OUT, TG_IN):
            with self.assertRaises(ValueError, msg=network):                                          # the outbound side is the relay's alone, and the internal one is not a project network
                provision.connect_argv(network, publisher)
        self.assertEqual(provision.connect_argv("qa-%s_default" % RUN, publisher)[-2:], ["qa-%s_default" % RUN, publisher])      # the publisher keeps what it had
        for alias in ("", "-x", "a b", "a\n", "a" * 70, "a;b"):
            with self.assertRaises(ValueError, msg=alias):
                provision.connect_argv(TG_OUT, RELAY, alias=alias)

    def test_provision_names_the_relay_and_its_networks_only_for_a_generated_run_id(self):
        self.assertEqual(provision.tgrelay_name(RUN), RELAY)
        self.assertEqual((provision.tg_network_name(RUN, "in"), provision.tg_network_name(RUN, "out")), (TG_IN, TG_OUT))
        for bad in ("", "x", RUN + "\n", "../" + RUN, None):
            with self.assertRaises(ValueError):
                provision.tgrelay_name(bad)
        with self.assertRaises(ValueError):
            provision.tg_network_name(RUN, "side")


# ---------------------------------------------------------------- the override file

class Override(unittest.TestCase):
    def test_the_override_file_sets_only_the_api_root_variable(self):
        text = tg_relay.override_text("bot", "TG_API_ROOT")
        lines = [line for line in text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(lines, ["services:", '  "bot":', "    environment:", '      "TG_API_ROOT": "http://tgrelay:%d"' % tg_relay.HTTP_PORT])
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is not None:
            self.assertEqual(yaml.safe_load(text), {"services": {"bot": {"environment": {"TG_API_ROOT": "http://tgrelay:%d" % tg_relay.HTTP_PORT}}}})
        for key in ("ports", "volumes", "networks", "command", "entrypoint", "image", "build", "privileged", "cap_add", "extra_hosts", "env_file", "depends_on", "user"):
            self.assertNotIn(key, text)
        self.assertEqual(tg_relay.override_text("web.app-1", "API_BASE_URL").count("environment"), 1)

    def test_the_variable_name_must_be_valid_and_the_service_a_plain_name(self):
        for name in ("", "1X", "A B", "A=B", "A\nB", 'A"B', "A-B", "A.B", "A" * 65, "é", "A\x00", "${X}", "LD_PRELOAD", "PATH", "PYTHONPATH", "NODE_OPTIONS", "HTTP_PROXY", "https_proxy", "DO_NOT_TRACK", "HOME", None, 7):
            with self.assertRaises(ValueError, msg=repr(name)):
                tg_relay.check_env_name(name)
            with self.assertRaises(ValueError, msg=repr(name)):
                tg_relay.override_text("bot", name)
        for service in ("", "-x", ".x", "a b", "a\nb", "a:b", 'a"b', "a" * 64, "é", None, "a{b}"):
            with self.assertRaises(ValueError, msg=repr(service)):
                tg_relay.override_text(service, "TG_API_ROOT")
        for name in ("TG_API_ROOT", "_X", "bot_api_url", "A1"):
            self.assertEqual(tg_relay.check_env_name(name), name)

    def test_the_file_is_written_under_the_run_through_the_safe_path_and_never_through_a_link(self):
        root = make_project(self, {".deep-qa/scope.yml": ""})
        run_dir = root / ".deep-qa/runs" / RUN
        (run_dir / "telegram").mkdir(parents=True)
        tg_relay.write_in_run(root, RUN, ("telegram",), tg_relay.OVERRIDE_NAME, b"one\n")
        self.assertEqual((run_dir / "telegram/relay.override.yml").read_text(encoding="utf-8"), "one\n")
        self.assertEqual(stat_mode(run_dir / "telegram/relay.override.yml"), 0o644)
        tg_relay.write_in_run(root, RUN, ("telegram",), tg_relay.OVERRIDE_NAME, b"two\n")
        self.assertEqual((run_dir / "telegram/relay.override.yml").read_text(encoding="utf-8"), "two\n")
        self.assertEqual(sorted(p.name for p in (run_dir / "telegram").iterdir()), ["relay.override.yml"], "no temporary file is left")
        outside = root / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        (run_dir / "telegram/relay.override.yml").unlink()
        (run_dir / "telegram/relay.override.yml").symlink_to(outside)                                # a planted link at the name
        with self.assertRaises(ValueError):
            tg_relay.write_in_run(root, RUN, ("telegram",), tg_relay.OVERRIDE_NAME, b"three\n")
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")
        (run_dir / "telegram").rename(run_dir / "telegram-real")                                      # a link at the folder
        (run_dir / "telegram").symlink_to(root)
        with self.assertRaises(ValueError):
            tg_relay.write_in_run(root, RUN, ("telegram",), tg_relay.OVERRIDE_NAME, b"four\n")
        self.assertFalse((root / tg_relay.OVERRIDE_NAME).exists())
        with self.assertRaises(ValueError):
            tg_relay.read_in_run(root, RUN, ("telegram",), tg_relay.STATE_NAME)
        (run_dir / "sandbox").symlink_to(root)                                                        # a link where the code folder goes
        with self.assertRaises(ValueError):
            tg_relay.write_in_run(root, RUN, ("sandbox", tg_relay.CODE_FOLDER), tg_relay.SERVER_NAME, b"x")
        self.assertFalse((root / tg_relay.CODE_FOLDER).exists())


def stat_mode(path: Path) -> int:
    return os.stat(str(path)).st_mode & 0o777


# ---------------------------------------------------------------- the wrapper against a fake Docker engine

class FakeDocker:
    """Just enough of the engine for `tg_relay.py`: containers, networks, labels and the aliases a container is joined with."""

    def __init__(self, project_networks=("qa-%s_default" % RUN,), image=True):
        self.calls = []
        self.containers = {}
        self.networks = {}
        self.image = image
        self.fail = set()
        self.members = {}                                                                             # network -> {container id: {"Name": ..., "aliases": [...]}}
        for name in project_networks:
            self.networks[name] = {"labels": {"com.docker.compose.project": "qa-" + RUN, "deep-qa.run": RUN}, "internal": True, "driver": "bridge", "isolated": True}
            self.members[name] = {}

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        for key in self.fail:
            if key in " ".join(argv):
                return 1, "", "forced failure: " + key
        words = " ".join(argv)
        if argv[:3] == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": "unix:///var/run/docker.sock"}}}]), ""
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "[]", "") if self.image else (1, "", "No such image")
        if argv[:3] == ["docker", "network", "create"]:
            name = argv[-1]
            if name in self.networks:
                return 1, "", "network with name %s already exists" % name
            labels = {argv[i + 1].split("=", 1)[0]: argv[i + 1].split("=", 1)[1] for i, w in enumerate(argv) if w == "--label"}
            isolated = "com.docker.network.bridge.gateway_mode_ipv4=isolated" in argv
            self.networks[name] = {"labels": labels, "internal": "--internal" in argv, "driver": "bridge", "isolated": isolated}
            self.members[name] = {}
            return 0, name, ""
        if argv[:3] == ["docker", "network", "inspect"]:
            net = self.networks.get(argv[-1])
            if net is None:
                return 1, "[]", "No such network"
            options = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated", "com.docker.network.bridge.gateway_mode_ipv6": "isolated"} if net["isolated"] else {}
            containers = {ident: {"Name": entry["Name"]} for ident, entry in self.members[argv[-1]].items()}
            return 0, json.dumps([{"Name": argv[-1], "Internal": net["internal"], "Driver": net["driver"], "Labels": net["labels"], "Options": options,
                                   "IPAM": {"Driver": "default", "Config": [{"Subnet": "172.30.0.0/24"}]}, "Containers": containers}]), ""
        if argv[:3] == ["docker", "network", "ls"]:
            label = argv[argv.index("--filter") + 1].split("=", 1)[1]
            key, value = label.split("=", 1)
            return 0, "\n".join(n for n, d in self.networks.items() if d["labels"].get(key) == value), ""
        if argv[:3] == ["docker", "network", "rm"]:
            name = argv[-1]
            if self.members.get(name):
                return 1, "", "network %s has active endpoints" % name
            self.networks.pop(name, None)
            self.members.pop(name, None)
            return 0, name, ""
        if argv[:3] == ["docker", "network", "connect"]:
            network, container = argv[-2], argv[-1]
            alias = [a.split("=", 1)[1] for a in argv if a.startswith("--alias=")]
            if network not in self.networks or container not in self.containers:
                return 1, "", "No such object"
            if container in self.containers and network in self.containers[container]["networks"]:
                return 1, "", "endpoint with name %s already exists in network %s" % (container, network)
            self.containers[container]["networks"][network] = alias
            self.members[network][self.containers[container]["id"]] = {"Name": container}
            return 0, "", ""
        if argv[:3] == ["docker", "network", "disconnect"]:
            network, container = argv[-2], argv[-1]
            self.containers[container]["networks"].pop(network, None)
            self.members[network].pop(self.containers[container]["id"], None)
            return 0, "", ""
        if argv[:2] == ["docker", "run"]:
            name = argv[argv.index("--name") + 1]
            network = argv[argv.index("--network") + 1]
            labels = {argv[i + 1].split("=", 1)[0]: argv[i + 1].split("=", 1)[1] for i, w in enumerate(argv) if w == "--label"}
            alias = [a.split("=", 1)[1] for a in argv if a.startswith("--network-alias=")]
            ident = "%012x" % (len(self.containers) + 1)
            self.containers[name] = {"id": ident, "labels": labels, "running": True, "networks": {network: alias}}
            self.members[network][ident] = {"Name": name}
            return 0, ident, ""
        if argv[:2] == ["docker", "inspect"]:
            found = self.containers.get(argv[-1]) or next((c for n, c in self.containers.items() if c["id"] == argv[-1]), None)
            if found is None:
                return 1, "[]", "No such object"
            name = next(n for n, c in self.containers.items() if c is found)
            return 0, json.dumps([{"Name": "/" + name, "State": {"Running": found["running"]}, "Config": {"Labels": found["labels"]},
                                   "NetworkSettings": {"Networks": {n: {"Aliases": a} for n, a in found["networks"].items()}}}]), ""
        if argv[:2] == ["docker", "stop"]:
            if argv[-1] in self.containers:
                self.containers[argv[-1]]["running"] = False
            return 0, "", ""
        if argv[:3] == ["docker", "rm", "-f"]:
            found = self.containers.pop(argv[-1], None)
            if found is not None:
                for network in found["networks"]:
                    self.members[network].pop(found["id"], None)
            return 0, "", ""
        raise AssertionError("an unexpected docker command: %s" % words)

    def add_service(self, name, network, aliases=()):
        ident = "%012x" % (0xabc000 + len(self.containers))
        self.containers[name] = {"id": ident, "labels": {"com.docker.compose.project": "qa-" + RUN}, "running": True, "networks": {network: list(aliases)}}
        self.members[network][ident] = {"Name": name}


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": ""})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.docker = FakeDocker()
        for patcher in (mock.patch.object(tg_relay, "RUNNER", self.docker), mock.patch.object(tg_relay, "SLEEP", lambda _s: None),
                        mock.patch.object(tg_relay, "ledger_note", lambda *a, **k: self.notes.append(a[2])), mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///var/run/docker.sock"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.notes = []

    def run_cmd(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tg_relay.main(["--root", str(self.root)] + list(args))
        return code, out.getvalue(), err.getvalue()

    def up(self, *extra):
        return self.run_cmd("up", "--run", RUN, *extra)

    def test_up_creates_the_networks_the_relay_and_the_state_and_attach_joins_the_project(self):
        code, out, err = self.up("--service", "bot", "--env-name", "TG_API_ROOT")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(n for n in self.docker.networks if "_tg_" in n), [TG_IN, TG_OUT])
        self.assertTrue(all(self.docker.networks[n]["labels"].get("deep-qa.run") == RUN for n in (TG_IN, TG_OUT)))
        self.assertTrue(self.docker.networks[TG_IN]["internal"] and self.docker.networks[TG_IN]["isolated"])
        self.assertFalse(self.docker.networks[TG_OUT]["internal"])
        relay = self.docker.containers[RELAY]
        self.assertEqual(sorted(relay["networks"]), [TG_IN, TG_OUT])
        self.assertEqual(relay["networks"][TG_IN], ["tgrelay"])                                       # the alias on the internal side (docker run) ...
        self.assertEqual(relay["networks"][TG_OUT], ["tgrelay"])                                      # ... and on the outbound side (connect)
        self.assertEqual(relay["labels"], {"deep-qa.run": RUN, "deep-qa.tool": "tg-relay"})
        state = json.loads((self.run_dir / "telegram/relay.json").read_text(encoding="utf-8"))
        self.assertEqual((state["mode"], state["api_root"], state["alias"]), ("forward", "http://tgrelay:8081", "tgrelay"))
        override = (self.run_dir / "telegram/relay.override.yml").read_text(encoding="utf-8")
        self.assertIn('"TG_API_ROOT": "http://tgrelay:8081"', override)
        self.assertEqual((self.run_dir / "sandbox/tgrelay/relay_server.py").read_bytes(), (TGASSETS / "relay_server.py").read_bytes())
        self.assertEqual((self.run_dir / "sandbox/tgrelay/test-dcs.json").read_bytes(), (TGASSETS / "test-dcs.json").read_bytes())
        log = self.run_dir / "telegram/relay.refused.jsonl"
        self.assertTrue(log.is_file() and stat_mode(log) == 0o600)
        self.assertFalse((self.run_dir / "telegram/recorded.jsonl").exists(), "the forward mode has no record log")
        self.assertEqual(self.notes, [{"telegram_relay": "up", "mode": "forward", "service": "bot", "env_name": "TG_API_ROOT"}])
        run_calls = [c for c in self.docker.calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(run_calls), 1)
        # the project comes up afterwards and the relay joins it
        project = "qa-%s_default" % RUN
        code, out, err = self.run_cmd("attach", "--run", RUN)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["attached"], [project])
        self.assertEqual(relay["networks"][project], ["tgrelay"])
        calls_before = len(self.docker.calls)
        code, out, err = self.run_cmd("attach", "--run", RUN)                                          # idempotent: nothing is connected again
        self.assertEqual(code, 0, err)
        self.assertEqual([c for c in self.docker.calls[calls_before:] if c[:3] == ["docker", "network", "connect"]], [])
        status = json.loads(self.run_cmd("status", "--run", RUN)[1])
        self.assertEqual((status["up"], status["container"], status["attached"], status["networks"]), (True, "running", [project], [TG_IN, TG_OUT]))
        self.assertEqual(status["logs"]["relay.refused.jsonl"]["state"], "empty")

    def test_a_forward_relay_is_not_left_running_without_its_ledger_note_and_a_record_relay_is(self):      # plan 5, task 13 fix round 1
        def refuse(*_args, **_kwargs):
            raise tg_relay.LedgerNoteError(5, "the guard refused the ledger note (exit 1)")

        with mock.patch.object(tg_relay, "ledger_note", refuse):
            code, _out, err = self.up("--service", "bot")
            self.assertEqual(code, 5)
            self.assertIn("ledger note", err)
            self.assertEqual((self.docker.containers, {n for n in self.docker.networks if "_tg_" in n}), ({}, set()), "the relay that started is removed again, and its networks")
            self.assertFalse((self.run_dir / "telegram/relay.json").exists())
            self.assertFalse((self.run_dir / "telegram/relay.override.yml").exists())
            self.assertTrue(any(c[:2] == ["docker", "run"] for c in self.docker.calls), "it had started: the note is written after the start, and the removal is by label")
            code, _out, err = self.up("--mode", "record")
            self.assertEqual(code, 0)
            self.assertIn("ledger note could not be written", err)
            self.assertIn(RELAY, self.docker.containers)

    def test_the_ledger_note_names_the_service_and_the_variable(self):
        self.assertEqual(self.up("--service", "web.app", "--env-name", "BOT_API_BASE")[0], 0)
        self.assertEqual(self.notes, [{"telegram_relay": "up", "mode": "forward", "service": "web.app", "env_name": "BOT_API_BASE"}])
        self.run_cmd("down", "--run", RUN)
        self.notes.clear()
        self.assertEqual(self.up()[0], 0)
        self.assertEqual(self.notes, [{"telegram_relay": "up", "mode": "forward", "service": None, "env_name": None}], "no override: no variable")

    def test_up_in_record_mode_has_no_outbound_network_and_logs_to_the_record_file(self):
        code, _out, err = self.up("--mode", "record")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(n for n in self.docker.networks if "_tg_" in n), [TG_IN])
        self.assertEqual(sorted(self.docker.containers[RELAY]["networks"]), [TG_IN])
        self.assertFalse(any(TG_OUT in " ".join(c) for c in self.docker.calls))
        self.assertTrue((self.run_dir / "telegram/recorded.jsonl").is_file())
        self.assertFalse((self.run_dir / "telegram/relay.override.yml").exists(), "no --service: no override")
        run = next(c for c in self.docker.calls if c[:2] == ["docker", "run"])
        self.assertIn("--record-log", run)
        self.assertNotIn("--refused-log", run)

    def test_a_second_up_is_refused_and_a_log_of_an_earlier_session_is_kept_aside(self):
        self.assertEqual(self.up("--mode", "record")[0], 0)
        self.assertEqual(self.up("--mode", "record")[0], 2)
        (self.run_dir / "telegram/recorded.jsonl").write_text('{"end":true,"records":0,"dropped":0}\n', encoding="utf-8")
        self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)
        self.assertEqual(self.up("--mode", "record")[0], 0)
        self.assertEqual((self.run_dir / "telegram/recorded.1.jsonl").read_text(encoding="utf-8"), '{"end":true,"records":0,"dropped":0}\n')
        self.assertEqual((self.run_dir / "telegram/recorded.jsonl").stat().st_size, 0)

    def test_up_refuses_a_bad_name_an_image_that_is_missing_and_a_planted_link(self):
        for name in ("A B", "LD_PRELOAD", "1X"):
            self.assertEqual(self.up("--service", "bot", "--env-name", name)[0], 2, name)
        self.assertEqual(self.up("--service", "bad name")[0], 2)
        self.assertEqual(self.docker.containers, {})
        self.docker.image = False
        code, _out, err = self.up()
        self.assertEqual(code, 4)
        self.assertIn("not on this machine", err)
        self.docker.image = True
        outside = self.root / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        (self.run_dir / "telegram").mkdir()
        (self.run_dir / "telegram/relay.refused.jsonl").symlink_to(outside)
        code, _out, _err = self.up()
        self.assertEqual(code, 5)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.docker.containers, {})

    def test_a_failed_start_removes_what_it_made(self):
        self.docker.fail.add("network connect")
        code, _out, err = self.up()
        self.assertEqual(code, 4)
        self.assertEqual((self.docker.containers, {n for n in self.docker.networks if "_tg_" in n}), ({}, set()))
        self.assertFalse((self.run_dir / "telegram/relay.json").exists())
        self.docker.fail.clear()
        self.docker.fail.add("docker run")
        self.assertEqual(self.up()[0], 4)
        self.assertEqual({n for n in self.docker.networks if "_tg_" in n}, set())

    # ---- the run's one test bot (final fix wave B1)

    def bind_file(self):
        return self.run_dir / "telegram/relay-bind/allowed-bot.json"

    def test_up_prepares_the_bind_folder_mounts_it_read_only_and_binds_nothing_without_a_token(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TG_TEST_BOT_TOKEN", None)
            code, _out, err = self.up("--service", "bot")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.run_dir / "telegram/relay-bind").is_dir())
        self.assertFalse(self.bind_file().exists(), "no token yet: the relay refuses every Bot API path")
        run = next(c for c in self.docker.calls if c[:2] == ["docker", "run"])
        self.assertIn("%s:/bind:ro" % (self.run_dir / "telegram/relay-bind"), run)
        self.assertIn("TG_RELAY_BOT_FILE=/bind/allowed-bot.json", run)
        self.assertEqual(json.loads(self.run_cmd("status", "--run", RUN)[1])["bot_allowed"], False)

    def test_up_binds_a_token_the_owner_already_supplied_and_record_mode_binds_nothing(self):
        token = fake_token()
        with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": token}):
            self.assertEqual(self.up()[0], 0)
            document = json.loads(self.bind_file().read_text())
            self.assertEqual((document["schema"], document["bot_id"]), ("deep-qa/tg-relay-bot@1", "111111"))
            self.assertEqual(stat_mode(self.bind_file()), 0o600)
            self.assertNotIn(token.partition(":")[2], self.bind_file().read_text(), "the file holds the id and the SHA-256, never the token")
            self.assertEqual(json.loads(self.run_cmd("status", "--run", RUN)[1])["bot_allowed"], True)
            self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)
            self.assertFalse(self.bind_file().exists(), "down removes the bot file")
            self.assertEqual(self.up("--mode", "record")[0], 0)
            self.assertFalse(self.bind_file().exists(), "a record relay forwards nothing: no bot file, no mount")
            run = [c for c in self.docker.calls if c[:2] == ["docker", "run"]][-1]
            self.assertNotIn("/bind:ro", " ".join(run))

    def test_allow_bot_writes_the_id_and_the_digest_only_and_refuses_what_is_not_a_token_or_a_foreign_variable(self):
        self.assertEqual(self.run_cmd("allow-bot", "--run", RUN)[0], 4)                               # no relay yet
        self.assertEqual(self.up("--mode", "record")[0], 0)
        self.assertEqual(self.run_cmd("allow-bot", "--run", RUN)[0], 4)                               # a record relay needs no bot
        self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)
        self.assertEqual(self.up()[0], 0)
        token = fake_token()
        other = fake_token("z")
        env = {"TG_TEST_BOT_TOKEN": token, "QA_OTHER_BOT": other, "GITHUB_TOKEN": other, "TG_TEST_SHORT": "123:abc"}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cmd("allow-bot", "--run", RUN)
            self.assertEqual(code, 0, err)
            self.assertIn("id 111111", out)
            self.assertNotIn(token.partition(":")[2], out + err + json.dumps(self.notes))                # a token is never printed or noted
            first = self.bind_file().read_text()
            self.assertEqual(stat_mode(self.bind_file()), 0o600)
            self.assertEqual(self.run_cmd("allow-bot", "--run", RUN, "--token-env", "QA_OTHER_BOT")[0], 0)
            self.assertNotEqual(self.bind_file().read_text(), first, "a second call replaces the first: a run has one test bot")
            for name in ("GITHUB_TOKEN", "PATH", "LD_PRELOAD", "bad name"):
                self.assertEqual(self.run_cmd("allow-bot", "--run", RUN, "--token-env", name)[0], 2, name)
            self.assertEqual(self.run_cmd("allow-bot", "--run", RUN, "--token-env", "TG_TEST_SHORT")[0], 2)      # not a bot token
            self.assertEqual(self.run_cmd("allow-bot", "--run", RUN, "--token-env", "TG_TEST_UNSET")[0], 4)
            self.assertEqual(self.run_cmd("allow-bot", "--run", RUN, "--clear")[0], 0)
            self.assertFalse(self.bind_file().exists())
        for call in self.docker.calls:
            self.assertNotIn(token.partition(":")[2], " ".join(call))

    def test_the_bot_file_is_never_written_through_a_link(self):
        self.assertEqual(self.up()[0], 0)
        outside = self.root / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        self.bind_file().symlink_to(outside)
        with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": fake_token()}):
            code, _out, _err = self.run_cmd("allow-bot", "--run", RUN)
        self.assertEqual(code, 2)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_up_passes_the_subnet_the_engine_reports_for_tg_in_and_stops_when_it_reports_none(self):        # closing round R2
        self.assertEqual(self.up()[0], 0)
        run = next(c for c in self.docker.calls if c[:2] == ["docker", "run"])
        self.assertEqual(run[run.index("--socks-subnet") + 1], "172.30.0.0/24")                         # the fake engine's subnet for every network
        self.assertLess([i for i, c in enumerate(self.docker.calls) if c[:3] == ["docker", "network", "inspect"] and c[-1] == TG_IN][0],
                        [i for i, c in enumerate(self.docker.calls) if c[:2] == ["docker", "run"]][0])      # read before the relay starts
        self.run_cmd("down", "--run", RUN)
        original = self.docker.__class__.__call__

        def no_ipam(docker, argv, **kw):
            code, out, err = original(docker, argv, **kw)
            if argv[:3] == ["docker", "network", "inspect"] and argv[-1] == TG_IN and code == 0:
                document = json.loads(out)
                document[0]["IPAM"] = {"Driver": "default", "Config": []}
                out = json.dumps(document)
            return code, out, err

        with mock.patch.object(self.docker.__class__, "__call__", no_ipam):
            code, _out, err = self.up()
        self.assertEqual(code, 4, err)
        self.assertIn("IPv4 subnets", err)
        self.assertEqual((self.docker.containers, {n for n in self.docker.networks if "_tg_" in n}), ({}, set()), "no relay was started, and the networks it made are removed")

    def test_a_failed_start_whose_undo_fails_says_so_and_exits_4(self):                              # final fix wave B7
        def refuse(*_args, **_kwargs):
            raise tg_relay.LedgerNoteError(5, "the guard refused the ledger note (exit 1)")

        with mock.patch.object(tg_relay, "ledger_note", refuse):
            self.docker.fail.add("docker rm")                                                          # the container cannot be removed
            code, _out, err = self.up()
            self.assertEqual(code, 4, err)                                                             # not the 5 of the ledger note: the leftover is what the human must act on
            self.assertIn("could not be undone", err)
            self.assertIn(RELAY, err)
            self.assertIn("first failure: the relay is not left running without a ledger note", err)
            self.assertIn(RELAY, self.docker.containers)                                               # it is still there, and the message said so
            self.docker.fail.clear()
            self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)                                 # the way out the message names
            self.docker.fail.add("network rm")                                                         # the container goes, a network cannot
            code, _out, err = self.up()
            self.assertEqual(code, 4, err)
            self.assertIn("could not be undone", err)
            self.assertIn(TG_IN, err)
            self.assertEqual(self.docker.containers, {})
            self.docker.fail.clear()
            self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)
            self.assertEqual({n for n in self.docker.networks if "_tg_" in n}, set())
        self.docker.fail.add("network connect")                                                        # an unwind that works keeps the first failure's own exit code and says nothing more
        code, _out, err = self.up()
        self.assertEqual(code, 4)
        self.assertNotIn("could not be undone", err)

    def test_up_refuses_a_network_that_is_not_this_runs_or_not_isolated_and_never_removes_it(self):
        self.docker.networks[TG_IN] = {"labels": {"deep-qa.run": OTHER_RUN}, "internal": True, "driver": "bridge", "isolated": True}
        self.docker.members[TG_IN] = {}
        code, _out, err = self.up()
        self.assertEqual(code, 4, err)
        self.assertIn("not this run's", err)
        self.assertEqual(self.docker.networks[TG_IN]["labels"]["deep-qa.run"], OTHER_RUN, "a network that is not this run's is never removed")
        self.assertEqual(self.docker.containers, {})
        self.docker.networks[TG_IN] = {"labels": {"deep-qa.run": RUN}, "internal": True, "driver": "bridge", "isolated": False}      # an engine that ignores the isolation options
        code, _out, err = self.up()
        self.assertEqual(code, 4, err)
        self.assertIn("gateway", err)
        self.assertEqual(self.docker.containers, {})

    def test_attach_refuses_a_name_taken_a_network_that_is_not_internal_and_a_relay_that_is_down(self):
        self.assertEqual(self.run_cmd("attach", "--run", RUN)[0], 4)                                  # no relay yet
        self.assertEqual(self.up()[0], 0)
        project = "qa-%s_default" % RUN
        self.docker.add_service("qa-%s-tgrelay-shadow" % RUN, project, aliases=("tgrelay",))
        code, _out, err = self.run_cmd("attach", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn("already answers to tgrelay", err)
        self.assertNotIn(project, self.docker.containers[RELAY]["networks"])
        self.docker.containers.pop("qa-%s-tgrelay-shadow" % RUN)
        self.docker.members[project].clear()
        self.docker.networks[project]["internal"] = False
        self.assertEqual(self.run_cmd("attach", "--run", RUN)[0], 4)
        self.docker.networks[project]["internal"] = True
        self.docker.networks[project]["labels"] = {"com.docker.compose.project": "qa-" + RUN, "deep-qa.run": OTHER_RUN}      # Compose's own label is enough, as for a publisher
        self.assertEqual(self.run_cmd("attach", "--run", RUN)[0], 0)
        self.docker.containers[RELAY]["running"] = False
        self.assertEqual(self.run_cmd("attach", "--run", RUN)[0], 4)

    def test_attach_skips_the_runs_own_routes_and_finds_no_project_network(self):
        docker = FakeDocker(project_networks=())
        for suffix in ("qa_scan", "publish", "egress_in", "egress_out", "mobsf"):
            name = "qa-%s_%s" % (RUN, suffix)
            docker.networks[name] = {"labels": {"com.docker.compose.project": "qa-" + RUN, "deep-qa.run": RUN}, "internal": True, "driver": "bridge", "isolated": True}
            docker.members[name] = {}
        with mock.patch.object(tg_relay, "RUNNER", docker):
            self.assertEqual(self.up()[0], 0)
            code, _out, err = self.run_cmd("attach", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn("no network", err)
        self.assertEqual(sorted(docker.containers[RELAY]["networks"]), [TG_IN, TG_OUT])

    def test_down_removes_the_relay_and_both_networks_by_label(self):
        self.assertEqual(self.up("--service", "bot")[0], 0)
        self.run_cmd("attach", "--run", RUN)
        foreign = "qa-%s_tg_in" % OTHER_RUN
        self.docker.networks[foreign] = {"labels": {"deep-qa.run": OTHER_RUN}, "internal": True, "driver": "bridge", "isolated": True}
        self.docker.members[foreign] = {}
        self.docker.containers["qa-%s-tgrelay" % OTHER_RUN] = {"id": "f" * 12, "labels": {"deep-qa.run": OTHER_RUN}, "running": True, "networks": {}}
        code, out, err = self.run_cmd("down", "--run", RUN)
        self.assertEqual(code, 0, err)
        self.assertNotIn(RELAY, self.docker.containers)
        self.assertEqual({n for n in self.docker.networks if n.endswith(("_tg_in", "_tg_out"))}, {foreign})        # another run's objects stay
        self.assertIn("qa-%s-tgrelay" % OTHER_RUN, self.docker.containers)
        self.assertFalse((self.run_dir / "telegram/relay.json").exists())
        self.assertFalse((self.run_dir / "telegram/relay.override.yml").exists())
        removed = [c for c in self.docker.calls if c[:2] in (["docker", "rm"], ["docker", "network"]) and c[2:3] in (["-f"], ["rm"])]
        self.assertTrue(all(c[-1] in (RELAY, TG_IN, TG_OUT) for c in removed), removed)
        self.assertFalse(any("prune" in " ".join(c) for c in self.docker.calls), "nothing is pruned")
        stop = next(c for c in self.docker.calls if c[:2] == ["docker", "stop"])
        self.assertLess(self.docker.calls.index(stop), self.docker.calls.index(["docker", "rm", "-f", RELAY]))
        self.assertEqual(self.notes[-1], {"telegram_relay": "down"})
        self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)                                    # down is idempotent

    def test_down_keeps_the_state_until_the_objects_are_confirmed_gone(self):
        self.assertEqual(self.up("--service", "bot")[0], 0)
        user = "qa-%s-tguser" % RUN
        self.docker.containers[user] = {"id": "e" * 12, "labels": {"deep-qa.run": RUN}, "running": True, "networks": {TG_IN: []}}
        self.docker.members[TG_IN]["e" * 12] = {"Name": user}
        code, _out, err = self.run_cmd("down", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn(TG_IN, err)
        self.assertTrue((self.run_dir / "telegram/relay.json").is_file(), "the state stays while a network is still there")
        self.assertTrue((self.run_dir / "telegram/relay.override.yml").is_file())
        self.docker.containers.pop(user)
        self.docker.members[TG_IN].pop("e" * 12)
        self.assertEqual(self.run_cmd("down", "--run", RUN)[0], 0)
        self.assertFalse((self.run_dir / "telegram/relay.json").exists())
        # a container that cannot be removed keeps the state too
        self.assertEqual(self.up()[0], 0)
        self.docker.fail.add("rm -f " + RELAY)
        code, _out, err = self.run_cmd("down", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn(RELAY, err)
        self.assertTrue((self.run_dir / "telegram/relay.json").is_file())
        self.assertIn(TG_IN, self.docker.networks, "the networks stay while the container does")

    def test_a_container_that_is_not_this_runs_is_left_in_place(self):
        self.docker.containers[RELAY] = {"id": "a" * 12, "labels": {"deep-qa.run": OTHER_RUN}, "running": True, "networks": {}}
        code, _out, err = self.run_cmd("down", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn("label", err)
        self.assertIn(RELAY, self.docker.containers)

    def test_dry_run_prints_the_commands_and_changes_nothing(self):
        code, out, err = self.up("--dry-run", "--service", "bot")
        self.assertEqual(code, 0, err)
        lines = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([line[:3] for line in lines], [["docker", "network", "create"], ["docker", "network", "create"], ["docker", "run", "--rm"], ["docker", "network", "connect"]])
        self.assertEqual(self.docker.calls, [])
        self.assertFalse((self.run_dir / "telegram").exists())

    def test_the_bot_token_is_in_no_argument_the_wrapper_builds(self):
        token = fake_token()
        self.assertEqual(self.up("--service", "bot")[0], 0)
        self.run_cmd("attach", "--run", RUN)
        self.run_cmd("status", "--run", RUN)
        self.run_cmd("down", "--run", RUN)
        everything = json.dumps(self.docker.calls) + json.dumps(self.notes)
        self.assertNotIn(token.split(":")[1], everything)
        self.assertFalse(re.search(r"\d{6,12}:[A-Za-z0-9_-]{20,}", everything), "no argument or note has the shape of a bot token")
        for call in self.docker.calls:
            if call[:2] == ["docker", "run"]:                                                          # the relay is told the PATH of its bot file, never a token
                self.assertEqual([call[i + 1] for i, w in enumerate(call) if w == "-e"], ["DO_NOT_TRACK=1", "TG_RELAY_BOT_FILE=/bind/allowed-bot.json"])

    def test_an_unknown_run_and_a_bad_run_id_are_usage_errors(self):
        self.assertEqual(self.run_cmd("up", "--run", "20261214-120000-ffff")[0], 2)
        self.assertEqual(self.run_cmd("status", "--run", "x")[0], 2)

    def test_a_damaged_state_file_is_exit_5(self):
        (self.run_dir / "telegram").mkdir()
        (self.run_dir / "telegram/relay.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_cmd("status", "--run", RUN)[0], 5)
        (self.run_dir / "telegram/relay.json").write_text(json.dumps({"schema": "other"}), encoding="utf-8")
        self.assertEqual(self.run_cmd("attach", "--run", RUN)[0], 5)


class Documents(unittest.TestCase):
    def test_the_reference_names_the_real_commands_and_they_parse(self):
        import test_docs
        lines = [line for where, _n, line in test_docs.documented_commands() if "tg_relay.py" in line]
        self.assertGreaterEqual(len(lines), 4)
        for line in lines:
            self.assertTrue(test_docs.parses(line), line)
        def subcommand(line):                                        # the first word that is not the global `--root VALUE`
            words = test_docs.parse_arguments(line)[1]
            return words[2] if words[:1] == ["--root"] else words[0]
        self.assertEqual({subcommand(line) for line in lines}, {"up", "allow-bot", "attach", "status", "down"})
        text = (TELEGRAM / "references/telegram-network.md").read_text(encoding="utf-8")
        for needle in ("HTTP_PORT", "SOCKS_PORT", "recorded.jsonl", "relay.refused.jsonl", "hostile input", "tgrelay", "qa-<run>_tg_in", "qa-<run>_tg_out", "UNVERIFIED"):
            self.assertIn(needle, text)

    def test_the_documented_lines_keep_no_table_name_as_an_argument(self):
        text = (TELEGRAM / "references/telegram-network.md").read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if "tg_relay.py" in line and line.startswith("python3")]
        self.assertGreaterEqual(len(lines), 4)
        import shlex
        for line in lines:
            self.assertFalse({"inspector", "conformance", "tmux", "tui-test", "mcp-proxy", "bats"} & set(shlex.split(line)))


class SandboxKeepsTheRelay(unittest.TestCase):
    """`sandbox.py` does not take the relay with a scanner's clean-up, takes it with `down`, and frees the project networks of it on a reset."""

    def test_a_scanner_cleanup_and_status_do_not_list_the_relay(self):
        rows = [{"Names": RELAY, "ID": "a" * 12, "Labels": "deep-qa.run=%s,deep-qa.tool=tg-relay" % RUN}, {"Names": "qa-%s-scan" % RUN, "ID": "b" * 12, "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}]
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            return 0, "\n".join(json.dumps(row) for row in rows), ""

        found = sandbox.tool_containers(Path("."), RUN, runner)
        self.assertEqual([row["Names"] for row in found], ["qa-%s-scan" % RUN])

    def test_reset_takes_the_relay_off_the_project_networks_and_down_removes_it(self):
        warned = mock.patch.object(sandbox, "_warn", lambda _text: None)
        warned.start()
        self.addCleanup(warned.stop)
        docker = FakeDocker()
        docker.containers[RELAY] = {"id": "a" * 12, "labels": {"deep-qa.run": RUN}, "running": True,
                                    "networks": {TG_IN: ["tgrelay"], TG_OUT: ["tgrelay"], "qa-%s_default" % RUN: ["tgrelay"]}}
        for network in docker.containers[RELAY]["networks"]:
            docker.networks.setdefault(network, {"labels": {"deep-qa.run": RUN}, "internal": True, "driver": "bridge", "isolated": True})
            docker.members.setdefault(network, {})
            docker.members[network]["a" * 12] = {"Name": RELAY}
        with mock.patch.object(sandbox, "_run", lambda root, argv, timeout=120.0: docker(argv)):
            sandbox._detach_relay(Path("."), RUN)
        self.assertEqual(sorted(docker.containers[RELAY]["networks"]), [TG_IN, TG_OUT])
        docker.containers[RELAY]["labels"] = {"deep-qa.run": OTHER_RUN}
        docker.containers[RELAY]["networks"]["qa-%s_default" % RUN] = []
        with mock.patch.object(sandbox, "_run", lambda root, argv, timeout=120.0: docker(argv)):
            sandbox._detach_relay(Path("."), RUN)
            sandbox._remove_relay(Path("."), RUN)
        self.assertIn("qa-%s_default" % RUN, docker.containers[RELAY]["networks"], "another run's relay is not touched")
        self.assertIn(RELAY, docker.containers)
        docker.containers[RELAY]["labels"] = {"deep-qa.run": RUN}
        with mock.patch.object(sandbox, "_run", lambda root, argv, timeout=120.0: docker(argv)):
            sandbox._remove_relay(Path("."), RUN)
        self.assertNotIn(RELAY, docker.containers)


if __name__ == "__main__":
    unittest.main()
