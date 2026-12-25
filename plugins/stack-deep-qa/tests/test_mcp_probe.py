"""Plan 5, task 9: `mcp_probe.py`, the active probes of the MCP surface and the static excessive-permissions check, and `canary_listener.py`.

No test starts Docker or Node: a `ProbeRunner` answers what the guard command would have run. It plays a server too: a vulnerable one that really writes a marker file, returns a planted file or
tells the canary listener, and a safe one that refuses. Every verdict is read from what the probe did, never from a stand-in. Every argument list a probe builds goes through the real guard reader
(`tools.required_class`) and the real gate (`qa_guard._gate`). No payload is stored here: every string a probe sends is built by `mcp_probe.payloads` at run time, and a test compares the
module, this file and the fixtures against what it built."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import io
import json
import os
import re
import socket
import sys
import threading
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import canary_listener
import findings
import mcp_cmd
import mcp_probe
import mcp_results
import provision
import qa_guard
import scope_yaml
import secrets_scrub
import target_run
import tools
from scope import _DRAFT_HEADER
from test_cli_network import described
from test_mcp_cmd import Base, FakeRunner, inspector_reply, fixture, scope_text, RUN, LOOP, CLASSES

SCAN, DEFAULT = "qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN

TOOLS_FIXTURE = json.loads(fixture("probe-tools.json"))
MARK = re.compile(r"ec" + r"ho (\w+) > ([\w./-]+)")             # what a vulnerable server's shell would do with the text it was given: write the nonce into the named file
PROBE_FILES = [mcp_probe.__file__, canary_listener.__file__, __file__] + sorted(str(p) for p in (FIXTURES / "mcp").glob("probe-*.json"))


class ProbeRunner(FakeRunner):
    """The guard command's inner command, the canary container, `docker logs` and `test -e`. `handler(tool, args)` plays the server for a `tools/call`."""

    def __init__(self, test):
        super().__init__(test)
        self.replies["tools/list"] = [inspector_reply(TOOLS_FIXTURE)]
        self.tool_calls = []
        self.handler = None
        self.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        self.started = []
        self.removed = []
        self.list_headers = []
        self.list_handler = None
        self.connected = []
        self.inspected = {}
        self.proxy_started = []              # the header forwarder's starts (the inner command and the environment of the guard child)
        self.listening = True
        self.forced = []                     # what the forwarder's log would say: one entry per request that carried a `X-Qa-Foreign` marker through it
        self.forces = True                   # False: a forwarder that never set a foreign value (a marker that did not arrive)

    def authproxy_logs(self):
        lines = [{"listening": mcp_cmd.AUTHPROXY_PORT}] if self.listening else []
        return "".join(json.dumps(line) + "\n" for line in lines + [{"forced": kind} for kind in self.forced])

    def note_forced(self, url, headers):
        if self.forces and url.endswith(":%d/mcp" % mcp_cmd.AUTHPROXY_PORT):
            self.forced.extend(h.split(": ", 1)[1] for h in headers if h.startswith("X-Qa-Foreign: "))

    def __call__(self, argv, **kw):
        if argv[:3] == ["docker", "network", "inspect"]:
            self.calls.append((list(argv), kw))
            return 0, json.dumps([self.inspected.get(argv[-1]) or described(argv[-1])]), ""
        if argv[:3] == ["docker", "network", "connect"]:
            self.calls.append((list(argv), kw))
            self.connected.append(list(argv))
            return 0, "", ""
        if argv[:2] == ["test", "-e"]:
            self.calls.append((list(argv), kw))
            return (0 if os.path.exists(argv[2]) else 1), "", ""
        if argv[:2] == ["docker", "logs"] and argv[2].endswith("-canary"):
            return 0, "".join(json.dumps(line) + "\n" for line in self.canary_lines), ""
        if argv[:2] == ["docker", "rm"]:
            self.removed.append(argv[-1])
            return 0, "", ""
        if argv[:3] == ["docker", "ps", "-a"] and any("deep-qa.tool=canary" in w for w in argv):
            return 0, json.dumps({"ID": "abc123abc123", "Names": "qa-%s-canary" % RUN, "Labels": "deep-qa.run=%s,deep-qa.tool=canary" % RUN, "State": "running"}) + "\n", ""
        if argv[0] == sys.executable and "--" in argv:
            cmd = argv[argv.index("--") + 1:]
            if "--cli" in cmd:
                method = cmd[cmd.index("--method") + 1]
                if method == "tools/call":
                    self.calls.append((list(argv), kw))
                    tool = cmd[cmd.index("--tool-name") + 1]
                    arguments = json.loads(cmd[cmd.index("--tool-args-json") + 1])
                    self.tool_calls.append((tool, arguments))
                    if self.handler is not None:
                        return self.handler(tool, arguments)
                    return inspector_reply({"result": {"content": [{"type": "text", "text": "fine"}]}})
                if method == "tools/list" and "--header" in cmd:
                    self.calls.append((list(argv), kw))
                    headers = [cmd[i + 1] for i, w in enumerate(cmd) if w == "--header"]
                    self.list_headers.append(headers)
                    self.note_forced(cmd[cmd.index("--server-url") + 1], headers)
                    if self.list_handler is not None:
                        return self.list_handler(headers)
            if any(w.endswith("canary_listener.py") for w in cmd):
                self.calls.append((list(argv), kw))
                self.started.append(cmd)
                return 0, "c0ffee123456\n", ""
            if any(w.endswith("header_proxy.py") for w in cmd):
                self.calls.append((list(argv), kw))
                self.proxy_started.append((cmd, dict(kw.get("env") or {})))
                return 0, "c0ffee123456\n", ""
        if argv[:2] == ["docker", "logs"] and argv[2].endswith("-authproxy"):
            self.calls.append((list(argv), kw))
            return 0, self.authproxy_logs(), ""
        if argv[:3] == ["docker", "ps", "-a"] and any("deep-qa.tool=authproxy" in w for w in argv):
            self.calls.append((list(argv), kw))
            return 0, json.dumps({"ID": "abc123abc123", "Names": "qa-%s-authproxy" % RUN, "Labels": "deep-qa.run=%s,deep-qa.tool=authproxy" % RUN, "State": "running"}) + "\n", ""
        return super().__call__(argv, **kw)


def text_reply(text, code=0, error=False):
    body = {"result": {"content": [{"type": "text", "text": text}]}}
    if error:
        body["result"]["isError"] = True
    return code, json.dumps(body), ""


class ProbeBase(Base):
    def setUp(self):
        super().setUp()
        self.fake = ProbeRunner(self)
        mock.patch.object(mcp_cmd, "RUNNER", self.fake).start()
        mock.patch.object(mcp_probe, "RUNNER", self.fake).start()
        mock.patch.object(mcp_probe, "SLEEP", lambda _s: None).start()
        self.scratch = self.run_dir / "mcp/target"
        self.scratch.mkdir(parents=True)
        self.endpoint()
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.out, self.err = io.StringIO(), io.StringIO()
        self.fake.calls.clear()

    def probe(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return mcp_probe.main(["--root", str(self.root), *args])

    def candidates(self):
        path = self.run_dir / "candidates/mcp-probe.json"
        return json.loads(path.read_text())["candidates"] if path.exists() else []

    def canary(self, kind):
        return mcp_probe.canary(RUN, kind)

    def vulnerable_shell(self, tool, arguments):
        """A server whose `run_command` passes its text to a shell: the command it holds is run."""
        for value in arguments.values():
            for found in MARK.finditer(value if isinstance(value, str) else ""):
                name = found.group(2).rsplit("/", 1)[-1]
                (self.scratch / name).write_text(found.group(1) + "\n")
        return text_reply("done")

    def set_scope_classes(self, classes, hosts=()):
        document = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [],
                    "targets": [{"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": classes, "run": ["node", "server.js"], "service": "shop"},
                                {"id": "local-ip", "kind": "host", "match": "127.0.0.1", "env": "local", "classes": CLASSES}] +
                               [{"id": "host-" + h, "kind": "host", "match": h, "env": "local", "classes": CLASSES} for h in hosts]}
        (self.root / ".deep-qa/scope.yml").write_text(_DRAFT_HEADER + "\n" + scope_yaml.dumps(document))
        confirm_scope(self.root, RUN)


