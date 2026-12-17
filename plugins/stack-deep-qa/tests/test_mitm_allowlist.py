"""Plan 4 task 13: `assets/mitm/allowlist.py`, the mitmproxy addon that kills a connection to anything the scope does not name.

mitmproxy is not installed for these tests: a stand-in module (`ctx`, and flows that record `kill()`) is put in `sys.modules` while the addon is loaded, and the hooks are
called with flows of the same shape mitmproxy gives them. Hosts are demo hosts (`*.example.test`) and RFC 5737 addresses.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
import os
import sys
import types
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)

ADDON = PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py"
SCHEMA = "deep-qa/proxy-allowlist@1"
logging.getLogger("deep-qa.allowlist").addHandler(logging.NullHandler())       # the tests read the log with assertLogs; nothing prints to stderr
ALLOW = [["api.shop.example.test", 443], ["auth.shop.example.test", 8443], ["cdn.example.test", 443], ["203.0.113.20", 8080]]


class Flow:
    """The part of an `HTTPFlow` the addon reads, and a `kill()` that says it was called."""

    def __init__(self, host, port):
        self.request = types.SimpleNamespace(host=host, port=port)
        self.killed = False

    def kill(self):
        self.killed = True


class Server:
    def __init__(self, address):
        self.address, self.error = address, None


def load_addon(options):
    """The addon module, loaded with a stand-in for mitmproxy whose `ctx.options` is `options`."""
    fake = types.ModuleType("mitmproxy")
    fake.ctx = types.SimpleNamespace(options=types.SimpleNamespace(**options))
    with mock.patch.dict(sys.modules, {"mitmproxy": fake}):
        spec = importlib.util.spec_from_file_location("deep_qa_allowlist_under_test", str(ADDON))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class Pure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_addon({"allowlist_file": ""})
        cls.allowed = staticmethod(cls.module.allowed)
        cls.pairs = [(h, p) for h, p in ALLOW]

    def test_a_pair_passes_only_when_both_halves_are_listed(self):
        self.assertTrue(self.allowed("api.shop.example.test", 443, self.pairs))
        self.assertFalse(self.allowed("api.shop.example.test", 80, self.pairs))             # the host is listed, this port is not
        self.assertFalse(self.allowed("api.shop.example.test", 8443, self.pairs))           # the port of another listed host
        self.assertFalse(self.allowed("shop.example.test", 443, self.pairs))                # a parent of a listed name
        self.assertFalse(self.allowed("evil.api.shop.example.test", 443, self.pairs))       # a child of one: nothing matches a pattern
        self.assertFalse(self.allowed("example.test", 443, self.pairs))
        self.assertFalse(self.allowed("api.shop.example.test.evil.example", 443, self.pairs))

    def test_a_name_is_compared_as_written_not_resolved(self):
        self.assertTrue(self.allowed("API.Shop.Example.Test", 443, self.pairs))
        self.assertTrue(self.allowed("api.shop.example.test.", 443, self.pairs))            # a trailing dot is the same name
        self.assertFalse(self.allowed("api.shop.example.test\x00.evil.example", 443, self.pairs))
        self.assertFalse(self.allowed("api.shop.example.test ", 80, self.pairs))
        self.assertFalse(self.allowed("api.shop.example.test@evil.example", 443, self.pairs))

    def test_an_ip_literal_passes_only_when_it_is_listed(self):
        self.assertTrue(self.allowed("203.0.113.20", 8080, self.pairs))
        self.assertFalse(self.allowed("203.0.113.20", 443, self.pairs))                     # the listed address on another port
        self.assertFalse(self.allowed("203.0.113.21", 8080, self.pairs))
        self.assertFalse(self.allowed("127.0.0.1", 443, self.pairs))
        self.assertFalse(self.allowed("::1", 443, self.pairs))
        self.assertFalse(self.allowed("198.51.100.7", 443, [("api.shop.example.test", 443)]))     # a listed name never lets its address through: nothing is resolved
        self.assertFalse(self.allowed("api.shop.example.test", 443, [("198.51.100.7", 443)]))     # and a listed address never lets a name through
        for spelling in ("2130706433", "0x7f.1", "0177.0.0.1", "127.1"):                    # the other spellings of the loopback address
            self.assertFalse(self.allowed(spelling, 443, self.pairs), spelling)
            self.assertFalse(self.allowed(spelling, 443, [("127.0.0.1", 443)]), spelling)   # only the dotted quad is the address

    def test_an_ipv6_literal_is_compared_in_its_canonical_form(self):
        listed = [("2001:db8::1", 443)]
        self.assertTrue(self.allowed("2001:db8::1", 443, listed))
        self.assertTrue(self.allowed("[2001:0DB8:0:0:0:0:0:1]", 443, listed))
        self.assertFalse(self.allowed("2001:db8::2", 443, listed))

    def test_odd_input_is_refused_never_raised(self):
        for host, port in (("", 443), (None, 443), (b"api.shop.example.test", 443), ("api.shop.example.test", "443"), ("api.shop.example.test", True),
                           ("api.shop.example.test", 0), ("api.shop.example.test", 65536), ("api.shop.example.test", None), ("api.shop.example.test", 443.0)):
            self.assertFalse(self.allowed(host, port, self.pairs), (host, port))
        self.assertFalse(self.allowed("api.shop.example.test", 443, []))
        self.assertFalse(self.allowed("api.shop.example.test", 443, [None, ("api.shop.example.test",), 7, ("api.shop.example.test", "443"), (443, "api.shop.example.test")]))


class Hooks(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.path = self.root / "allow.json"
        self.path.write_text(json.dumps({"schema": SCHEMA, "allow": ALLOW}), encoding="utf-8")

    def addon(self, path=None):
        module = load_addon({"allowlist_file": str(self.path if path is None else path)})
        return module, module.Allowlist()

    def test_allowlist_addon_kills_unlisted_hosts(self):                    # Review Focus 2: host:port pairs, IP literals, a CONNECT to an unlisted pair
        module, addon = self.addon()
        for host, port, listed in (("api.shop.example.test", 443, True), ("auth.shop.example.test", 8443, True), ("cdn.example.test", 443, True),
                                   ("api.shop.example.test", 8443, False),               # a CONNECT to a listed host on an unlisted port
                                   ("tracker.example.test", 443, False), ("203.0.113.20", 8080, True), ("203.0.113.20", 443, False),
                                   ("203.0.113.99", 443, False), ("127.0.0.1", 443, False), ("10.0.2.2", 8080, False), ("[::1]", 443, False)):
            for hook in ("http_connect", "request"):
                flow = Flow(host, port)
                getattr(addon, hook)(flow)
                self.assertEqual(flow.killed, not listed, (hook, host, port))
            data = types.SimpleNamespace(server=Server((host, port)))
            addon.server_connect(data)
            self.assertEqual(data.server.error is not None, not listed, ("server_connect", host, port))
            if not listed:
                self.assertEqual(data.server.error, module.REFUSAL)

    def test_a_server_that_has_no_address_is_refused(self):
        _module, addon = self.addon()
        for address in (None, "api.shop.example.test:443", ("api.shop.example.test",), ()):
            data = types.SimpleNamespace(server=Server(address))
            addon.server_connect(data)
            self.assertIsNotNone(data.server.error, address)

    def test_a_missing_or_damaged_file_allows_nothing(self):
        bad = {"missing": self.root / "none.json", "empty": "", "not json": b"{", "wrong schema": json.dumps({"schema": "other", "allow": ALLOW}),
               "no list": json.dumps({"schema": SCHEMA}), "a bad entry": json.dumps({"schema": SCHEMA, "allow": [["api.shop.example.test", 443], ["x"]]}),
               "a string port": json.dumps({"schema": SCHEMA, "allow": [["api.shop.example.test", "443"]]}),
               "a bool port": json.dumps({"schema": SCHEMA, "allow": [["api.shop.example.test", True]]}),
               "too many": json.dumps({"schema": SCHEMA, "allow": [["h%d.example.test" % n, 443] for n in range(1001)]}),
               "too large": json.dumps({"schema": SCHEMA, "allow": [], "pad": "x" * (260 * 1024)})}
        for name, content in bad.items():
            path = content if isinstance(content, os.PathLike) else self.root / (name.replace(" ", "-") + ".json")
            if not isinstance(content, os.PathLike):
                (path.write_bytes if isinstance(content, bytes) else path.write_text)(content)
            _module, addon = self.addon(path)
            flow = Flow("api.shop.example.test", 443)
            addon.http_connect(flow)
            self.assertTrue(flow.killed, name)
        _module, addon = self.addon("")                                                   # no option at all
        flow = Flow("api.shop.example.test", 443)
        addon.request(flow)
        self.assertTrue(flow.killed)

    def test_the_option_is_registered_and_a_refusal_is_logged_once_per_pair(self):
        module, addon = self.addon()
        added = []
        addon.load(types.SimpleNamespace(add_option=lambda *a, **k: added.append(a)))
        self.assertEqual([a[0] for a in added], ["allowlist_file"])
        with self.assertLogs("deep-qa.allowlist", level=logging.WARNING) as logged:
            for _ in range(3):
                addon.http_connect(Flow("tracker.example.test", 443))
            addon.http_connect(Flow("tracker.example.test", 8443))
        lines = [r.getMessage() for r in logged.records]
        self.assertEqual(lines, ["%s tracker.example.test:443" % module.BLOCKED_MARK, "%s tracker.example.test:8443" % module.BLOCKED_MARK])
        self.assertEqual(len(module.addons), 1)

    def test_the_log_is_bounded(self):
        module, addon = self.addon()
        with self.assertLogs("deep-qa.allowlist", level=logging.WARNING) as logged:
            for n in range(module.MAX_LOGGED + 20):
                addon.http_connect(Flow("h%d.example.test" % n, 443))
        self.assertEqual(len(logged.records), module.MAX_LOGGED)


class Imports(unittest.TestCase):
    def test_the_addon_imports_mitmproxy_and_the_standard_library_only(self):
        tree = ast.parse(ADDON.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        stdlib = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else {"__future__", "ipaddress", "json", "logging", "typing"}
        self.assertEqual(sorted(n for n in names if n not in stdlib), ["mitmproxy"])
        self.assertIn("mitmproxy", names)


if __name__ == "__main__":
    unittest.main()