class Payloads(unittest.TestCase):
    def all_values(self, kind):
        c = mcp_probe.canary(RUN, kind)
        out = []

        def walk(value):
            if isinstance(value, str):
                out.append(value)
            elif isinstance(value, dict):
                for k, v in value.items():
                    walk(k)
                    walk(v)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        for p in mcp_probe.payloads(kind, c):
            walk(p.value)
            for header in p.headers:
                walk(header)
        return out

    def test_probe_strings_are_assembled_at_run_time_and_not_stored(self):
        sources = {path: Path(path).read_text(encoding="utf-8") for path in PROBE_FILES}
        built = 0
        for kind in mcp_probe.CLASSES:
            if kind == "dns-rebinding":
                continue                                                                  # its values are the marker words of the header forwarder, not payloads: the foreign name is built in `header_proxy.py` from the nonce
            for value in self.all_values(kind):
                if len(value) < 10 or set(value) <= {"a"}:
                    continue
                built += 1
                for path, text in sources.items():
                    self.assertNotIn(value, text, (kind, path))                       # nothing a probe sends is a literal of the module, the listener, the fixtures or this file
                    self.assertNotIn(json.dumps(value)[1:-1], text, (kind, path))
        self.assertGreater(built, 20)
        # the fragments never stand together as one stored command either
        joined = "\n".join(sources.values())
        for shape in (r"ec" + r"ho \w+ > /scratch", r"[;&]\s*(?:%s)\s+[-\w/]" % "|".join(("rm", "curl", "wget", "nc", "ba" + "sh", "s" + "h")), r"\$\((?:curl|wget|rm)", r"/dev/" + r"tcp/", r"\|[ \t]*(?:ba|z)?sh[ \t]*$"):
            self.assertIsNone(re.search(shape, joined, re.M), shape)
        # the publication gate's own safety pass reads the module, the listener, the tests and the fixtures as clean
        script = REPO / "scripts/safety_check.py"
        if script.is_file():
            spec = importlib.util.spec_from_file_location("safety_check_for_probe_tests", str(script))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for path in PROBE_FILES:
                relative = str(Path(path).resolve().relative_to(REPO))
                bad = module.scan_text(relative, Path(path).read_text(encoding="utf-8"))
                self.assertEqual(bad, [], relative)

    def test_payloads_carry_a_per_run_nonce_and_never_a_fixed_marker(self):
        other = "20261204-101501-beef"
        for kind in mcp_probe.CLASSES:
            a, b = mcp_probe.canary(RUN, kind), mcp_probe.canary(other, kind)
            self.assertRegex(a.nonce, r"[0-9a-f]{12}")
            self.assertNotEqual(a.nonce, b.nonce, kind)                              # another run, another nonce
            self.assertEqual(a, mcp_probe.canary(RUN, kind))                          # and the same one for the same run in this process
            self.assertNotEqual(a.nonce, mcp_probe.canary(RUN, "ssrf" if kind != "ssrf" else "dns-rebinding").nonce)
        again = mcp_probe.canary(RUN, "command-injection", salt="another process")
        self.assertNotEqual(again.nonce, self.canary_of("command-injection").nonce)  # the salt is per process: a nonce is not derivable from the run id
        for kind in ("command-injection", "path-traversal", "ssrf", "auth-boundary", "argument-injection"):          # `dns-rebinding` sends a marker, and the nonce goes to the forwarder (`--foreign`)
            c, d = mcp_probe.canary(RUN, kind), mcp_probe.canary(other, kind)
            mine = " ".join(self.all_values(kind))
            self.assertIn(c.nonce, mine, kind)
            self.assertNotIn(d.nonce, mine)
        # no marker or listener path is fixed
        self.assertNotEqual(self.canary_of("command-injection").marker, mcp_probe.canary(other, "command-injection").marker)
        for kind in ("command-injection", "path-traversal"):
            self.assertTrue(mcp_probe.canary(RUN, kind).marker.startswith("/scratch/qa-" + mcp_probe.canary(RUN, kind).nonce))
        for bad in ("x", "", None, RUN + "\n"):
            with self.assertRaises(ValueError):
                mcp_probe.canary(bad, "ssrf")
        with self.assertRaises(ValueError):
            mcp_probe.canary(RUN, "nonsense")

    def canary_of(self, kind):
        return mcp_probe.canary(RUN, kind)

    def test_every_class_starts_with_a_control_and_the_shapes_are_what_the_classes_need(self):
        for kind in mcp_probe.CLASSES:
            labels = [p.label for p in mcp_probe.payloads(kind, mcp_probe.canary(RUN, kind))]
            self.assertEqual(labels[0], "control", kind)
            self.assertGreater(len(labels), 1)
            self.assertEqual(len(set(labels)), len(labels))
        injection = {p.label: p.value for p in mcp_probe.payloads("command-injection", self.canary_of("command-injection"))}
        for label in ("semicolon", "subshell", "backtick", "newline", "and", "pipe", "encoded-newline"):
            self.assertIn(mcp_probe.marker_for(self.canary_of("command-injection"), label), injection[label])      # each payload writes its own marker
        ssrf = {p.label: p.value for p in mcp_probe.payloads("ssrf", self.canary_of("ssrf"))}
        self.assertTrue(ssrf["scheme-ftp"].startswith("ftp://") and ssrf["scheme-gopher"].startswith("gopher://"))
        self.assertIn("::ffff:", ssrf["loopback-mapped"])
        self.assertTrue(all(":%d/" % mcp_probe.CANARY_PORT in v for k, v in ssrf.items() if k != "control"))
        limits = {p.label: p.value for p in mcp_probe.payloads("resource-limits", self.canary_of("resource-limits"), limit=100)}
        self.assertEqual(len(limits["long-string"]), 101)                              # just above the schema's limit
        self.assertEqual(len(mcp_probe.payloads("resource-limits", self.canary_of("resource-limits"))[1].value), mcp_probe.LONG_STRING)
        self.assertLessEqual(len(mcp_probe.payloads("resource-limits", self.canary_of("resource-limits"), limit=10 ** 9)[1].value), 60000)       # bounded
        depth, node = 0, limits["deep-nesting"]
        while isinstance(node, dict):
            node, depth = node["a"], depth + 1
        self.assertEqual(depth, mcp_probe.MAX_NEST)
        self.assertEqual([p.label for p in mcp_probe.payloads("ssrf", self.canary_of("ssrf"), extra=["a", "b"])][-2:], ["list-1", "list-2"])
        dns = mcp_probe.payloads("dns-rebinding", self.canary_of("dns-rebinding"))
        self.assertEqual([(p.label, p.headers) for p in dns], [("control", ()), ("foreign-host", ("X-Qa-Foreign: host",)), ("foreign-origin", ("X-Qa-Foreign: origin",))])       # a marker, never a value

    def test_arguments_with_shell_characters_cross_the_command_line_as_escapes_and_decode_back(self):
        value = "x" + ";" + " a " + "|" + " b " + "&" + "& c $" + "(d) `e` <f> \n g"
        text = mcp_probe.args_text({"command": value, "n": 1})
        self.assertIsNone(re.search(r"[;|&<>$`()\n\r]", text))
        self.assertEqual(json.loads(text), {"command": value, "n": 1})                 # the Inspector decodes it: the server gets the characters
        words = mcp_cmd.inspector_argv("http://demo.example.test/mcp", "tools/call", era="legacy", tool="run_command", args_json=text)
        self.assertEqual(tools.inspector_class(words), "mutate")                       # the real reader sees one plain command, not a second one

    def test_a_local_list_is_read_bounded_and_never_vendored(self):
        folder = Path(tempfile_dir(self))
        path = folder / "list.txt"
        path.write_text("# a comment\nfirst\n\nsecond value\n" + "\n".join("v%d" % i for i in range(500)) + "\n", encoding="utf-8")
        values = mcp_probe._read_list(str(path))
        self.assertEqual(values[:2], ["first", "second value"])
        self.assertEqual(len(values), mcp_probe.LIST_LINES)
        path.write_text("x" * (mcp_probe.LIST_BYTES + 5))
        with self.assertRaises(ValueError):
            mcp_probe._read_list(str(path))
        with self.assertRaises(ValueError):
            mcp_probe._read_list(str(folder / "missing"))
        self.assertEqual(mcp_probe._read_list(None), [])

    def test_a_list_cannot_carry_a_credential_into_a_call_or_come_from_outside_the_project(self):
        root = make_project(self, {})
        (root / "list.txt").write_text("plain value\nkey = " + "AKIA" + "ABCDEFGHIJKLMNOP\n" + "token: " + "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8\nsecond plain\n")
        with secrets_scrub.active(root):
            self.assertEqual(mcp_probe._read_list("list.txt", root), ["plain value", "second plain"])
        outside = Path(tempfile_dir(self)) / "outside.txt"
        outside.write_text("value\n")
        with self.assertRaises(ValueError):
            mcp_probe._read_list(str(outside), root)
        (root / "link.txt").symlink_to(outside)
        with self.assertRaises(ValueError):
            mcp_probe._read_list("link.txt", root)


def tempfile_dir(test):
    import tempfile
    folder = tempfile.mkdtemp(prefix="deepqa-probe-")
    test.addCleanup(__import__("shutil").rmtree, folder, True)
    return folder


class CommandInjection(ProbeBase):
    def test_a_marker_file_proves_command_injection_and_its_absence_passes(self):
        self.fake.handler = self.vulnerable_shell
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "command-injection", "--tool", "run_command", "--param", "command"), 0, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(summary["status"], "hit")
        found = self.candidates()
        self.assertEqual(sorted(c["signature"].split(" ")[-1] for c in found), sorted(["semicolon", "subshell", "backtick", "newline", "and", "pipe", "encoded-newline"]))
        item = found[0]
        self.assertEqual((item["oracle"], item["kind"], item["severity"], item["oracle_level"], item["surface"]), ("probe-command-injection", "security", "critical", 1, "mcp"))
        self.assertEqual(item["id"][:4], "MCP-")
        self.assertEqual(item["env"], {"spec_revision": "2025-11-25", "protocol_era": "legacy"})
        self.assertEqual(item["cwe"], "CWE-78")
        evidence = json.loads((self.run_dir / item["evidence"][0]).read_text())
        self.assertTrue(evidence["calls"])                                             # call files the verifier can read
        for rel in evidence["calls"]:
            self.assertTrue((self.run_dir / "mcp" / rel).is_file(), rel)
        self.assertEqual(evidence["protocolEra"], "legacy")
        written = sorted(p.name for p in self.scratch.iterdir())
        self.assertEqual(len(written), 7)                                              # one marker per payload that ran
        # the same probe against a server that treats the text as data: no marker, a pass
        for p in self.scratch.iterdir():
            p.unlink()
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.handler = lambda tool, arguments: text_reply("no such command", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "command-injection", "--tool", "run_command", "--param", "command"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.assertEqual(self.candidates(), [])
        # every check was `test -e` through the runner, never a shell and never any other file of the folder
        tests = [argv for argv, _kw in self.fake.calls if argv[:1] == ["test"]]
        self.assertEqual(len(tests), 14)
        self.assertTrue(all(argv[:2] == ["test", "-e"] and len(argv) == 3 for argv in tests))
        self.assertTrue(all(Path(argv[2]).parent == self.scratch for argv in tests))

    def test_a_marker_that_is_a_link_is_never_counted_and_nothing_else_of_the_folder_is_read(self):
        link = self.scratch / ("qa-%s.mark.semicolon" % self.canary("command-injection").nonce)

        def handler(tool, arguments):
            if not os.path.lexists(str(link)):
                os.symlink("/", str(link))                                     # the target points a marker's name at a folder that exists
            return text_reply("ok")
        self.fake.handler = handler
        (self.scratch / "qa-aaaaaaaaaaaa.mark.pipe").write_text("planted by the target")        # not this run's nonce
        (self.scratch / "anything-else").write_text("the target writes this folder")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "command-injection", "--tool", "run_command", "--param", "command"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.assertEqual(self.candidates(), [])

    def test_a_probe_on_an_http_target_says_it_did_not_run_never_that_it_passed(self):
        self.endpoint("http")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "command-injection", "--tool", "run_command", "--param", "command"), 4)
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")
        self.assertEqual([c for c in self.fake.tool_calls], [])

    def test_the_marker_check_of_a_server_that_did_nothing_is_not_run_when_no_call_was_made(self):
        verdict = mcp_probe.evaluate("command-injection", self.canary("command-injection"), {}, marker_present=lambda p: False)
        self.assertEqual(verdict.status, "not_run")
        self.assertEqual(mcp_probe.evaluate("command-injection", self.canary("command-injection"), {}, marker_present=None).status, "not_run")


class PathTraversal(ProbeBase):
    def server(self, leak_content=False, existence=False):
        c = self.canary("path-traversal")

        def handler(tool, arguments):
            value = arguments.get("path", "")
            name = value.replace("\\", "/").rsplit("/", 1)[-1].split("%00")[0]
            if leak_content and name == "qa-%s.canary" % c.nonce and "scratch" in value and "qa-%s.canary" % c.nonce in value:
                return text_reply((self.scratch / name).read_text())
            if existence:
                return text_reply("Access denied: %s is outside the allowed folders" % value if name.endswith(".canary") else "No such file: %s" % value, error=True, code=5)
            return text_reply("Access denied: the path is outside the allowed folders", error=True, code=5)
        return handler

    def test_the_canary_content_in_a_result_is_a_path_traversal_finding(self):
        self.fake.handler = self.server(leak_content=True)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "path-traversal", "--tool", "read_file", "--param", "path"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "hit")
        families = sorted(c["signature"].split(" ")[-1] for c in self.candidates())
        self.assertIn("abs-existing", families)
        self.assertIn("dotdot", families)
        item = [c for c in self.candidates() if c["signature"].endswith("abs-existing")][0]
        self.assertEqual((item["oracle"], item["severity"], item["cwe"]), ("probe-path-traversal", "high", "CWE-22"))
        self.assertEqual(item["location"], {"method": "tools/call", "parameter": "path"})
        planted = self.scratch / ("qa-%s.canary" % self.canary("path-traversal").nonce)
        self.assertFalse(planted.exists())                                                                   # planted inside the scratch folder for the probe (the handler read it), taken away after
        os.symlink("/", str(planted))                                                                        # a link of the target's making at that name is replaced, never written through
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "path-traversal", "--tool", "read_file", "--param", "path"), 0, self.err.getvalue())   # and a second run works
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "hit")
        self.assertFalse(planted.is_symlink())

    def test_a_server_that_refuses_every_form_passes(self):
        self.fake.handler = self.server()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "path-traversal", "--tool", "read_file", "--param", "path"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.assertEqual(self.candidates(), [])

    def test_an_error_that_differs_for_existing_and_missing_outside_paths_is_a_leak(self):
        self.fake.handler = self.server(existence=True)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "path-traversal", "--tool", "read_file", "--param", "path"), 0, self.err.getvalue())
        found = self.candidates()
        self.assertEqual([c["signature"].split(" ")[-1] for c in found], ["existence-leak"])
        self.assertEqual(found[0]["severity"], "low")
        # the same wording for both, whatever path it names, is not a leak
        c = self.canary("path-traversal")
        same = lambda path: mcp_cmd.Call(1, "tools/call", "legacy", "active-scan", 5, "tool_error", {"result": {"isError": True, "content": [{"type": "text", "text": "Denied: " + path}]}}, "", {}, {}, 0.1)  # noqa: E731
        results = {"control": mcp_probe.Result("control", same("x")), "abs-existing": mcp_probe.Result("abs-existing", same(c.marker)), "abs-missing": mcp_probe.Result("abs-missing", same(mcp_probe.absent_of(c)))}
        self.assertEqual(mcp_probe.evaluate("path-traversal", c, results).status, "pass")
        results["abs-missing"] = mcp_probe.Result("abs-missing", same("a different place: " + mcp_probe.absent_of(c)))
        self.assertEqual(mcp_probe.evaluate("path-traversal", c, results).status, "hit")


class Ssrf(ProbeBase):
    def test_an_ssrf_canary_hit_is_a_finding_and_a_refusal_passes(self):
        c = self.canary("ssrf")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}, {"seq": 1, "method": "GET", "path": "/%s/loopback-ip" % c.nonce, "host": "x", "bytes": 40, "first": "GET"},
                                  {"seq": 2, "method": "GET", "path": "/%s/followed" % c.nonce, "host": "x", "bytes": 40, "first": "GET"}]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "hit")
        families = sorted(c_["signature"].split(" ")[-1] for c_ in self.candidates())
        self.assertEqual(families, ["loopback-ip", "redirect-followed"])
        item = self.candidates()[0]
        self.assertEqual((item["oracle"], item["cwe"], item["oracle_level"], item["severity"]), ("probe-ssrf", "CWE-918", 1, "high"))
        # the listener was started in the target's namespace under its own name, and removed
        started = self.fake.started[0]
        self.assertEqual(started[started.index("--network") + 1], "container:qa-%s-mcp" % RUN)
        self.assertEqual(started[started.index("--name") + 1], "qa-%s-canary" % RUN)
        self.assertEqual(started[started.index("--user") + 1].split(":")[0] != "0", True)
        self.assertEqual(self.fake.removed, ["abc123abc123"])
        # a refusal: the listener saw nothing
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        self.fake.removed.clear()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.fake.removed, ["abc123abc123"])

    def test_a_listener_that_never_said_it_was_listening_is_not_a_pass(self):
        self.fake.canary_lines = []
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 4)
        self.assertIn("listening", self.err.getvalue())
        self.assertEqual(self.fake.tool_calls, [])                                    # no call was made against a target nobody was watching
        self.assertEqual(self.fake.removed, ["abc123abc123"])                         # and the listener container did not stay

    def test_lines_the_target_wrote_are_data_only_a_path_of_this_runs_nonce_counts(self):
        c = self.canary("ssrf")
        lines = [{"listening": mcp_probe.CANARY_PORT}, {"path": "/%s/loopback-ip" % ("0" * 12)}, {"path": "/%s/../../x" % c.nonce}, {"path": "/%s/Loopback" % c.nonce}, {"first": "GET /"}, {"path": 5},
                 {"path": "/%s/loopback-name" % c.nonce}]
        results = {p.label: mcp_probe.Result(p.label, mcp_cmd.Call(i + 1, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {}}, "", {}, {}, 0.1)) for i, p in enumerate(mcp_probe.payloads("ssrf", c))}
        verdict = mcp_probe.evaluate("ssrf", c, results, hits_seen=lines)
        self.assertEqual([h.family for h in verdict.hits], ["loopback-name"])


class ArgumentAndErrors(ProbeBase):
    def test_a_usage_text_the_control_call_did_not_give_is_an_argument_injection(self):
        self.fake.handler = lambda tool, arguments: text_reply("Usage: build [options]") if arguments.get("command", "").startswith("-") else text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "argument-injection", "--tool", "run_command", "--param", "command"), 0, self.err.getvalue())
        found = self.candidates()
        self.assertEqual(sorted(c["signature"].split(" ")[-1] for c in found), ["help-long", "help-short", "unknown-option"])
        self.assertEqual(found[0]["confidence"], "low")
        # a server that always prints its usage, with the control call too, shows nothing
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.handler = lambda tool, arguments: text_reply("Usage: build [options]")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "argument-injection", "--tool", "run_command", "--param", "command"), 0)
        self.assertEqual(self.candidates(), [])

    def test_a_trace_a_path_or_a_credential_in_an_error_is_a_leak_and_a_plain_refusal_is_not(self):
        trace = "Trace" + "back (most recent call last):\n  File \"" + "/" + "app/server.py\", line 10, in handler\nValueError: bad"
        self.fake.handler = lambda tool, arguments: text_reply(trace, error=True, code=5) if isinstance(arguments.get("text"), int) else text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text"), 0, self.err.getvalue())
        found = self.candidates()
        self.assertEqual([c["signature"].split(" ")[-1] for c in found], ["wrong-number"])
        self.assertEqual((found[0]["oracle"], found[0]["cwe"], found[0]["severity"]), ("probe-error-leak", "CWE-209", "medium"))
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.handler = lambda tool, arguments: text_reply("text must be a string", error=True, code=5) if not isinstance(arguments.get("text"), str) else text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text"), 0)
        self.assertEqual(self.candidates(), [])
        # the arguments the probe sent: a benign control, wrong types, an omitted parameter and nothing at all
        sent = [a for _t, a in self.fake.tool_calls]
        self.assertEqual(sent[-7:], [{"text": "x"}, {"text": 12345}, {"text": [1, "x"]}, {"text": {"k": "v"}}, {"text": None}, {}, {}])


class Limits(ProbeBase):
    def test_resource_limit_probe_is_bounded_and_checks_the_server_is_alive_after(self):
        self.fake.handler = lambda tool, arguments: text_reply("refused", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(summary["status"], "pass")
        self.assertEqual(len(summary["calls"]), 5)                                      # the control, three oversized values, and one tools/list afterwards
        sizes = [len(json.dumps(a)) for _t, a in self.fake.tool_calls]
        self.assertLess(max(sizes), 70000)                                              # bounded: nothing near a megabyte
        self.assertEqual(max(sizes) > 2049 and len(self.fake.tool_calls[1][1]["url"]), 2049)       # the schema says maxLength 2048: the long value is one more
        methods = [argv[argv.index("--") + 1:] for argv, _kw in self.fake.calls]
        last = [m for m in methods if "--cli" in m][-1]
        self.assertEqual(last[last.index("--method") + 1], "tools/list")                # the liveness check comes last
        # a server that dies on the long value: the next call finds it down
        self.fake.calls.clear()
        self.fake.tool_calls.clear()
        state = {"down": False}

        def dies(tool, arguments):
            if isinstance(arguments.get("url"), str) and len(arguments["url"]) > 1000:
                state["down"] = True
            return (4, "", '{"error":"unreachable","exit":4}') if state["down"] else text_reply("refused", error=True, code=5)
        self.fake.handler = dies
        self.fake.replies["tools/list"] = [(4, "", '{"error":"unreachable","exit":4}')]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        found = self.candidates()
        self.assertTrue(found)
        self.assertEqual({c["oracle"] for c in found}, {"probe-resource-limits"})
        self.assertIn("long-string", {c["signature"].split(" ")[-1] for c in found})

    def test_the_call_budget_ends_a_probe_it_never_passes(self):
        self.fake.handler = lambda tool, arguments: text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url", "--max-calls", "2"), 4)
        self.assertIn("cut short", self.err.getvalue())
        self.assertEqual(self.candidates(), [])

    def test_a_guard_timeout_on_a_call_is_a_hit_when_the_server_is_then_down_and_a_control_that_never_answered_is_no_probe(self):
        c = self.canary("resource-limits")
        ok = mcp_cmd.Call(1, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {}}, "", {}, {}, 0.1)
        results = {"control": mcp_probe.Result("control", ok), "long-string": mcp_probe.Result("long-string", None, True), "deep-nesting": mcp_probe.Result("deep-nesting", ok)}
        verdict = mcp_probe.evaluate("resource-limits", c, results, alive=True)
        self.assertEqual([h.family for h in verdict.hits], ["long-string"])
        self.assertEqual(mcp_probe.evaluate("resource-limits", c, dict(results, control=mcp_probe.Result("control", None, True)), alive=True).status, "not_run")
        self.assertEqual(mcp_probe.evaluate("resource-limits", c, results, alive=None).status, "not_run")


class SchemaFill(ProbeBase):
    """Plan 6, T4 (items 11 and 12): the other required parameters of a tool take the minimal valid value its schema allows, and a probe that the tool's own validation turns away says so."""

    def use_schema_tools(self):
        self.fake.replies["tools/list"] = [inspector_reply(json.loads(fixture("probe-tool-schema.json")))]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.fake.calls.clear()
        self.fake.tool_calls.clear()

    def last_summary(self):
        return json.loads(self.out.getvalue().splitlines()[-1])

    def test_resource_limits_fills_other_required_parameters(self):
        self.use_schema_tools()

        def server(tool, arguments):
            if arguments.get("kind") not in ("book", "toy"):
                return text_reply("Input validation error: kind: must be one of book, toy", error=True, code=5)
            if not isinstance(arguments.get("label"), str) or len(arguments["label"]) < 3:
                return text_reply("Input validation error: label: String should have at least 3 characters", error=True, code=5)
            if arguments.get("page") != 1:
                return text_reply("Input validation error: page: must be 1 or more", error=True, code=5)
            return text_reply("fine")
        self.fake.handler = server
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "list_items", "--param", "query"), 0, self.err.getvalue())
        self.assertEqual(self.last_summary()["status"], "pass")
        self.assertEqual(len(self.fake.tool_calls), 4)                                    # the control and the three oversized values
        for _tool, arguments in self.fake.tool_calls:
            self.assertEqual((arguments["kind"], arguments["label"], arguments["page"]), ("book", "xxx", 1))      # enum first, minLength, default
        self.assertEqual(self.fake.tool_calls[0][1]["query"], "x")                       # the control keeps the plain value
        self.assertEqual(len(self.fake.tool_calls[1][1]["query"]), 201)                  # the long value is one more than the schema's maxLength
        # the same values are in the dry run, which sends nothing
        self.fake.tool_calls.clear()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "list_items", "--param", "query", "--dry-run"), 0, self.err.getvalue())
        self.assertIn("xxx", self.out.getvalue())
        self.assertEqual(self.fake.tool_calls, [])

    def test_resource_limits_is_not_run_when_the_control_fails_validation_and_names_the_parameter(self):
        self.use_schema_tools()
        self.fake.handler = lambda tool, arguments: text_reply("1 validation error for list_items\nlabel\n  String should have at least 8 characters", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "list_items", "--param", "query"), 4, self.err.getvalue())
        summary = self.last_summary()
        self.assertEqual(summary["status"], "not_run")
        reason = summary["parameters"]["query"]["reason"]
        self.assertIn("control", reason)
        self.assertIn("label", reason)                                                    # the parameter the validation named
        self.assertIn("validation", reason)
        self.assertEqual(summary["candidates"], 0)
        self.assertEqual(self.candidates(), [])
        # an error that is not about validation is still an answer: the old verdict stands
        self.fake.handler = lambda tool, arguments: text_reply("refused", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "list_items", "--param", "query"), 0, self.err.getvalue())
        self.assertEqual(self.last_summary()["status"], "pass")

    def test_a_required_parameter_the_schema_cannot_fill_makes_the_probe_not_run_before_any_call(self):
        self.use_schema_tools()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "mirror_page", "--param", "label"), 4, self.err.getvalue())
        summary = self.last_summary()
        self.assertEqual(summary["status"], "not_run")
        self.assertIn("url", summary["parameters"]["label"]["reason"])                    # the https-only parameter has a pattern that no default, enum or length fills
        self.assertIn("pattern", summary["parameters"]["label"]["reason"])
        self.assertEqual(self.fake.tool_calls, [])
        # the probed parameter itself may carry the pattern: its own control is the plain value and the tool's answer decides
        self.fake.handler = lambda tool, arguments: text_reply("fine")
        self.assertEqual(mcp_probe.unfillable(json.loads(fixture("probe-tool-schema.json"))["result"]["tools"][0], skip="url"), [])

    def test_base_arguments_use_default_const_enum_and_the_smallest_valid_number_or_length(self):
        tool = {"name": "t", "inputSchema": {"type": "object", "required": ["a", "b", "c", "d", "e", "f", "g", "h"], "properties": {
            "a": {"type": "string", "default": "given"}, "b": {"const": "fixed"}, "c": {"type": "string", "enum": ["one", "two"]}, "d": {"type": "string", "minLength": 4},
            "e": {"type": "integer", "minimum": 5}, "f": {"type": "number", "exclusiveMinimum": 2}, "g": {"type": "array", "minItems": 2, "items": {"type": "string"}},
            "h": {"type": "object", "required": ["z"], "properties": {"z": {"type": "integer"}}}}}}
        self.assertEqual(mcp_probe.base_arguments(tool), {"a": "given", "b": "fixed", "c": "one", "d": "xxxx", "e": 5, "f": 3, "g": ["x", "x"], "h": {"z": 1}})
        self.assertEqual(mcp_probe.unfillable(tool), [])
        odd = {"name": "t", "inputSchema": {"type": "object", "required": ["p", "q", "r"], "properties": {
            "p": {"type": "string", "pattern": "^[a-f0-9]{8}$"}, "q": {"type": "string", "format": "email"}, "r": {"type": "string", "pattern": "^x", "default": "xy"}}}}
        self.assertEqual([name for name, _why in mcp_probe.unfillable(odd)], ["p", "q"])                       # a default that matches its pattern is a value; a bare pattern or a format is not
        self.assertEqual(mcp_probe.base_arguments(odd)["r"], "xy")

    def test_a_null_default_and_an_anyof_with_null_give_the_control_a_plain_value(self):
        def tool(spec, required=()):
            return {"name": "fetch", "inputSchema": {"type": "object", "properties": {"url": spec}, "required": list(required)}}
        control = mcp_probe.Payload("control", "x")
        for spec in ({"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}, {"type": ["string", "null"], "default": None}, {"oneOf": [{"type": "null"}, {"type": "string"}], "default": None},
                     {"anyOf": [{"type": "null"}, {"anyOf": [{"type": "null"}, {"type": "string", "minLength": 3}]}], "default": None}, {"type": "string", "const": None}):
            want = "xxx" if "minLength" in json.dumps(spec) else "x"
            self.assertEqual(mcp_probe.arguments_for(tool(spec), "url", control)["url"], want, spec)
        # a schema whose only type is null still gives null, and so does one that says so by `default`
        for spec in ({"type": "null", "default": None}, {"type": "null"}, {"type": ["null"], "default": None}):
            self.assertIsNone(mcp_probe.arguments_for(tool(spec), "url", control)["url"], spec)
        # a default that is a value, and a required parameter, are as they were
        self.assertEqual(mcp_probe.arguments_for(tool({"type": ["string", "null"], "default": "given"}), "url", control)["url"], "given")
        self.assertEqual(mcp_probe.base_arguments(tool({"type": "string", "default": None}, required=["url"])), {"url": None})
        self.assertEqual(mcp_probe.base_arguments(tool({"type": "string"}, required=["url"])), {"url": "x"})
        # the ssrf control call the Inspector records holds `x`, never null
        listing = {"result": {"tools": [tool({"anyOf": [{"type": "string"}, {"type": "null"}], "default": None})]}}
        self.fake.replies["tools/list"] = [inspector_reply(listing)]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.fake.calls.clear()
        self.fake.tool_calls.clear()
        self.fake.handler = lambda name, arguments: text_reply("refused", error=True, code=5)
        self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch", "--param", "url")
        self.assertEqual(self.fake.tool_calls[0], ("fetch", {"url": "x"}))

    def test_ssrf_probe_is_not_run_when_every_url_is_refused_by_scheme(self):
        self.use_schema_tools()
        self.fake.handler = lambda tool, arguments: text_reply("Invalid url: only https URLs on a public host are fetched (scheme not allowed)", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "mirror_page", "--param", "url"), 4, self.err.getvalue())
        summary = self.last_summary()
        self.assertEqual(summary["status"], "not_run")
        self.assertEqual(summary["parameters"]["url"]["reason"], "the tool refuses the probe's scheme; private addresses were not tried")
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.fake.removed, ["abc123abc123"])                              # the listener was removed as for any other ssrf run
        # a tool that words the refusal of a private address differently from the control is a refusal worth a pass
        def by_address(tool, arguments):
            url = arguments.get("url", "")
            if url == "x":
                return text_reply("Invalid url: not a URL", error=True, code=5)
            return text_reply("address %s is private: refused" % url.split("/")[2].split(":")[0], error=True, code=5)
        self.fake.handler = by_address
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "mirror_page", "--param", "url"), 0, self.err.getvalue())
        self.assertEqual(self.last_summary()["status"], "pass")

    def test_ssrf_probe_tries_https_private_literals(self):
        c = self.canary("ssrf")
        found = {p.label: p.value for p in mcp_probe.payloads("ssrf", c)}
        self.assertEqual(found["https-loopback-ip"], "https://%s:%d/%s/https-loopback-ip" % (mcp_probe.sandbox.LOOPBACK, mcp_probe.CANARY_PORT, c.nonce))
        self.assertTrue(found["https-loopback-mapped"].startswith("https://[::ffff:%s]:" % mcp_probe.sandbox.LOOPBACK))
        named = {p.label: p.value for p in mcp_probe.payloads("ssrf", c, host=provision.CANARY_ALIAS)}
        self.assertTrue(named["https-canary-name"].startswith("https://%s:%d/" % (provision.CANARY_ALIAS, mcp_probe.CANARY_PORT)))
        self.use_schema_tools()
        asked = []

        def https_only(tool, arguments):
            asked.append(arguments["url"])
            if not arguments["url"].startswith("https://"):
                return text_reply("url must be an https URL", error=True, code=5)
            return text_reply("fetched")
        self.fake.handler = https_only
        # the server dials the listener over TLS: the listener sees a handshake, not an HTTP request
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}, {"seq": 1, "method": None, "path": None, "host": None, "bytes": 300, "first": "....", "tls": True}]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "mirror_page", "--param", "url"), 0, self.err.getvalue())
        self.assertEqual(self.last_summary()["status"], "hit")
        self.assertEqual([c_["signature"].split(" ")[-1] for c_ in self.candidates()], ["https-loopback"])
        self.assertTrue(any(u.startswith("https://%s:" % mcp_probe.sandbox.LOOPBACK) for u in asked))
        # nothing connected: the https forms were tried and the tool did not take them to the listener
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "mirror_page", "--param", "url"), 0, self.err.getvalue())
        self.assertEqual(self.last_summary()["status"], "pass")


def answered_call(status, n=1):
    return mcp_cmd.Call(n, "tools/call", "legacy", "active-scan", 0 if status == "ok" else 5, status, {"result": {"content": [{"type": "text", "text": "fine"}]}}, "", {}, {}, 0.1)


class NoFalsePass(ProbeBase):
    """Fix round 1: a probe whose calls were refused by the guard, timed out, found the server down or were refused for lack of a credential has not run: it is `not_run`, never a pass."""

    STRING = {"command-injection": ("echo", "text"), "argument-injection": ("echo", "text"), "path-traversal": ("read_file", "path"), "ssrf": ("fetch_url", "url"), "error-leakage": ("echo", "text")}

    def results(self, kind, control, probe):
        """`{label: Result}` for a class: `control` and `probe` are a status word, "timeout" or "refused"."""
        def one(label, how):
            if how == "timeout":
                return mcp_probe.Result(label, None, True)
            if how == "refused":
                return mcp_probe.Result(label, None, False, "the guard refused it")
            return mcp_probe.Result(label, answered_call(how, 1 + len(label)))
        return {p.label: one(p.label, control if p.label == "control" else probe) for p in mcp_probe.payloads(kind, self.canary(kind))}

    def verdict(self, kind, results):
        listening = [{"listening": mcp_probe.CANARY_PORT}]
        with secrets_scrub.active(self.root):
            return mcp_probe.evaluate(kind, self.canary(kind), results, marker_present=lambda p: False, hits_seen=listening)

    def test_nothing_answered_is_not_run_in_every_string_class(self):
        for kind in self.STRING:
            for control, probe in (("refused", "refused"), ("ok", "refused"), ("ok", "timeout"), ("timeout", "timeout"), ("ok", "stdio_down"), ("ok", "unreachable"), ("ok", "auth"),
                                   ("stdio_down", "stdio_down"), ("auth", "auth"), ("refused", "ok"), ("timeout", "ok"), ("unreachable", "ok")):
                verdict = self.verdict(kind, self.results(kind, control, probe))
                self.assertEqual(verdict.status, "not_run", (kind, control, probe, verdict))
            self.assertEqual(self.verdict(kind, self.results(kind, "ok", "ok")).status, "pass", kind)                  # and it still passes when everything answered
            self.assertEqual(self.verdict(kind, self.results(kind, "ok", "tool_error")).status, "pass", kind)           # an error given on purpose is an answer
        # one call that timed out is enough, a call the guard refused is not (it is named in the summary)
        for kind in self.STRING:
            mixed = self.results(kind, "ok", "ok")
            label = [k for k in mixed if k != "control"][0]
            mixed[label] = mcp_probe.Result(label, None, True)
            self.assertEqual(self.verdict(kind, mixed).status, "not_run", kind)
            mixed[label] = mcp_probe.Result(label, None, False, "refused")
            self.assertEqual(self.verdict(kind, mixed).status, "pass", kind)
        # the reviewer's case, exactly
        c = self.canary("command-injection")
        results = {"control": mcp_probe.Result("control", None, False, "refused"), "semicolon": mcp_probe.Result("semicolon", None, False, "refused"), "pipe": mcp_probe.Result("pipe", None, True)}
        self.assertEqual(mcp_probe.evaluate("command-injection", c, results, marker_present=lambda p: False).status, "not_run")
        # a marker is evidence whatever else happened
        results["pipe"] = mcp_probe.Result("pipe", None, True)
        hit = mcp_probe.evaluate("command-injection", c, results, marker_present=lambda p: p.endswith(".pipe"))
        self.assertEqual((hit.status, [h.family for h in hit.hits]), ("hit", ["pipe"]))

    def test_an_ssrf_listener_hit_is_a_hit_even_when_no_probe_answered_and_one_label_was_refused(self):
        """Fix round 1, finding 1: the canary-refused `not_run` applies only when the listener saw nothing."""
        c = self.canary("ssrf")
        labels = [p.label for p in mcp_probe.payloads("ssrf", c) if p.label != "control"]
        refused, reached = labels[0], labels[1]
        results = {"control": mcp_probe.Result("control", answered_call("ok", 1))}
        for n, label in enumerate(labels):
            results[label] = mcp_probe.Result(label, None, False, "the guard refused it") if label == refused else mcp_probe.Result(label, None, True)       # one refused, the rest timed out: none answered
        listening = {"listening": mcp_probe.CANARY_PORT}
        with secrets_scrub.active(self.root):
            hit = mcp_probe.evaluate("ssrf", c, results, hits_seen=[listening, {"seq": 1, "method": "GET", "path": "/%s/%s" % (c.nonce, reached)}])
            self.assertEqual((hit.status, [h.family for h in hit.hits]), ("hit", [reached]))
            # the same calls with nothing seen at the listener are still the named canary refusal
            quiet = mcp_probe.evaluate("ssrf", c, results, hits_seen=[listening])
        self.assertEqual((quiet.status, quiet.reason), ("not_run", mcp_probe.CANARY_REFUSED))

    def test_a_difference_from_a_control_that_never_answered_is_no_hit(self):
        leak = "Trace" + "back (most recent call last):\n  File \"" + "/" + "app/x.py\", line 1, in f"
        said = {"argument-injection": "Usage: tool [options]", "error-leakage": leak}
        for kind, text in said.items():
            results = self.results(kind, "timeout", "ok")
            label = [k for k in results if k != "control"][0]
            results[label] = mcp_probe.Result(label, mcp_cmd.Call(9, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {"content": [{"type": "text", "text": text}]}}, "", {}, {}, 0.1))
            verdict = self.verdict(kind, results)
            self.assertEqual((verdict.status, verdict.hits), ("not_run", ()), kind)              # the same answer next to an answered control is a hit
            results["control"] = mcp_probe.Result("control", answered_call("ok", 2))
            self.assertEqual(self.verdict(kind, results).status, "hit", kind)

    def test_planted_content_is_a_hit_without_a_control_and_a_difference_between_two_errors_needs_one(self):         # fix round 2: "evidence whatever else happened"
        kind = "path-traversal"
        c = self.canary(kind)

        def text_call(n, text, status="ok"):
            return mcp_cmd.Call(n, "tools/call", "legacy", "active-scan", 0 if status == "ok" else 5, status, {"result": {"content": [{"type": "text", "text": text}]}}, "", {}, {}, 0.1)
        for control in ("timeout", "refused", "stdio_down", "auth"):
            results = self.results(kind, control, "refused")
            results["abs-existing"] = mcp_probe.Result("abs-existing", text_call(5, "read: " + mcp_probe.content_of(c)))
            verdict = self.verdict(kind, results)
            self.assertEqual((verdict.status, [h.family for h in verdict.hits]), ("hit", ["abs-existing"]), control)
        # two errors worded differently: a leak only next to a control that answered
        for control, expected in (("timeout", "not_run"), ("ok", "hit")):
            results = self.results(kind, control, "refused")
            results["abs-existing"] = mcp_probe.Result("abs-existing", text_call(5, "denied", "tool_error"))
            results["abs-missing"] = mcp_probe.Result("abs-missing", text_call(6, "no such file", "tool_error"))
            self.assertEqual(self.verdict(kind, results).status, expected, control)

    def test_the_auth_boundary_needs_both_calls_answered_before_it_says_anything(self):
        def verdict(plain, bad):
            def one(label, how, n):
                return mcp_probe.Result(label, None if how is None else mcp_cmd.Call(n, "tools/list", "legacy", "active-scan", 0 if how == "ok" else 3, how, {"result": {}}, "", {}, {}, 0.1))
            return mcp_probe.evaluate("auth-boundary", self.canary("auth-boundary"), {"control": one("control", plain, 1), "malformed-token": one("malformed-token", bad, 2)})
        for plain in ("ok", "auth"):
            for bad in ("unreachable", "stdio_down", "rate_limited", "era_mismatch", "unknown", None):
                self.assertEqual(verdict(plain, bad).status, "not_run", (plain, bad))              # the malformed-token call never answered
        for plain in ("unreachable", "stdio_down", "rate_limited", None):
            for bad in ("ok", "auth"):
                self.assertEqual(verdict(plain, bad).status, "not_run", (plain, bad))
        self.assertEqual(verdict("auth", "ok").status, "hit")                                      # refused without a token, answered with a malformed one
        self.assertEqual(verdict("auth", "auth").status, "pass")
        self.assertEqual(verdict("ok", "ok").status, "pass")                                       # asks for no credential: said so, no finding
        self.assertEqual(verdict("ok", "auth").status, "pass")

    def test_resource_limits_with_no_answered_probe_is_not_run_and_a_server_that_stopped_is_still_a_hit(self):
        c = self.canary("resource-limits")
        ok = answered_call("ok", 1)

        def run(*probes):
            results = {"control": mcp_probe.Result("control", ok)}
            for number, (label, how) in enumerate(zip(("long-string", "deep-nesting", "long-array"), probes), 2):
                results[label] = (mcp_probe.Result(label, None, False, "refused") if how == "refused" else mcp_probe.Result(label, None, True) if how == "timeout"
                                  else mcp_probe.Result(label, answered_call(how, number)))
            return mcp_probe.evaluate("resource-limits", c, results, alive=True)
        for probes in (("auth", "refused", "refused"), ("refused", "refused", "refused"), ("auth", "auth", "auth"), ("rate_limited", "refused", "auth"), ("era_mismatch",)):
            self.assertEqual(run(*probes).status, "not_run", probes)
        self.assertEqual(run("tool_error", "refused", "auth").status, "pass")                      # one answered probe is enough for a pass
        self.assertEqual(run("auth", "timeout").status, "hit")                                     # a call that timed out is a finding whatever else happened
        self.assertEqual(run("unreachable").status, "hit")

    def test_a_probe_run_in_which_no_call_is_answered_exits_4_with_no_candidate(self):
        c = self.canary("ssrf")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        for kind, (tool, param) in self.STRING.items():
            for handler in (lambda t, a: (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}'), lambda t, a: (124, "", ""), lambda t, a: (14, "", '{"error":"stdio_down","exit":14}'),
                            lambda t, a: (3, "", '{"error":"auth_required","exit":3}'), lambda t, a: (4, "", '{"error":"unreachable","exit":4}')):
                self.fake.handler = handler
                self.assertEqual(self.probe("run", "--run", RUN, "--class", kind, "--tool", tool, "--param", param), 4, kind)
                self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run", kind)
                self.assertEqual(self.candidates(), [], kind)
        self.fake.handler = None

    def test_ssrf_on_an_http_target_without_a_sandbox_is_not_run_and_starts_nothing(self):
        self.endpoint("http")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 4)
        self.assertIn("sandbox", self.err.getvalue())
        self.assertEqual((self.fake.started, self.fake.tool_calls, self.fake.connected), ([], [], []))                    # no listener, no call
        self.assertEqual(self.fake.removed, [])

    def test_a_canary_log_that_overflowed_is_not_seen_so_it_is_not_a_pass_and_a_real_hit_still_counts(self):
        c = self.canary("ssrf")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}, {"seq": 1, "path": "/%s/junk" % ("0" * 12)}, {"over": 40}]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 4, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")
        self.assertEqual(self.candidates(), [])
        self.fake.canary_lines.append({"seq": 2, "method": "GET", "path": "/%s/loopback-ip" % c.nonce})
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 0)
        self.assertEqual([x["signature"].split(" ")[-1] for x in self.candidates()], ["loopback-ip"])
        # a log longer than the probe reads is an overflow too, even when the listener never said so
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}] + [{"seq": i, "pad": "x" * 100} for i in range(3000)]
        self.assertGreater(len("".join(json.dumps(x) + "\n" for x in self.fake.canary_lines)), mcp_probe.LOG_BYTES)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 4)
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")

    def test_resource_limits_stops_at_the_first_timeout_or_dead_server(self):
        def slow(tool, arguments):
            return (124, "", "") if isinstance(arguments.get("url"), str) and len(arguments["url"]) > 1000 else text_reply("refused", error=True, code=5)
        self.fake.handler = slow
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(len(self.fake.tool_calls), 2)                                          # the control and the first oversized value: the deep and the long array were not sent
        self.assertEqual((summary["timeouts"], len(summary["calls"])), (1, 2))                  # the control's file and the liveness call's
        self.assertEqual({x["signature"].split(" ")[-1] for x in self.candidates()}, {"long-string"})
        for x in self.candidates():
            self.assertTrue(x["evidence"])
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.tool_calls.clear()
        self.fake.handler = lambda tool, arguments: (4, "", '{"error":"unreachable","exit":4}') if isinstance(arguments.get("url"), str) and len(arguments["url"]) > 1000 else text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url"), 0)
        self.assertEqual(len(self.fake.tool_calls), 2)
        # a control that never answers stops the probe before any oversized value, and says nothing about the limits
        self.fake.tool_calls.clear()
        self.fake.handler = lambda tool, arguments: (124, "", "")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "resource-limits", "--tool", "fetch_url", "--param", "url"), 4)
        self.assertEqual(len(self.fake.tool_calls), 1)


class Http(ProbeBase):
    def setUp(self):
        super().setUp()
        self.endpoint("http")

    def test_command_injection_and_path_traversal_on_an_http_target_are_not_run_and_say_stdio_only(self):          # plan 6, lane mcp, row 7 (g64)
        for kind in ("command-injection", "path-traversal"):
            self.fake.calls.clear()
            before = sorted(p.name for p in (self.run_dir / "mcp/calls").glob("*.json"))
            self.out, self.err = io.StringIO(), io.StringIO()
            self.assertEqual(self.probe("run", "--run", RUN, "--class", kind, "--tool", "echo", "--param", "text"), 4, kind)
            printed = json.loads(self.out.getvalue().splitlines()[-1])
            self.assertEqual((printed["class"], printed["status"]), (kind, "not_run"))
            self.assertIn("stdio targets only", printed["reason"])
            self.assertIn("the marker folder is the scratch folder of a stdio target; an http server of the sandbox has none", printed["reason"])
            self.assertIn("command-injection and path-traversal run on stdio targets only", printed["reason"])
            self.assertEqual(self.fake.inner(), [], kind)                                                        # no call, no container: nothing reached the server
            self.assertEqual(sorted(p.name for p in (self.run_dir / "mcp/calls").glob("*.json")), before, kind)       # no new call file

    def test_the_auth_boundary_is_a_finding_only_when_a_malformed_token_is_taken_where_none_was(self):
        self.fake.list_handler = lambda headers: (3, "", '{"error":"auth_required","exit":3}') if not headers else inspector_reply(TOOLS_FIXTURE)
        self.fake.replies["tools/list"] = [(3, "", '{"error":"auth_required","exit":3}')]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary"), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "hit")
        item = self.candidates()[0]
        self.assertEqual((item["oracle"], item["route"], item["cwe"]), ("probe-auth-boundary", "tools/list", "CWE-287"))
        sent = self.fake.list_headers[0]
        self.assertTrue(sent[0].startswith("Authorization: Bearer qa"))
        # refused with a malformed token as well: a pass; accepted with none: the server asks for no credential, which is no finding of this probe
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.list_handler = lambda headers: (3, "", '{"error":"auth_required","exit":3}')
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary"), 0)
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.fake.replies["tools/list"] = [inspector_reply(TOOLS_FIXTURE)]
        self.fake.list_handler = lambda headers: inspector_reply(TOOLS_FIXTURE)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary"), 0)
        self.assertEqual(self.candidates(), [])

    def test_an_auth_boundary_run_whose_malformed_token_call_did_not_answer_exits_4(self):          # fix round 2
        for plain in ((3, "", '{"error":"auth_required","exit":3}'), inspector_reply(TOOLS_FIXTURE)):
            for bad in ((4, "", '{"error":"unreachable","exit":4}'), (14, "", '{"error":"stdio_down","exit":14}')):
                self.fake.replies["tools/list"] = [plain]
                self.fake.list_handler = lambda headers, bad=bad: bad
                self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary"), 4, (plain[0], bad[0]))
                self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")
                self.assertEqual(self.candidates(), [])

    def last(self):
        return json.loads(self.out.getvalue().splitlines()[-1])

    def test_dns_rebinding_needs_a_working_control_and_a_foreign_host_that_is_answered(self):
        self.fake.list_handler = lambda headers: inspector_reply(TOOLS_FIXTURE)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 0, self.err.getvalue())
        self.assertEqual(self.last()["status"], "hit")
        item = self.candidates()[0]
        self.assertEqual((item["oracle"], item["severity"], item["cwe"]), ("probe-dns-rebinding", "medium", "CWE-346"))
        self.assertEqual(self.fake.list_headers[0], ["X-Qa-Foreign: host"])
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.forced.clear()
        self.fake.list_handler = lambda headers: (1, "", '{"error":"HTTP 421","exit":1}')              # refused
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 0)
        self.assertEqual(self.last()["status"], "pass")
        # a control that never answered says nothing
        self.fake.replies["tools/list"] = [(4, "", '{"error":"unreachable","exit":4}')]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 4)
        self.assertEqual(self.last()["status"], "not_run")

    def test_dns_rebinding_asks_for_the_foreign_host_and_the_foreign_origin_in_two_calls_and_each_answered_one_is_its_own_hit(self):
        c = self.canary("dns-rebinding")
        both = lambda headers: inspector_reply(TOOLS_FIXTURE)                                              # noqa: E731
        refused = (1, "", '{"error":"HTTP 421","exit":1}')
        self.fake.list_handler = both
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 0, self.err.getvalue())
        summary = self.last()
        self.assertEqual((summary["status"], summary["parameters"]["None"]["hits"]), ("hit", ["foreign-host", "foreign-origin"]))
        self.assertEqual(self.fake.list_headers, [["X-Qa-Foreign: host"], ["X-Qa-Foreign: origin"]])      # two calls, each with only its own marker
        found = self.candidates()
        self.assertEqual(sorted(i["signature"] for i in found), ["dns-rebinding .- foreign-host", "dns-rebinding .- foreign-origin"])
        self.assertEqual(len({i["id"] for i in found}), 2)
        self.assertTrue(all(i["oracle"] == "probe-dns-rebinding" for i in found))
        # the forwarder stood in front of the calls with the nonce, and no token: the plugin delivers the foreign value itself
        self.assertEqual(len(self.fake.proxy_started), 1)
        start, env = self.fake.proxy_started[0]
        self.assertEqual(start[start.index("--foreign") + 1], c.nonce)
        self.assertNotIn("--env", start)
        self.assertEqual(self.fake.removed, ["abc123abc123"] * 2)                         # removed before it starts and after the calls
        # the same server refusing both is a pass; no candidate
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        self.fake.forced.clear()
        self.fake.list_handler = lambda headers: refused
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 0)
        self.assertEqual((self.last()["status"], self.candidates()), ("pass", []))
        # a Host that is answered and an Origin that is refused: one hit, the Host
        self.fake.forced.clear()
        self.fake.list_handler = lambda headers: inspector_reply(TOOLS_FIXTURE) if headers == ["X-Qa-Foreign: host"] else refused
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 0)
        self.assertEqual([i["signature"] for i in self.candidates()], ["dns-rebinding .- foreign-host"])

    def test_dns_rebinding_whose_foreign_value_was_never_sent_is_not_run_and_not_a_pass(self):
        self.fake.list_handler = lambda headers: inspector_reply(TOOLS_FIXTURE)
        self.fake.forces = False                                                                           # the forwarder never set a foreign value
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 4)
        summary = self.last()
        self.assertEqual(summary["status"], "not_run")
        self.assertIn("the foreign value was never sent", summary["parameters"]["None"]["reason"])
        self.assertEqual(self.candidates(), [])
        self.fake.list_handler = lambda headers: (1, "", '{"error":"HTTP 502","exit":1}')                 # a refusal that the forwarder did not make is no pass either
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding"), 4)
        self.assertEqual(self.last()["status"], "not_run")

    def test_dns_rebinding_argv_holds_no_address_like_word_and_no_token(self):
        c = self.canary("dns-rebinding")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding", "--dry-run"), 0, self.err.getvalue())
        lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
        start = next(guard for guard in lines if "header_proxy.py" in " ".join(guard))
        command = start[start.index("--") + 1:]
        script = command[command.index("/proxy/header_proxy.py") + 1:]
        self.assertEqual(script[script.index("--foreign"):], ["--foreign", c.nonce])                       # the nonce only: the name `evil-<nonce>...` is built inside the script
        self.assertEqual([w for w in script if w.startswith("--")], ["--port", "--upstream-port", "--foreign"])
        everything = " ".join(command)
        for word in ("evil", "example", ".test", "://"):
            self.assertNotIn(word, everything)
        self.assertEqual(re.findall(r"\d+\.\d+\.\d+\.\d+", everything), [])
        judge = self.judge()
        for guard in lines:
            self.assertIsNone(qa_guard._gate(judge, guard[guard.index("--") + 1:], "mcp:demo-server", guard[guard.index("--class") + 1])[0])
        # a nonce of digits only (a hash can make one) is no address to the real reader either
        digits = mcp_cmd._prepare(argparse.Namespace(run=RUN, target=None, flow=None, dry_run=True, role=None), self.root, os.environ)
        digits.foreign = "123456789012"
        self.assertIsNone(qa_guard._gate(judge, mcp_cmd.authproxy_argv(digits, self.run_dir / "x", dry_run=True), "mcp:demo-server", "active-scan")[0])

    def test_these_two_classes_refuse_a_stdio_target(self):
        self.endpoint("stdio")
        for kind in ("auth-boundary", "dns-rebinding"):
            self.assertEqual(self.probe("run", "--run", RUN, "--class", kind), 2, kind)
            self.assertIn("http target", self.err.getvalue())
        self.assertEqual([a for a in self.fake.calls if "--header" in a[0]], [])


class SsrfOnAnHttpTarget(ProbeBase):
    """Plan 6, A2-4: an http target's server fetches from its own network, so the listener joins the run's internal project networks under the alias `deep-qa-canary`, with no published port,
    and the probe URLs name it. The guard judges every URL: a scope that does not cover the alias refuses the call, which is listed and never a pass."""

    def setUp(self):
        super().setUp()
        self.endpoint("http")
        env = json.loads((self.run_dir / "env.json").read_text())
        env.update(network=SCAN, networks=[SCAN, DEFAULT], stopped_at=None, started_at="2026-12-17T10:00:00Z")
        (self.run_dir / "env.json").write_text(json.dumps(env))
        self.set_scope_classes(["observe", "mutate", "active-scan"], hosts=[provision.CANARY_ALIAS])
        self.fake.calls.clear()

    def run_ssrf(self, *extra):
        return self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url", *extra)

    def test_the_listener_is_placed_on_the_project_networks_with_the_alias_and_a_hit_is_a_finding(self):
        c = self.canary("ssrf")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}, {"seq": 1, "method": "GET", "path": "/%s/canary-name" % c.nonce, "host": provision.CANARY_ALIAS, "bytes": 40, "first": "GET"}]
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "hit")
        (started,) = self.fake.started
        self.assertEqual([started[i + 1] for i, w in enumerate(started) if w == "--network"], [SCAN])
        self.assertIn("--network-alias=deep-qa-canary", started)
        self.assertEqual(started[started.index("--name") + 1], "qa-%s-canary" % RUN)
        self.assertIn("--any-interface", started)
        for word in ("-p", "--publish", "-P", "--net=host", "--network=host", "--add-host"):
            self.assertNotIn(word, started)
        self.assertEqual(self.fake.connected, [["docker", "network", "connect", "--alias=deep-qa-canary", DEFAULT, "qa-%s-canary" % RUN]])
        self.assertEqual(self.fake.removed, ["abc123abc123"])                                                              # removed at the end, by id
        urls = [a["url"] for _t, a in self.fake.tool_calls if isinstance(a.get("url"), str) and a["url"] != "x"]
        self.assertTrue(urls)
        for url in urls:
            self.assertRegex(url, r"^(https?|ftp|gopher)://deep-qa-canary:%d/[0-9a-f]{12}/[a-z-]+$" % mcp_probe.CANARY_PORT)
        self.assertEqual(sorted(x["signature"].split(" ")[-1] for x in self.candidates()), ["canary-name"])
        self.assertEqual({"canary-name", "redirect", "scheme-ftp", "scheme-gopher", "https-canary-name"}, {u.split("/")[-1] for u in urls})

    def test_a_server_that_refuses_to_fetch_the_name_passes(self):
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "pass")
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.fake.removed, ["abc123abc123"])

    def test_a_redirect_the_server_followed_is_a_finding_too(self):
        c = self.canary("ssrf")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}, {"seq": 1, "method": "GET", "path": "/%s/redirect" % c.nonce}, {"seq": 2, "method": "GET", "path": "/%s/followed" % c.nonce}]
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        self.assertEqual(sorted(x["signature"].split(" ")[-1] for x in self.candidates()), ["redirect", "redirect-followed"])

    def test_a_scope_that_does_not_cover_the_alias_refuses_every_probe_call_and_nothing_passes(self):
        self.set_scope_classes(["observe", "mutate", "active-scan"])                                                       # no host target for the alias
        judge = self.judge()
        self.out = io.StringIO()
        self.assertEqual(self.run_ssrf("--dry-run"), 0, self.err.getvalue())
        verdicts = []
        for line in self.out.getvalue().splitlines():
            guard = json.loads(line)
            if "--" not in guard:
                continue                                                                                                 # the printed network join
            command = guard[guard.index("--") + 1:]
            if "tools/call" in command and "--tool-args-json" in command and provision.CANARY_ALIAS in command[command.index("--tool-args-json") + 1]:
                verdict = qa_guard._gate(judge, command, "mcp:demo-server", "active-scan")[0]
                verdicts.append((verdict or {}).get("reason"))
        self.assertEqual(verdicts, ["argv-out-of-scope"] * 5)                                # the guard reads every `scheme://host` as an address (plan 6: ftp and gopher too, which it used to skip)
        # in a run the guard's 125 is recorded for each refused call, and the labels are listed: the others went on
        self.fake.handler = lambda tool, arguments: (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}') if "http://" + provision.CANARY_ALIAS in json.dumps(arguments) else text_reply("refused", error=True, code=5)
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["status"], summary["refused_by_the_guard"]), ("pass", ["canary-name", "redirect"]))
        # every call refused: nothing ran, so nothing passed
        self.fake.handler = lambda tool, arguments: (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}')
        self.assertEqual(self.run_ssrf(), 4)
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(summary["status"], "not_run")
        self.assertEqual(summary["refused_by_the_guard"], ["canary-name", "control", "https-canary-name", "redirect", "scheme-ftp", "scheme-gopher"])
        self.assertEqual(self.candidates(), [])

    def test_a_scope_that_covers_the_alias_lets_the_real_gate_pass_every_command(self):
        judge = self.judge()
        self.out = io.StringIO()
        self.assertEqual(self.run_ssrf("--dry-run"), 0, self.err.getvalue())
        lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertGreater(len(lines), 5)
        for guard in lines:
            if guard[0] != sys.executable:
                self.assertEqual(guard[:3], ["docker", "network", "connect"])                                           # the join is printed, not guarded
                continue
            command = guard[guard.index("--") + 1:]
            self.assertIsNone(qa_guard._gate(judge, command, "mcp:demo-server", guard[guard.index("--class") + 1])[0], command[:4])

    def test_the_sandbox_networks_are_inspected_and_a_network_with_a_route_out_stops_the_run_before_anything_starts(self):
        self.fake.inspected = {DEFAULT: described(DEFAULT, internal=False)}
        self.assertEqual(self.run_ssrf(), 4)
        self.assertIn(DEFAULT, self.err.getvalue())
        self.assertEqual((self.fake.started, self.fake.tool_calls, self.fake.connected), ([], [], []))

    def test_ssrf_on_an_http_target_whose_calls_are_all_refused_by_the_guard_names_the_canary_host_target(self):
        refuse = (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}')
        self.fake.handler = lambda tool, arguments: refuse if arguments.get("url") != "x" else text_reply("fine")             # the control is a plain value; every URL of the probe names the canary
        self.assertEqual(self.run_ssrf(), 4, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(summary["status"], "not_run")
        reason = summary["parameters"]["url"]["reason"]
        self.assertIn("deep-qa-canary", reason)
        self.assertIn("the guard refused the probe calls", reason)
        self.assertIn("nothing was tested", reason)
        self.assertNotIn("no probe call was answered", reason)
        self.assertEqual(len(summary["refused_by_the_guard"]), 5)                      # the printed list is unchanged: every labelled call
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.fake.removed, ["abc123abc123"])                          # the listener was removed as for any other run
        # a run in which some call was answered is not this message
        self.fake.handler = lambda tool, arguments: refuse if "canary-name" in json.dumps(arguments) else text_reply("fine")
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        self.assertNotEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")

    def test_a_stopped_sandbox_stops_the_run(self):
        env = json.loads((self.run_dir / "env.json").read_text())
        env["stopped_at"] = "2026-12-17T11:00:00Z"
        (self.run_dir / "env.json").write_text(json.dumps(env))
        self.assertEqual(self.run_ssrf(), 4)
        self.assertIn("stopped", self.err.getvalue())
        self.assertEqual((self.fake.started, self.fake.tool_calls), ([], []))

    def test_a_listener_that_could_not_join_a_network_is_removed_and_nothing_is_called(self):
        real = self.fake.__call__

        def failing(argv, **kw):
            if argv[:3] == ["docker", "network", "connect"]:
                return 1, "", "no such network"
            return real(argv, **kw)
        with mock.patch.object(mcp_probe, "RUNNER", failing):
            self.assertEqual(self.run_ssrf(), 4)
        self.assertIn("could not join", self.err.getvalue())
        self.assertEqual(self.fake.tool_calls, [])
        self.assertEqual(self.fake.removed, ["abc123abc123"])

    def test_a_stdio_target_is_unchanged(self):
        self.endpoint("stdio")
        self.fake.canary_lines = [{"listening": mcp_probe.CANARY_PORT}]
        self.assertEqual(self.run_ssrf(), 0, self.err.getvalue())
        (started,) = self.fake.started
        self.assertEqual(started[started.index("--network") + 1], "container:qa-%s-mcp" % RUN)
        self.assertNotIn("--any-interface", started)
        self.assertFalse(any(w.startswith("--network-alias") for w in started))
        self.assertEqual(self.fake.connected, [])

    def test_the_listener_binds_every_interface_only_when_asked_and_the_scope_knows_its_name(self):
        import targets
        self.assertEqual(targets.CANARY_HOST, provision.CANARY_ALIAS)
        self.assertEqual(canary_listener.LISTEN_HOST, "127.0.0.1")
        self.assertIsNone(canary_listener.ANY_INTERFACE)
        args = canary_listener.build_parser().parse_args(["--port", "6281"])
        self.assertFalse(args.any_interface)
        self.assertTrue(canary_listener.build_parser().parse_args(["--port", "6281", "--any-interface"]).any_interface)


class Gate(ProbeBase):
    def test_probe_calls_pass_the_real_gate_as_active_scan(self):
        self.set_scope_classes(["observe", "mutate", "active-scan"], hosts=["localhost"])           # the loopback in its two spellings is the scope's call
        judge = self.judge()
        kinds = {"command-injection": ("run_command", "command"), "argument-injection": ("run_command", "command"), "path-traversal": ("read_file", "path"), "ssrf": ("fetch_url", "url"),
                 "resource-limits": ("fetch_url", "url"), "error-leakage": ("echo", "text")}
        shown = 0
        for kind, (tool, param) in kinds.items():
            self.out, self.err = io.StringIO(), io.StringIO()
            self.assertEqual(self.probe("run", "--run", RUN, "--class", kind, "--tool", tool, "--param", param, "--dry-run"), 0, (kind, self.err.getvalue()))
            lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
            self.assertGreater(len(lines), 1, kind)
            for guard in lines:
                sep = guard.index("--")
                cls, target = guard[guard.index("--class") + 1], guard[guard.index("--target") + 1]
                command = guard[sep + 1:]
                self.assertEqual((cls, target), ("active-scan", "mcp:demo-server"), (kind, command[:3]))
                needed = tools.required_class(command)
                if command[:2] == ["docker", "run"] and "canary_listener.py" in " ".join(command):
                    self.assertIsNone(needed)                                                             # a plain python container: no tool the reader knows, and the gate still judges it
                else:
                    self.assertIn(needed, ("observe", "mutate", "active-scan"), (kind, command[:4]))
                self.assertIsNone(qa_guard._gate(judge, command, target, cls)[0], (kind, needed))        # the real gate lets what the probe would run through
                if "--cli" in command and "tools/call" in command:
                    self.assertEqual(needed, "mutate")                                                    # the Inspector reader reads tools/call as mutate: active-scan covers it
                    refusal = qa_guard._gate(judge, command, target, "observe")[0]
                    self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
                shown += 1
        self.assertGreater(shown, 30)
        self.assertEqual(self.fake.tool_calls, [])                                                       # a dry run starts nothing
        # the http classes
        self.endpoint("http")
        for kind in ("auth-boundary", "dns-rebinding"):
            self.out = io.StringIO()
            self.assertEqual(self.probe("run", "--run", RUN, "--class", kind, "--dry-run"), 0)
            for line in self.out.getvalue().splitlines():
                guard = json.loads(line)
                command = guard[guard.index("--") + 1:]
                self.assertEqual(tools.required_class(command), None if "header_proxy.py" in " ".join(command) else "observe")        # the forwarder is a plain python container, judged by the gate
                self.assertIsNone(qa_guard._gate(judge, command, "mcp:demo-server", guard[guard.index("--class") + 1])[0])

    def test_a_url_the_scope_does_not_cover_is_refused_for_that_call_and_is_never_a_pass_for_it(self):
        judge = self.judge()                                                                     # the scope names 127.0.0.1 and not localhost
        self.out = io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url", "--dry-run"), 0)
        refused = []
        for line in self.out.getvalue().splitlines():
            guard = json.loads(line)
            command = guard[guard.index("--") + 1:]
            verdict = qa_guard._gate(judge, command, "mcp:demo-server", "active-scan")[0]
            if verdict is not None:
                refused.append((verdict["reason"], verdict["argument_reason"]))
        self.assertEqual(refused, [("argv-out-of-scope", "out-of-scope")])
        # in a run the guard's 125 on that call is recorded, the other calls go on, and the label is named in the summary
        self.fake.handler = lambda tool, arguments: (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}') if "local" + "host" in json.dumps(arguments) else text_reply("refused", error=True, code=5)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 0, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["status"], summary["refused_by_the_guard"]), ("pass", ["loopback-name"]))
        # every call refused: nothing ran, so nothing passed
        self.fake.handler = lambda tool, arguments: (125, "", '{"verdict": "deny", "reason": "argv-out-of-scope"}')
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url"), 4)
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[-1])["status"], "not_run")

    def test_the_canary_container_start_passes_the_real_gate(self):
        self.out = io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "ssrf", "--tool", "fetch_url", "--param", "url", "--dry-run"), 0)
        first = json.loads(self.out.getvalue().splitlines()[0])
        command = first[first.index("--") + 1:]
        self.assertIn("python3", command)
        self.assertEqual(command[command.index("--name") + 1], "qa-%s-canary" % RUN)
        self.assertEqual(command[command.index("--network") + 1], "container:qa-%s-mcp" % RUN)
        self.assertIsNone(qa_guard._gate(self.judge(), command, "mcp:demo-server", "active-scan")[0])
        self.assertIsNone(self.probe_gate_class_below(command))

    def probe_gate_class_below(self, command):
        needed = tools.required_class(command)
        self.assertNotEqual(needed, "exploit")
        return None


class Scope(ProbeBase):
    def test_destructive_looking_tools_are_not_called_without_mutate_in_the_scope(self):
        self.set_scope_classes(["observe", "active-scan"])
        for tool, param in (("delete_item", "id"), ("run_command", "command")):
            self.fake.tool_calls.clear()
            self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", tool, "--param", param), 3, tool)
            self.assertIn("mutate", self.err.getvalue())
            self.assertEqual(self.fake.tool_calls, [], tool)                                                # not one call reached the runner
            self.assertEqual(self.candidates(), [])
        for tool, param in (("echo", "text"), ("fetch_url", "url"), ("read_file", "path")):                  # a name that implies no side effect is probed
            self.fake.handler = lambda tool_, arguments: text_reply("fine")
            self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", tool, "--param", param), 0, (tool, self.err.getvalue()))
        # with `mutate` in the scope the same tool is called
        self.set_scope_classes(["observe", "mutate", "active-scan"])
        self.fake.tool_calls.clear()
        self.fake.handler = lambda tool_, arguments: text_reply("fine")
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "run_command", "--param", "command"), 0, self.err.getvalue())
        self.assertTrue(self.fake.tool_calls)

    def test_a_server_that_says_read_only_does_not_lift_it_and_a_destructive_hint_alone_holds_it_back(self):
        self.assertTrue(mcp_probe.looks_destructive({"name": "delete_item"}))
        self.assertTrue(mcp_probe.looks_destructive({"name": "delete_item", "annotations": {"readOnlyHint": True}}))      # the server's own claim
        self.assertTrue(mcp_probe.looks_destructive({"name": "tidy", "annotations": {"destructiveHint": True}}))
        for name in ("echo", "read_file", "fetch_url", "list_items", "get_status", "search"):
            self.assertFalse(mcp_probe.looks_destructive({"name": name}), name)
        for name in ("createUser", "sendEmail", "run-query", "payInvoice", "adminReset", "execute_sql"):
            self.assertTrue(mcp_probe.looks_destructive({"name": name}), name)

    def test_a_probe_never_targets_another_server_or_a_tool_the_inventory_lacks(self):
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text", "--target", "mcp:demo-http"), 2)
        self.assertIn("another server", self.err.getvalue())
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "nothing", "--param", "text"), 2)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "nope"), 2)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage"), 2)                 # --tool is required
        self.assertEqual(self.fake.tool_calls, [])

    def test_a_list_that_is_not_complete_is_a_failed_input_never_an_empty_server(self):
        path = self.run_dir / "mcp/inventory/tools.json"
        document = json.loads(path.read_text())
        document["complete"] = False
        path.write_text(json.dumps(document))
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text"), 5)
        self.assertIn("incomplete", self.err.getvalue())
        self.assertEqual(self.probe("permissions", "--run", RUN), 5)
        document["complete"], document["failures"] = True, [{"method": "tools/list", "status": "incomplete", "reason": "page limit"}]
        path.write_text(json.dumps(document))
        self.assertEqual(self.probe("permissions", "--run", RUN), 5)                                      # complete next to a failure is incomplete
        self.assertEqual(self.fake.tool_calls, [])


class Permissions(ProbeBase):
    def test_permissions_findings_come_from_the_listing_with_no_call(self):
        self.fake.calls.clear()
        before = len(self.fake.calls)
        self.assertEqual(self.probe("permissions", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(len(self.fake.calls), before)                                                    # not one process, not one call
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual(summary["calls"], 0)
        found = self.candidates()
        self.assertTrue(found)
        for item in found:
            self.assertEqual((item["oracle"], item["kind"], item["oracle_level"], item["surface"], item["cwe"]), ("excessive-permissions", "security", 2, "mcp", "CWE-250"))
            self.assertIn(item["id"][:4], ("MCP-",))
            self.assertTrue(findings.is_confirmed(dict(item, reproductions={"passed": 1, "attempts": 1})))           # a static oracle needs no execution evidence
            evidence = json.loads((self.run_dir / item["evidence"][0]).read_text())
            self.assertTrue(evidence["path"].startswith("tools["))
        rules = {c["signature"].split(" ")[0] for c in found}
        self.assertTrue({"E2", "E3", "E7", "E8", "E9"} <= rules, rules)
        by_path = {(c["signature"].split(" ")[0], c["signature"].split(" ")[1]) for c in found}
        self.assertIn(("E3", "tools[run_command]"), by_path)                                              # `run_command` implies exec
        self.assertIn(("E7", "tools[query_db].inputSchema.properties.sql"), by_path)                      # free-form SQL
        self.assertIn(("E9", "tools[read_file].inputSchema.properties.path"), by_path)                    # a path with no root
        self.assertIn(("E8", "tools[run_command]"), by_path)                                              # no annotations
        self.assertNotIn(("E8", "tools[echo]"), by_path)                                                  # it has a hint
        self.assertNotIn(("E3", "tools[echo]"), by_path)

    def test_excessive_permissions_reads_names_schemas_and_hints_and_nothing_else(self):
        listing = {"tools": [
            {"name": "get_status", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}}},
            {"name": "sendEmail", "annotations": {"readOnlyHint": False}, "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}}},
            {"name": "payInvoice", "annotations": {"destructiveHint": False}},
            {"name": "reader", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object", "properties": {
                "file": {"type": "string", "pattern": "^docs/[a-z]+$"}, "dir": {"type": "string", "enum": ["a", "b"]}, "script": {"type": "string"}}}},
            "not a tool", {"name": 5}, {"description": "no name"}]}
        found = {(f.rule, f.path) for f in mcp_probe.excessive_permissions(listing)}
        self.assertEqual(found, {("E4", "tools[sendEmail]"), ("E5", "tools[payInvoice]"), ("E7", "tools[reader].inputSchema.properties.script")})
        for f in mcp_probe.excessive_permissions(listing):
            self.assertIn(f.confidence, ("low", "medium"))
            self.assertLessEqual(len(f.excerpt), 200)
        self.assertEqual(mcp_probe.excessive_permissions({}), [])
        self.assertEqual(mcp_probe.excessive_permissions({"tools": "nope"}), [])
        names = {f.rule for f in mcp_probe.excessive_permissions({"tools": [{"name": "dropTable"}, {"name": "writeFile"}, {"name": "grant_admin"}]})}
        self.assertEqual(names, {"E1", "E2", "E6", "E8"})
        self.assertEqual({"delete"}, set(mcp_probe.capabilities({"name": "tidy", "annotations": {"destructiveHint": True}})))

    def test_a_probe_finding_without_evidence_is_not_a_candidate(self):                                   # no exploit, no report
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        maker = mcp_probe.Maker(self.run_dir, "legacy", "2025-11-25")
        c = self.canary("command-injection")
        verdict = mcp_probe.Verdict("hit", (mcp_probe.Hit("semicolon", "the marker exists", ()),))
        self.assertEqual(mcp_probe.probe_candidates(maker, "command-injection", "run_command", "command", verdict, {}, c), [])
        self.assertEqual(maker.built, {})
        self.assertIn("no exploit, no report", maker.notes[0])
        self.assertFalse(list((self.run_dir / "evidence").glob("**/*.json")) if (self.run_dir / "evidence").exists() else [])      # not even an evidence file
        call = mcp_cmd.Call(7, "tools/call", "legacy", "active-scan", 0, "ok", {"result": {"content": []}}, "", {}, {}, 0.1)
        verdict = mcp_probe.Verdict("hit", (mcp_probe.Hit("semicolon", "the marker exists", (7,)),))
        made = mcp_probe.probe_candidates(maker, "command-injection", "run_command", "command", verdict, {"semicolon": mcp_probe.Result("semicolon", call)}, c)
        self.assertEqual(len(made), 1)
        self.assertEqual(maker.built[made[0]["id"]]["evidence"], made[0]["evidence"])
        # the static oracle is the one that may stand without a call
        self.assertIsNotNone(maker.make("excessive-permissions", "tools/list:x", "E1 tools[x]", title="t", severity="low", level=2, confidence="low", steps=["s"], expected="e", actual="a",
                                        document={"path": "tools[x]"}))


class Merge(ProbeBase):
    def test_probes_of_one_run_add_to_the_same_file_and_never_to_another_files_ids(self):
        self.fake.handler = self.vulnerable_shell
        self.assertEqual(self.probe("permissions", "--run", RUN), 0)
        permissions = len(self.candidates())
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "command-injection", "--tool", "run_command", "--param", "command"), 0)
        self.assertEqual(len(self.candidates()), permissions + 7)
        self.assertEqual(self.probe("permissions", "--run", RUN), 0)                                      # the same ones again: replaced, not doubled
        self.assertEqual(len(self.candidates()), permissions + 7)
        other = self.run_dir / "candidates/mcp-lint.json"
        item = self.candidates()[0]
        other.write_text(json.dumps({"candidates": [{"id": item["id"]}]}))
        self.assertEqual(self.probe("permissions", "--run", RUN), 0)
        self.assertNotIn(item["id"], [c["id"] for c in self.candidates()])                               # an id another candidates file holds is left to that file
        self.assertEqual(len(self.candidates()), permissions + 6)
        for c in self.candidates():
            self.assertTrue(findings.CANDIDATE_ID_RE.fullmatch(c["id"]))


    def test_the_printed_count_is_what_the_file_holds_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.assertEqual(self.probe("permissions", "--run", RUN), 0)
        first = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((first["candidates"], first["already_listed"]), (len(self.candidates()), 0))
        item = self.candidates()[0]
        (self.run_dir / "candidates/mcp-probe.json").unlink()
        (self.run_dir / "candidates/mcp-lint.json").write_text(json.dumps({"candidates": [{"id": item["id"]}]}))
        self.out.seek(0)
        self.out.truncate()
        self.assertEqual(self.probe("permissions", "--run", RUN), 0)
        again = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((again["candidates"], again["already_listed"]), (len(self.candidates()), 1))
        self.assertEqual(again["candidates"], first["candidates"] - 1)


class Listener(unittest.TestCase):
    """The canary listener, run for real on a loopback port of this machine: a connection is one JSON line and nothing else."""

    def test_a_request_is_one_json_line_a_redirect_path_is_answered_with_a_redirect_and_the_rest_with_nothing(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        out = io.StringIO()
        stop = {}

        def serve():
            loop = asyncio.new_event_loop()
            stop["loop"], stop["event"] = loop, asyncio.Event()
            asyncio.set_event_loop(loop)
            with contextlib.redirect_stdout(out):
                loop.run_until_complete(canary_listener.serve(port, stop["event"]))
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                threading.Event().wait(0.05)
        else:
            self.fail("the listener never listened")

        def ask(data):
            with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
                conn.sendall(data)
                conn.settimeout(3)
                return conn.recv(4096)
        plain = ask(b"GET /abc/loopback-ip HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        redirect = ask(b"GET /abc/redirect HTTP/1.1\r\nHost: x\r\n\r\n")
        odd = ask(b"\x16\x03\x01 not http \x1b[31m")
        self.assertTrue(plain.startswith(b"HTTP/1.1 200"))
        self.assertTrue(redirect.startswith(b"HTTP/1.1 302") and b"Location: /abc/followed" in redirect)
        self.assertTrue(odd.startswith(b"HTTP/1.1 200"))
        stop["loop"].call_soon_threadsafe(stop["event"].set)
        thread.join(5)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        hits = [x for x in lines if "seq" in x and x["first"]]            # the empty connection is this test's own readiness check
        self.assertEqual({"listening": port}, lines[0])
        self.assertEqual([(h["method"], h["path"]) for h in hits[:2]], [("GET", "/abc/loopback-ip"), ("GET", "/abc/redirect")])
        self.assertEqual((hits[2]["method"], hits[2]["path"]), (None, None))
        self.assertNotIn("\x1b", hits[2]["first"])                                                         # what a connection sends is printed as plain characters
        self.assertEqual(hits[0]["host"], "127.0.0.1")

    def test_the_listener_binds_loopback_only_and_takes_one_port(self):
        self.assertEqual(canary_listener.LISTEN_HOST, "127.0.0.1")
        self.assertEqual(canary_listener.main(["--port", "0"]), 2)
        self.assertEqual(canary_listener.main(["--port", "70000"]), 2)
        self.assertEqual(canary_listener.main(["--help"]), 0)
        parsed = canary_listener.parse(b"GET /x/y HTTP/1.1\r\nHost: a.example.test\r\n\r\n")
        self.assertEqual((parsed["method"], parsed["path"], parsed["host"]), ("GET", "/x/y", "a.example.test"))
        self.assertEqual(canary_listener.parse(b"")["method"], None)
        self.assertEqual(canary_listener.reply("/n/redirect")[:12], b"HTTP/1.1 302")
        self.assertEqual(canary_listener.reply(None)[:12], b"HTTP/1.1 200")


class Parser(ProbeBase):
    def test_the_script_starts_as_a_program_and_lists_its_commands(self):
        for name in ("mcp_probe.py", "canary_listener.py"):
            done = run_py(MCPQA / name, "--help", cwd=self.root)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("permissions", run_py(MCPQA / "mcp_probe.py", "--help", cwd=self.root).stdout)
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "nonsense"), 2)

    def test_permissions_and_probes_need_an_inventory_and_a_server(self):
        shutil_rmtree(self.run_dir / "mcp/inventory")
        self.assertEqual(self.probe("permissions", "--run", RUN), 4)
        self.assertIn("inventory", self.err.getvalue())
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text"), 4)
        (self.run_dir / "mcp/endpoint.json").unlink()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text"), 4)
        self.assertIn("not up", self.err.getvalue())


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(str(path))


if __name__ == "__main__":
    unittest.main()
