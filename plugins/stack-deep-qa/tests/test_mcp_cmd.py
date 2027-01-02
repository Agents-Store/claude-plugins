"""Plan 5, task 7: `mcp_cmd.py`, the bridge to the server under test, the Inspector inventory, a single call, the conformance suite and the teardown.

No test starts Docker or Node: the `RUNNER` seam answers what the guard command would have run, and every command is read as an argument list. The builders are fed to the real guard
reader (`tools.required_class`) and the real gate (`qa_guard._gate`), never to a fake judge."""
from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import re
import shutil
import stat
import sys
import time
import types
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import cmdkit
import mcp_cmd
import mcp_results
import paths
import provision
import qa_guard
import scope_yaml
import secrets_scrub
import target_run
import termtext
import tools
from provision import Mount
from scope import _DRAFT_HEADER
from test_target_run import fixture_lock, install_fake_tools

RUN = "20261204-101500-abcd"
IMAGE_ID = "sha256:" + "ab" * 32
FIXTURES_MCP = FIXTURES / "mcp"
DEMO_URL = "http://demo.example.test/mcp"
LOOP = "http://%s:%d/mcp" % ("127.0.0.1", mcp_cmd.BRIDGE_PORT)
SECRET = "demo-secret-value-7"
HOME_ROOT = "/" "home/someone"
NODE_BIN = "/" "opt/node/bin/node"
BIDI = chr(0x202e)
CLASSES = ["observe", "mutate", "active-scan"]


def fixture(name):
    return (FIXTURES_MCP / name).read_text(encoding="utf-8")


def scope_text(extra=()):
    doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [],
           "targets": [{"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": CLASSES, "run": ["node", "server.js"], "service": "shop"},
                       {"id": "mcp-web", "kind": "mcp", "match": "demo-http", "env": "local", "classes": CLASSES, "transport": "http", "service": "shop", "port": 3000},
                       {"id": "local-ip", "kind": "host", "match": "127.0.0.1", "env": "local", "classes": CLASSES}, *extra]}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)


def inspector_reply(payload, code=0, err=""):
    return code, json.dumps(payload), err


class FakeRunner:
    """Answers the guard command and the plain docker calls of the wrapper; remembers all of them."""

    def __init__(self, test):
        self.test = test
        self.calls = []
        self.probe = (0, "", "")
        self.start = (0, "c0ffee123456\n", "")
        self.state = (0, "true 0\n", "")
        self.logs = (0, "", "")
        self.replies = {"initialize": [inspector_reply(json.loads(fixture("inspector-initialize.json")))],
                        "tools/list": [inspector_reply(json.loads(fixture("inspector-tools-list.json")))],
                        "resources/list": [inspector_reply({"result": {"resources": []}})],
                        "resources/templates/list": [inspector_reply({"result": {"resourceTemplates": []}})],
                        "prompts/list": [inspector_reply({"result": {"prompts": []}})]}
        self.checks = json.loads(fixture("conformance-checks.json"))
        self.conformance = (0, "", "")

    def inner(self):
        return [call for call, _kw in self.calls if call[0] == sys.executable and "--" in call]

    def commands(self):
        return [c[c.index("--") + 1:] for c in self.inner()]

    def inspector_methods(self):
        return [c[c.index("--method") + 1] for c in self.commands() if "--cli" in c]

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[0] == sys.executable and "--" in argv:
            cmd = argv[argv.index("--") + 1:]
            if "--cli" in cmd:
                queue = self.replies[cmd[cmd.index("--method") + 1]]
                return queue.pop(0) if len(queue) > 1 else queue[0]
            if "--version" in cmd:
                return self.probe
            if any(word.endswith("/mcp-proxy") for word in cmd):
                return self.start
            if "--requirements" in cmd:
                source = next(w.split(":")[0] for w in cmd if w.endswith(":/out:rw"))
                folder = Path(source) / "results" / "server-tools-list-2026-12-13T10-00-00-000Z"
                folder.mkdir(parents=True)
                (folder / "checks.json").write_text(json.dumps(self.checks))
                return self.conformance
            return 0, "", ""
        if argv[:3] == ["docker", "image", "inspect"]:
            return 0, "", ""
        if argv[:2] == ["docker", "ps"]:
            return 0, "abcdef123456\n", ""
        if argv[:2] == ["docker", "inspect"] and "{{.Image}}" in argv:
            return 0, IMAGE_ID + "\n", ""
        if argv[:2] == ["docker", "inspect"]:
            return self.state
        if argv[:2] == ["docker", "logs"]:
            return self.logs
        return 0, "", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.tools_env = install_fake_tools(self, self.lock)
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "server.js": "// demo\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [], "services": {"shop": {"3000": 49153}}}))
        confirm_scope(self.root, RUN)
        self.fake = FakeRunner(self)
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(mcp_cmd, "RUNNER", self.fake).start()
        mock.patch.object(mcp_cmd, "SLEEP", lambda _s: None).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.dict(os.environ, self.tools_env).start()
        self.out = io.StringIO()
        self.err = io.StringIO()

    def main(self, *args):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return mcp_cmd.main(["--root", str(self.root), *args])

    def last_json(self):
        return json.loads(self.out.getvalue().strip().splitlines()[-1])

    def endpoint(self, transport="stdio"):
        container = "qa-%s-%s" % (RUN, "mcp" if transport == "stdio" else "fwd")
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint(LOOP, transport, container, "mcp:demo-server", "legacy" if transport == "stdio" else None))

    def judge(self):
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)

    def node(self, tool, words, network=None, **kw):
        return provision.node_argv(tool, words, lock=self.lock, environ=self.tools_env, network=network or "container:qa-%s-mcp" % RUN, name=provision.node_name(RUN, tool), **kw)

    def calls(self):
        folder = self.run_dir / "mcp/calls"
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"), key=lambda p: int(p.stem))]


class Builders(Base):
    def test_inspector_env_uses_the_memory_store_and_scratch_paths(self):
        env = mcp_cmd.inspector_env("/qa/home")
        self.assertEqual(env, {"MCP_INSPECTOR_SECRET_STORE": "memory", "MCP_STORAGE_DIR": "/qa/home/storage", "MCP_INSPECTOR_OAUTH_STATE_PATH": "/qa/home/oauth-state.json",
                               "MCP_INSPECTOR_PERSIST_TOKENS": "none", "MCP_AUTO_OPEN_ENABLED": "false", "HOME": "/qa/home", "DO_NOT_TRACK": "1"})
        with mock.patch.dict(os.environ, {"MCP_INSPECTOR_OAUTH_STATE_PATH": HOME_ROOT + "/state.json", "MCP_STORAGE_DIR": HOME_ROOT + "/store"}):
            again = mcp_cmd.inspector_env("/tmp/s")
        self.assertEqual((again["MCP_INSPECTOR_OAUTH_STATE_PATH"], again["MCP_STORAGE_DIR"]), ("/tmp/s/oauth-state.json", "/tmp/s/storage"))     # an inherited path never wins
        for bad in ("relative", "/a/../b", "/a b", ""):
            with self.assertRaises(ValueError, msg=bad):
                mcp_cmd.inspector_env(bad)
        # through the runner: the host's own value never reaches the container, and the name the runner calls secret-like goes by name
        fixed, named = mcp_cmd.split_env(env)
        self.assertEqual(named, {"MCP_INSPECTOR_SECRET_STORE": "memory"})
        self.assertNotIn("HOME", fixed)
        self.assertNotIn("DO_NOT_TRACK", fixed)
        argv = self.node("inspector", mcp_cmd.inspector_argv(LOOP, "initialize", era="auto"), env=fixed, env_names=sorted(named))
        pairs = [argv[i + 1] for i, word in enumerate(argv) if word == "-e"]
        self.assertIn("MCP_INSPECTOR_OAUTH_STATE_PATH=/qa/home/oauth-state.json", pairs)
        self.assertIn("MCP_INSPECTOR_SECRET_STORE", pairs)                                                  # by name: the value is in the environment of the guard child
        self.assertFalse([p for p in pairs if "someone" in p])

    def test_inspector_argv_is_pinned_json_and_has_a_connect_timeout(self):
        self.assertEqual(mcp_cmd.inspector_argv(DEMO_URL, "tools/list", era="legacy"),
                         ["--cli", "--transport", "http", "--server-url", DEMO_URL, "--method", "tools/list", "--protocol-era", "legacy", "--format", "json", "--connect-timeout", "15000"])
        words = mcp_cmd.inspector_argv(DEMO_URL, "tools/call", era="modern", tool="echo", args_json='{"k":"v"}', strict=True)
        self.assertEqual(words[:2], ["--cli", "--transport"])                                                # `--cli` is first: the launcher's default is the web interface
        self.assertEqual(words[words.index("--tool-name") + 1], "echo")
        self.assertEqual(words[words.index("--tool-args-json") + 1], '{"k":"v"}')
        self.assertEqual(words[-1], "--strict")
        for bad in (dict(method="tools/delete"), dict(method="TOOLS/LIST"), dict(method=""), dict(era="fast"), dict(url="file:///etc/passwd"), dict(url="http://u:p@x.example.test/mcp"),
                    dict(tool="a b"), dict(tool="x;id"), dict(args_json="[1]"), dict(args_json="not json"), dict(args_json='{"a": "' + "$" + '(id)"}'), dict(cursor="a b"), dict(uri="x y")):
            kw = dict(url=DEMO_URL, method="tools/call", era="auto", tool=None, args_json=None, cursor=None, uri=None)
            kw.update(bad)
            with self.assertRaises(ValueError, msg=bad):
                mcp_cmd.inspector_argv(kw.pop("url"), kw.pop("method"), **kw)

    def test_era_of_reads_the_dated_revision(self):
        self.assertEqual(mcp_cmd.era_of("2026-07-28"), "modern")
        for old in ("2025-11-25", "2025-06-18", "2024-11-05"):
            self.assertEqual(mcp_cmd.era_of(old), "legacy")
        for bad in ("", "latest", "2026-7-28", None, 3):
            with self.assertRaises(ValueError, msg=bad):
                mcp_cmd.era_of(bad)

    def test_classify_exit_maps_every_documented_code(self):                             # TOOLS5 3.2: the last stderr line is the envelope
        expected = {0: "ok", 1: "error", 2: "no_app", 3: "auth", 4: "unreachable", 5: "tool_error", 6: "strict", 7: "verdict", 8: "verdict", 9: "verdict", 10: "verdict",
                    11: "rate_limited", 12: "guard_refused", 13: "nothing_to_verify", 14: "stdio_down", 15: "unknown", 99: "unknown", -1: "unknown"}
        for code, name in expected.items():
            self.assertEqual(mcp_cmd.classify_exit(code, ""), name, code)
            self.assertEqual(mcp_cmd.classify_exit(code, '{"error":"x","exit":%d}' % code), name, code)
        self.assertEqual(mcp_cmd.envelope('noise\n{"error":"tool_error","exit":5}\n\n'), {"error": "tool_error", "exit": 5})
        self.assertIsNone(mcp_cmd.envelope('{"error":"x"}\nplain last line'))
        self.assertIsNone(mcp_cmd.envelope(""))
        self.assertEqual(mcp_cmd.classify_exit(4, '{"error":"UnsupportedProtocolVersion","code":-32022}'), "era_mismatch")
        self.assertEqual(mcp_cmd.classify_exit(1, '{"error":{"code":-32022,"message":"x"}}'), "era_mismatch")
        self.assertEqual(mcp_cmd.classify_exit(5, '{"error":"x","data":{"code":-32022,"supported":["2025-11-25"]}}'), "era_mismatch")
        for text in ('{"error":"UnsupportedProtocolVersion"}', '{"error":"server/discover failed"}', '{"error":"x -32022 y","code":-32000}', '{"code":"-32022"}', '{"code":true}',
                     '{"error":"unsupported protocol version","message":"-32022"}', 'UnsupportedProtocolVersion -32022 {"error":"x"}'):
            self.assertNotEqual(mcp_cmd.classify_exit(4, text), "era_mismatch", text)                       # words are a server's text; only the structured code counts
        self.assertEqual(mcp_cmd.classify_exit(0, '{"code":-32022}'), "ok")                                   # an exit of 0 is never a mismatch
        self.assertEqual(mcp_cmd.classify_exit(3, '{"error":"auth_required"}'), "auth")

    def test_a_misspelled_inspector_flag_warning_fails_the_step(self):
        warning = "warning: --tool-agr was passed to the server; did you mean --tool-arg?\n"
        self.assertEqual(mcp_cmd.classify_exit(0, warning), "misspelled_flag")                  # the Inspector exits 0
        self.assertEqual(mcp_cmd.classify_exit(0, "fine\n"), "ok")
        self.assertEqual(mcp_cmd.classify_exit(5, warning + '{"error":"x"}'), "misspelled_flag")
        # and a run stops on it: the inventory is a failed run
        self.endpoint()
        self.fake.replies["initialize"] = [inspector_reply(json.loads(fixture("inspector-initialize.json")), 0, warning)]
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertEqual(self.last_json()["result"], "misspelled_flag")
        self.assertEqual(self.notes[-1][1]["status"], "failed")

    def test_the_recorded_initialize_answers_of_a_server_that_speaks_both_eras_read_as_each_era(self):          # FastMCP 4.2.9 behind mcp-proxy 6.11.8, Inspector 2.19.0 (task 19)
        for name, version, era in (("inspector-initialize-auto.json", "2026-07-28", "modern"), ("inspector-initialize-legacy.json", "2025-11-25", "legacy")):
            answer = json.loads((FIXTURES / "mcp/live" / name).read_text())
            self.assertEqual(set(answer), {"result"})                                           # the Inspector wraps the answer in `result`, as the hand-made fixture of Task 7 does
            self.assertEqual(answer["result"]["protocolVersion"], version, name)
            self.assertEqual(mcp_cmd.era_of(answer["result"]["protocolVersion"]), era)
            self.assertEqual(answer["result"]["serverInfo"], {"name": "acme-clean", "version": "4.2.9"})
            self.assertTrue({"tools", "resources", "prompts"} <= set(answer["result"]["capabilities"]))
        listing = json.loads((FIXTURES / "mcp/live/inspector-tools-list.json").read_text())
        self.assertEqual(sorted(t["name"] for t in listing["result"]["tools"]), ["echo", "lookup_order", "total"])
        self.assertTrue(all(t["inputSchema"]["type"] == "object" for t in listing["result"]["tools"]))
        counter = (FIXTURES / "mcp/live/starts-counter.txt").read_text().splitlines()
        self.assertEqual(len(counter), 2)                                                       # one start per bridge (`up`, then `up --upstream modern` after `down`), after more than a dozen Inspector calls of every era
        self.assertTrue(all(line.startswith("start pid=") for line in counter))

    def test_conformance_argv_names_the_requirement_set_and_the_results_folder(self):
        words = mcp_cmd.conformance_argv(LOOP, "2026-07-28")
        self.assertEqual(words, ["server", "--url", LOOP, "--requirements", "2026-07-28", "--output-dir", mcp_cmd.RESULTS_DIR])
        for bad in (("latest", None), ("2025-11-25", "a b"), ("2025-11-25", "../x"), ("2025-11-25", "UP")):
            with self.assertRaises(ValueError, msg=bad):
                mcp_cmd.conformance_argv(LOOP, *bad)

    def test_every_flag_of_the_conformance_command_is_one_the_real_suite_lists(self):          # the help of `conformance server` at 0.2.0-alpha.12, recorded live (task 19)
        help_text = (FIXTURES / "mcp/live/conformance-server-help.txt").read_text()
        flags = [w for w in mcp_cmd.conformance_argv(LOOP, "2026-07-28") if w.startswith("--")]
        for flag in flags:
            self.assertRegex(help_text, r"(?m)^\s+(?:-\w, )?%s\b" % re.escape(flag), flag)
        self.assertNotRegex(help_text, r"--output\s+<")                                    # `--output json` does not exist: only `--output-dir`
        self.assertRegex(help_text, r"-o, --output-dir <path>\s+Save results to this directory")

    def test_a_scenario_is_refused_because_the_real_suite_refuses_it_with_a_requirement_set(self):
        recorded = (FIXTURES / "mcp/live/conformance-requirements-with-scenario.txt").read_text()
        self.assertIn("--requirements cannot be combined with --scenario", recorded)
        with self.assertRaises(ValueError) as caught:
            mcp_cmd.conformance_argv(LOOP, "2026-07-28", "tools-list")
        self.assertIn("cannot be combined", str(caught.exception))
        self.endpoint()
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28", "--scenario", "tools-list"), 2)
        self.assertEqual(self.fake.commands(), [])                                                # nothing was started
        self.assertIn("cannot be combined", self.err.getvalue())

    def test_a_data_value_is_never_recorded_in_a_call_file_argv(self):
        words = mcp_cmd.inspector_argv(DEMO_URL, "tools/call", era="legacy", tool="echo", args_json='{"text":"%s"}' % SECRET, cursor="abc")
        shown = mcp_cmd.redact_argv(words)
        self.assertNotIn(SECRET, json.dumps(shown))
        self.assertNotIn(DEMO_URL, shown)
        self.assertIn("echo", shown)                                                            # the tool's name stays: it says what was called
        self.assertEqual(shown[shown.index("--method") + 1], "tools/call")
        self.assertEqual(mcp_cmd.redact_argv(["--cli", "--uri=file:///x"]), ["--cli", "--uri=<value>"])


class GuardReads(Base):
    """The real argv builders through the real `provision.node_argv`, read by the real guard (PF-23): nothing stands in for the Inspector's command."""

    def test_each_list_method_reads_observe_and_tools_call_reads_mutate(self):
        judge = self.judge()
        for era in ("auto", "legacy", "modern"):
            for method in ("initialize",) + mcp_cmd.LIST_METHODS:
                for extra in ({}, {"cursor": "eyJwYWdlIjoyfQ=="}):
                    words = mcp_cmd.inspector_argv(LOOP, method, era=era, **extra)
                    argv = self.node("inspector", words)
                    self.assertEqual(tools.inspector_class(words), "observe", (method, extra))
                    self.assertEqual(tools.required_class(argv), "observe", (method, extra))
                    self.assertIsNone(qa_guard._gate(judge, argv, "mcp:demo-server", "observe")[0], (method, extra))
        for method, kw in (("resources/read", {"uri": "demo://a"}), ("prompts/get", {"prompt": "p", "prompt_args": ["k=v"]})):
            argv = self.node("inspector", mcp_cmd.inspector_argv(LOOP, method, era="legacy", **kw))
            self.assertEqual(tools.required_class(argv), "observe", method)
        call = self.node("inspector", mcp_cmd.inspector_argv(LOOP, "tools/call", era="legacy", tool="echo", args_json='{"text":"hi"}'))
        self.assertEqual(tools.required_class(call), "mutate")
        refusal = qa_guard._gate(judge, call, "mcp:demo-server", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        self.assertIsNone(qa_guard._gate(judge, call, "mcp:demo-server", "mutate")[0])
        strict = self.node("inspector", mcp_cmd.inspector_argv(LOOP, "tools/list", era="legacy", strict=True))
        self.assertEqual(tools.required_class(strict), "observe")                                # `--strict` is a known flag: it reads nothing and writes nothing

    def test_conformance_reads_active_scan_and_the_bridge_mutate(self):
        judge = self.judge()
        scan = self.node("conformance", mcp_cmd.conformance_argv(LOOP, "2026-07-28"), mounts=[Mount(self.make_folder("conformance/1"), "/out", "rw")], workdir="/out", root=self.root)
        self.assertEqual(tools.required_class(scan), "active-scan")
        refusal = qa_guard._gate(judge, scan, "mcp:demo-server", "mutate")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))
        self.assertIsNone(qa_guard._gate(judge, scan, "mcp:demo-server", "active-scan")[0])
        launch = target_run.launch_of(qa_guard.need_scope(self.root), "mcp:demo-server", root=self.root)
        mounts = provision.node_mounts(self.lock, self.tools_env, [mcp_cmd.PROXY])
        bridge = target_run.argv(launch, [], root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"), tool_mounts=mounts, detach=True, image=IMAGE_ID,
                                 command=mcp_cmd.bridge_command(launch, self.lock), scratch=self.make_folder("target"), environ=self.tools_env)
        self.assertEqual(tools.required_class(bridge), "mutate")
        self.assertEqual(qa_guard._gate(judge, bridge, "mcp:demo-server", "observe")[0]["required_class"], "mutate")
        self.assertIsNone(qa_guard._gate(judge, bridge, "mcp:demo-server", "mutate")[0])

    def make_folder(self, relative):
        folder = self.run_dir / "mcp" / relative
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_an_unknown_method_or_flag_is_never_observe_through_the_real_builder(self):
        base = mcp_cmd.inspector_argv(LOOP, "tools/list", era="legacy")
        for method in ("tools/delete", "sampling/createMessage", "logging/setLevel", "", "TOOLS/LIST"):
            words = list(base)
            words[words.index("--method") + 1] = method
            self.assertEqual(tools.inspector_class(words), "mutate", method)
            self.assertEqual(tools.required_class(self.node("inspector", words)), "mutate", method)
        self.assertEqual(tools.inspector_class(base + ["--tool-agr", "x"]), "mutate")


class Bridge(Base):
    def test_bridge_binds_loopback_only_in_its_own_namespace(self):
        code = self.main("up", "--run", RUN, "--target", "mcp:demo-server")
        self.assertEqual(code, 0, self.err.getvalue())
        bridge = next(c for c in self.fake.commands() if any(w.endswith("/mcp-proxy") for w in c))
        self.assertEqual(bridge[bridge.index("--network") + 1], "none")                                  # the target's container has no network of its own
        self.assertIn("--name=qa-%s-mcp" % RUN, bridge)
        after = bridge[bridge.index("--host"):]
        self.assertEqual(after[:6], ["--host", "127.0.0.1", "--port", str(mcp_cmd.BRIDGE_PORT), "--server", "stream"])
        self.assertEqual(after[6:8], ["--upstreamProtocol", "legacy"])                                  # never `auto`: it may spawn the target twice
        self.assertEqual(after[8:], ["--", "node", "server.js"])                                          # the target's own run, after the separator
        self.assertEqual(sum(1 for w in bridge if w in ("--host", "-p", "--publish")), 1)                 # no published port
        self.assertNotIn("--net=host", bridge)
        self.assertIn("-d", bridge)
        endpoint = json.loads((self.run_dir / "mcp/endpoint.json").read_text())
        self.assertEqual((endpoint["url"], endpoint["transport"], endpoint["container"]), (LOOP, "stdio", "qa-%s-mcp" % RUN))
        self.assertEqual(mcp_cmd.read_endpoint(self.run_dir, RUN).netns, "container:qa-%s-mcp" % RUN)
        # the Node tools join that namespace and no other
        self.fake.calls.clear()
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        for command in self.fake.commands():
            self.assertEqual(command[command.index("--network") + 1], "container:qa-%s-mcp" % RUN)
            self.assertEqual(command[command.index("--name") + 1], "qa-%s-node-inspector" % RUN)
        self.fake.calls.clear()
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2025-11-25"), 0, self.err.getvalue())
        self.assertEqual(self.fake.commands()[0][self.fake.commands()[0].index("--network") + 1], "container:qa-%s-mcp" % RUN)
        # and the namespace is checked by name: a Node tool of another run, or another container, is refused
        for network in ("container:qa-%s-mcp" % "20261204-101501-beef", "container:qa-%s-pub" % RUN, "host", "bridge"):
            with self.assertRaises(ValueError, msg=network):
                provision.node_argv("inspector", ["--cli"], lock=self.lock, environ=self.tools_env, network=network, name=provision.node_name(RUN, "inspector"))

    def test_the_bridge_container_carries_the_hardening_of_the_runner(self):
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 0, self.err.getvalue())
        bridge = next(c for c in self.fake.commands() if any(w.endswith("/mcp-proxy") for w in c))
        for part in ("--read-only", "--cap-drop", "no-new-privileges", "--pids-limit", "--memory"):
            self.assertIn(part, bridge)
        self.assertNotIn("--privileged", bridge)
        self.assertEqual(bridge[bridge.index("--entrypoint=" + NODE_BIN):][:1], ["--entrypoint=" + NODE_BIN])
        mounts = [bridge[i + 1] for i, w in enumerate(bridge) if w == "-v"]
        self.assertTrue(any(m.endswith(":/scratch:rw") for m in mounts))
        self.assertEqual([m for m in mounts if ":rw" in m], [m for m in mounts if m.endswith(":/scratch:rw")])      # the scratch folder is the only writable mount
        scratch = [m for m in mounts if m.endswith(":/scratch:rw")][0].split(":")[0]
        self.assertEqual(Path(scratch), self.run_dir / "mcp/target")                                    # a subfolder, never the surface folder
        self.assertEqual([p.name for p in (self.run_dir / "mcp").iterdir() if p.name != "target"], ["endpoint.json"])

    def test_the_target_is_started_through_the_guard_at_mutate_and_the_probe_at_observe(self):
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 0, self.err.getvalue())
        guards = self.fake.inner()
        classes = [g[g.index("--class") + 1] for g in guards]
        self.assertEqual(classes, ["observe", "mutate"])
        self.assertEqual({g[g.index("--target") + 1] for g in guards}, {"mcp:demo-server"})
        self.assertEqual({g[g.index("--surface") + 1] for g in guards}, {"mcp"})

    def test_a_musl_image_is_unsupported_with_a_message(self):
        self.fake.probe = (123, "", "docker: Error response from daemon: exec %s: no such file or directory" % NODE_BIN)
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 4)
        message = self.err.getvalue()
        self.assertIn("glibc", message)
        self.assertIn("musl", message)
        self.assertIn("transport: http", message)
        self.assertIn("no such file or directory", message)
        self.assertFalse((self.run_dir / "mcp/endpoint.json").exists())
        self.assertEqual(len(self.fake.inner()), 1)                                                     # the bridge was never started
        text = fixture("bridge-startup.txt")
        self.assertIn("no such file or directory", text)

    def test_a_guard_refusal_of_the_probe_is_not_called_unsupported(self):
        self.fake.probe = (125, "", '{"verdict": "deny", "reason": "out-of-scope"}')
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 125)
        self.assertNotIn("musl", self.err.getvalue())

    def test_a_bridge_that_exits_at_once_is_a_failed_start_with_its_log(self):
        self.fake.state = (0, "false 1\n", "")
        self.fake.logs = (0, "Error: cannot find module server.js", "")
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 4)
        self.assertIn("exited at once", self.err.getvalue())
        self.assertIn("cannot find module", self.err.getvalue())
        self.assertFalse((self.run_dir / "mcp/endpoint.json").exists())

    def test_a_name_already_in_use_says_to_take_the_run_down_first(self):
        self.fake.start = (123, "", "docker: Error response from daemon: Conflict. The container name is already in use")
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 4)
        self.assertIn("mcp_cmd.py down", self.err.getvalue())

    def test_up_reads_the_era_an_inventory_found_instead_of_asking_the_proxy_to_probe_again(self):
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server", "--dry-run"), 0)
        first = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(first[1][first[1].index("--upstreamProtocol") + 1], "legacy")
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint(LOOP, "stdio", "qa-%s-mcp" % RUN))
        folder = self.run_dir / "mcp/inventory"
        folder.mkdir(parents=True)
        (folder / "initialize.json").write_text(json.dumps({"era": "modern", "protocol_version": "2026-07-28"}))
        self.out = io.StringIO()
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server", "--dry-run"), 0)
        second = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(second[1][second[1].index("--upstreamProtocol") + 1], "modern")
        self.out = io.StringIO()
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server", "--dry-run", "--upstream", "legacy"), 0)
        self.assertEqual(json.loads(self.out.getvalue().splitlines()[1])[json.loads(self.out.getvalue().splitlines()[1]).index("--upstreamProtocol") + 1], "legacy")

    def test_up_never_asks_the_proxy_to_probe_the_era_itself(self):                                  # PF-34: `auto` may spawn a stdio target twice
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            mcp_cmd.build_parser().parse_args(["up", "--run", RUN, "--target", "mcp:demo-server", "--upstream", "auto"])
        with self.assertRaises(ValueError):
            mcp_cmd.bridge_command(target_run.launch_of(qa_guard.need_scope(self.root), "mcp:demo-server", root=self.root), self.lock, upstream="auto")
        for extra, want in (((), "legacy"), (("--upstream", "modern"), "modern"), (("--upstream", "legacy"), "legacy")):
            self.fake.calls.clear()
            self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server", *extra), 0, self.err.getvalue())
            bridge = next(c for c in self.fake.commands() if any(w.endswith("/mcp-proxy") for w in c))
            self.assertEqual(bridge[bridge.index("--upstreamProtocol") + 1], want)
            self.assertNotIn("auto", bridge)
            self.assertEqual(mcp_cmd.read_endpoint(self.run_dir, RUN).upstream, want)

    def test_an_http_target_is_reached_through_the_forwarder_and_nothing_is_started(self):
        with mock.patch.object(mcp_cmd.scanrun.sandbox, "published_ports", lambda root, run: frozenset({49153})):
            self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-http"), 0, self.err.getvalue())
        summary = self.last_json()
        self.assertEqual((summary["transport"], summary["started"], summary["url"]), ("http", False, "http://%s:49153/mcp" % "127.0.0.1"))
        self.assertEqual(self.fake.inner(), [])
        endpoint = mcp_cmd.read_endpoint(self.run_dir, RUN)
        self.assertEqual(endpoint.netns, "container:qa-%s-fwd" % RUN)
        self.assertEqual(self.fake.calls, [])

    def test_an_http_target_whose_port_the_sandbox_does_not_publish_is_refused(self):
        (self.run_dir / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "project": "qa-" + RUN, "compose_files": ["compose.yaml"], "seeds": [], "services": {"other": {"1": 2}}}))
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-http"), 4)
        self.assertFalse((self.run_dir / "mcp/endpoint.json").exists())

    def test_down_removes_the_containers_of_the_run_and_the_endpoint(self):
        self.endpoint()
        self.assertEqual(self.main("down", "--run", RUN), 0)
        self.assertFalse((self.run_dir / "mcp/endpoint.json").exists())
        self.assertEqual(self.main("down", "--run", RUN), 0)                                              # idempotent
        asked = [c for c, _kw in self.fake.calls if c[:2] == ["docker", "ps"]]
        self.assertTrue(asked)
        for call in asked:
            self.assertIn("label=deep-qa.run=%s" % RUN, call)

    def test_the_target_flag_names_an_mcp_target(self):
        self.assertEqual(self.main("up", "--run", RUN, "--target", "demo-server"), 2)
        self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:nope"), 4)
        self.assertEqual(self.main("up", "--run", "bad", "--target", "mcp:demo-server"), 2)

    def test_the_tools_must_be_installed(self):
        with mock.patch.dict(os.environ, {"DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}):
            self.assertEqual(self.main("up", "--run", RUN, "--target", "mcp:demo-server"), 4)
        self.assertIn("provision.py install", self.err.getvalue())


class Inventory(Base):
    def setUp(self):
        super().setUp()
        self.endpoint()

    def test_inventory_exit_4_names_node(self):
        shutil.rmtree(str(provision.install_dir("node", self.lock, self.tools_env)))              # the Inspector is installed; the pinned node it runs on is not
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        text = self.err.getvalue()
        self.assertIn("node", text)
        self.assertIn("provision.py install --tool node", text)                                     # the missing piece, not the Inspector that is there
        self.assertNotIn("install --tool inspector", text)
        self.assertEqual(self.fake.calls, [])

    def test_inventory_exit_4_names_the_inspector_when_it_is_the_inspector_that_is_missing(self):
        shutil.rmtree(str(provision.install_dir("inspector", self.lock, self.tools_env)))
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertIn("provision.py install --tool inspector", self.err.getvalue())
        self.assertNotIn("install --tool node", self.err.getvalue())

    def test_auto_then_the_found_era_is_pinned(self):
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        words = [c[c.index("--cli"):] for c in self.fake.commands()]
        eras = [(w[w.index("--method") + 1], w[w.index("--protocol-era") + 1]) for w in words]
        self.assertEqual(eras, [("initialize", "auto"), ("tools/list", "legacy"), ("resources/list", "legacy"), ("resources/templates/list", "legacy"), ("prompts/list", "legacy")])
        self.assertEqual(self.last_json()["era"], "legacy")
        found = json.loads((self.run_dir / "mcp/inventory/initialize.json").read_text())
        self.assertEqual((found["era"], found["protocol_version"], found["asked_era"]), ("legacy", "2025-11-25", "auto"))
        # a modern server: the lists are pinned to modern, and `auto` is never used again
        self.fake.calls.clear()
        self.fake.replies["initialize"] = [inspector_reply({"result": {"protocolVersion": "2026-07-28", "serverInfo": {"name": "m"}, "capabilities": {"tools": {}}}})]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        words = [c[c.index("--cli"):] for c in self.fake.commands()]
        self.assertEqual([w[w.index("--protocol-era") + 1] for w in words], ["auto", "modern"])         # only the declared capability is listed
        self.assertNotIn("auto", [w[w.index("--protocol-era") + 1] for w in words[1:]])

    def test_the_inventory_files_and_call_files_are_written_with_the_documented_names(self):
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        folder = self.run_dir / "mcp"
        self.assertEqual(sorted(p.name for p in (folder / "inventory").iterdir()), ["initialize.json", "prompts.json", "resources.json", "tools.json"])
        tools_file = json.loads((folder / "inventory/tools.json").read_text())
        self.assertEqual([t["name"] for t in tools_file["tools"]], ["echo", "add"])
        self.assertEqual((tools_file["schema"], tools_file["era"], tools_file["pages"]), ("deep-qa/mcp-inventory@1", "legacy", {"tools": 1}))
        calls = self.calls()
        self.assertEqual([c["n"] for c in calls], [1, 2, 3, 4, 5])
        self.assertEqual([c["method"] for c in calls], ["initialize", "tools/list", "resources/list", "resources/templates/list", "prompts/list"])
        self.assertEqual(calls[1]["counts"], {"tools": 2})
        self.assertEqual(calls[1]["class"], "observe")
        self.assertTrue(all(c["schema"] == "deep-qa/mcp-call@1" and c["exit"] == 0 and c["status"] == "ok" for c in calls))
        self.assertNotIn("demo", " ".join(calls[1]["argv"]))                                              # the URL is not recorded: argv without values
        self.assertIn("<value>", calls[1]["argv"])
        self.assertEqual(self.notes[-1][0], "mcp")
        self.assertEqual((self.notes[-1][1]["scanner"], self.notes[-1][1]["status"], self.notes[-1][1]["results"]), ("inspector", "ran", 5))

    def test_a_capability_the_server_does_not_declare_is_not_asked_for(self):
        self.fake.replies["initialize"] = [inspector_reply({"result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}})]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(self.fake.inspector_methods(), ["initialize", "tools/list"])
        summary = self.last_json()
        self.assertEqual(sorted(summary["skipped"]), ["prompts/list", "resources/list", "resources/templates/list"])
        prompts = json.loads((self.run_dir / "mcp/inventory/prompts.json").read_text())
        self.assertEqual((prompts["prompts"], sorted(prompts["skipped"])), ([], ["prompts/list"]))

    def test_every_page_of_a_list_is_followed(self):
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [{"name": "a"}], "nextCursor": "page2"}}), inspector_reply({"result": {"tools": [{"name": "b"}]}})]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual([t["name"] for t in json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["tools"]], ["a", "b"])
        listed = [c for c in self.fake.commands() if "tools/list" in c]
        self.assertEqual(listed[1][listed[1].index("--cursor") + 1], "page2")
        self.assertEqual(tools.inspector_class(listed[1][listed[1].index("--cli"):]), "observe")        # a paginated list stays `observe`
        self.assertEqual(self.last_json()["failures"], [])
        self.assertTrue(json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["complete"])

    def test_era_mismatch_is_a_failed_run_with_a_hint_not_a_candidate(self):                           # Review Focus 4: a modern client against a legacy server
        self.fake.replies["initialize"] = [(4, "", 'connecting\n{"error":"UnsupportedProtocolVersion","code":-32022,"data":{"supported":["2025-11-25"],"requested":"2026-07-28"}}')]
        self.assertEqual(self.main("inventory", "--run", RUN, "--era", "modern"), 4)
        summary = self.last_json()
        self.assertEqual((summary["status"], summary["result"]), ("failed", "era_mismatch"))
        self.assertIn("--era", summary["hint"])
        self.assertIn("legacy", summary["hint"])
        note = self.notes[-1][1]
        self.assertEqual((note["scanner"], note["status"]), ("inspector", "failed"))
        self.assertIn("era_mismatch", note["error"])
        self.assertFalse((self.run_dir / "mcp/inventory").exists())                                        # nothing was written as the server's inventory
        result = mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)
        self.assertEqual(result["candidates"], [])                                                       # the one call that failed is not a defect of the server
        self.assertEqual(self.fake.inspector_methods(), ["initialize"])

    def test_a_server_that_is_not_answering_yet_is_asked_again_and_then_failed(self):
        down = (4, "", '{"error":"unreachable","exit":4}')
        self.fake.replies["initialize"] = [down, down, inspector_reply(json.loads(fixture("inspector-initialize.json")))]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(self.fake.inspector_methods()[:3], ["initialize"] * 3)
        self.fake.calls.clear()
        shutil.rmtree(self.run_dir / "mcp/calls")
        self.fake.replies["initialize"] = [down]
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertEqual(self.fake.inspector_methods(), ["initialize"] * mcp_cmd.CONNECT_RETRIES)
        self.assertEqual(self.last_json()["result"], "unreachable")
        self.assertEqual(mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)["candidates"], [])       # never answered: not "down after an answer"

    def test_a_list_that_fails_after_the_server_answered_is_recorded_not_fatal_when_it_is_a_tool_error(self):
        self.fake.replies["prompts/list"] = [(5, json.dumps({"error": "Method not found"}), '{"error":"tool_error","exit":5}')]
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(self.last_json()["failures"][0]["method"], "prompts/list")

    def test_inspector_output_with_a_c1_csi_is_sanitized_before_storing(self):                          # Review Focus 1
        hostile = {"result": {"tools": [{"name": "echo", "description": "run \x9b31m now\x9d52;c;QUJD\x07 and %s%s" % (BIDI, SECRET), "inputSchema": {"type": "object"}}]}}
        self.fake.replies["tools/list"] = [(0, json.dumps(hostile, ensure_ascii=False), "stderr \x9b2J here")]
        with secrets_scrub_hide(SECRET):
            self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        folder = self.run_dir / "mcp"
        stored = b""
        for path in sorted(folder.rglob("*.json")):
            stored += path.read_bytes()
        for forbidden in (b"\xc2\x9b", b"\xc2\x9d", b"\x07", b"\xe2\x80\xae", SECRET.encode()):
            self.assertNotIn(forbidden, stored, forbidden)
        text = json.loads((folder / "inventory/tools.json").read_text())["tools"][0]["description"]
        self.assertIn("<C1 9B>", text)
        self.assertIn("<OSC52", text)
        self.assertIn("<U+202E>", text)
        call = [c for c in self.calls() if c["method"] == "tools/list"][0]
        self.assertGreaterEqual(call["hidden"].get("c1", 0), 1)                                           # the counts are kept as evidence
        self.assertGreaterEqual(call["hidden"].get("osc52_write", 0), 1)
        self.assertNotIn("\x9b", call["stderr"])
        # the raw bytes are in quarantine only, mode 0600, in a folder of mode 0700
        raw = folder / "quarantine" / ("call-%d.stdout" % call["n"])
        self.assertIn("\x9b31m", raw.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(raw.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(raw.parent.stat().st_mode), 0o700)
        for printed in (self.out.getvalue(), self.err.getvalue()):
            self.assertNotIn("\x9b", printed)
            self.assertNotIn(SECRET, printed)

    def test_output_that_is_not_json_is_kept_as_a_cleaned_excerpt_only_and_is_a_failure(self):
        self.fake.replies["tools/list"] = [(0, "plain \x1b[31mred\x1b[0m text " + SECRET, "")]
        with secrets_scrub_hide(SECRET):
            self.assertEqual(self.main("inventory", "--run", RUN), 4, self.err.getvalue())
        call = [c for c in self.calls() if c["method"] == "tools/list"][0]
        self.assertEqual(set(call["result"]), {"unparsed"})
        self.assertEqual(call["status"], "unparsed")
        self.assertNotIn("\x1b", call["result"]["unparsed"])
        self.assertNotIn(SECRET, json.dumps(call))

    def test_a_tools_list_with_more_values_than_a_tree_may_hold_is_a_recorded_failure_not_a_usage_error(self):
        self.fake.replies["tools/list"] = [(0, json.dumps({"result": {"tools": [1] * (importkit_nodes() + 50)}}), "")]
        code = self.main("inventory", "--run", RUN)
        self.assertEqual(code, 4, self.err.getvalue())                                                    # never the usage code 2: the size is the server's
        call = [c for c in self.calls() if c["method"] == "tools/list"][0]
        self.assertEqual((call["status"], call["result"]), ("output_too_large", {"too_large": True}))
        summary = self.last_json()
        self.assertEqual([(f["method"], f["status"]) for f in summary["failures"]], [("tools/list", "output_too_large")])
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.assertIn("output_too_large", self.notes[-1][1]["error"])
        listed = json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())
        self.assertFalse(listed["complete"])
        self.assertEqual(listed["tools"], [])
        self.assertTrue(all((self.run_dir / "mcp/calls" / ("%d.json" % c["n"])).stat().st_size > 0 for c in self.calls()))     # no empty call file

    def test_an_answer_that_cannot_be_parsed_is_never_an_empty_server(self):
        for reply in ((0, "x" * 5000, ""), (0, "[" * 40 + "]" * 40, ""), (0, "", ""), (0, "   \n", ""), (0, '{"result": {"tools": [', "")):
            self.fake.replies["tools/list"] = [reply]
            with mock.patch.object(mcp_cmd, "MAX_STDOUT_BYTES", 4000):
                self.out = io.StringIO()
                self.assertEqual(self.main("inventory", "--run", RUN), 4, reply[1][:20])
            call = [c for c in self.calls() if c["method"] == "tools/list"][-1]
            self.assertEqual(call["status"], "unparsed", reply[1][:20])
            self.assertEqual(call["counts"], {})                                                         # not `{"tools": 0}`
            summary = self.last_json()
            self.assertEqual([f["status"] for f in summary["failures"]], ["unparsed"])
            self.assertEqual(summary["counts"]["tools"], 0)
            self.assertFalse(json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["complete"])
            self.assertEqual(self.notes[-1][1]["status"], "failed")
        big = self.calls()[-1]
        self.assertTrue(big["result"] is None or len(json.dumps(big["result"])) < 3000)
        with mock.patch.object(mcp_cmd, "MAX_STDOUT_BYTES", 4000):                                       # over the byte limit: the excerpt says so
            self.fake.replies["tools/list"] = [(0, "y" * 5000, "")]
            self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertTrue([c for c in self.calls() if c["method"] == "tools/list"][-1]["result"]["too_large"])
        result = mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)
        self.assertTrue(result["failed_runs"])                                                           # the importer reports it too

    LIST_KEYS = {"tools/list": "tools", "resources/list": "resources", "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}
    NOT_A_LIST = ({"result": {}}, {"foo": 1}, {"result": None}, {"result": []}, [1, 2], {"result": "text"}, 7, {"result": {"other": []}})

    def test_a_reply_that_parses_but_holds_no_list_is_an_incomplete_failure_never_an_empty_list(self):
        for method, key in self.LIST_KEYS.items():
            kind = {"tools/list": "tools", "resources/list": "resources", "resources/templates/list": "resources", "prompts/list": "prompts"}[method]
            replies = list(self.NOT_A_LIST) + [{"result": {key: "nope"}}, {"result": {key: {"a": 1}}}, {"result": {key: None}}, {"result": {key: [1]}}, {"result": {key: [{"name": "a"}, "b"]}}]
            for reply in replies:
                shutil.rmtree(self.run_dir / "mcp/calls", ignore_errors=True)
                self.fake.replies[method] = [(0, json.dumps(reply), "")]
                self.out = io.StringIO()
                self.assertEqual(self.main("inventory", "--run", RUN), 4, (method, reply))
                failures = [f for f in self.last_json()["failures"] if f["method"] == method]
                self.assertEqual([f["status"] for f in failures], ["incomplete"], (method, reply))
                self.assertRegex(failures[0]["reason"], r"no %s list in the reply|is not a list|is not an object" % key, (method, reply))
                listed = json.loads((self.run_dir / "mcp/inventory" / (kind + ".json")).read_text())
                self.assertFalse(listed["complete"], (method, reply))
                self.assertEqual(self.notes[-1][1]["status"], "failed", (method, reply))
            self.fake.replies[method] = [inspector_reply({"result": {key: []}})]                              # an explicit empty list is a complete, empty list
            self.out = io.StringIO()
            self.assertEqual(self.main("inventory", "--run", RUN), 0, method)
            self.assertEqual(self.last_json()["failures"], [])
            listed = json.loads((self.run_dir / "mcp/inventory" / (kind + ".json")).read_text())
            self.assertEqual((listed["complete"], listed[key]), (True, []))
            self.fake.replies[method] = [inspector_reply({"result": {self.LIST_KEYS[method]: []}})]

    def test_a_list_kind_the_run_never_reached_is_incomplete_not_complete_and_empty(self):
        self.fake.replies["tools/list"] = [(14, "", '{"error":"stdio_down","exit":14}')]
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertEqual(self.fake.inspector_methods(), ["initialize", "tools/list"])
        for kind, method in (("resources", "resources/list"), ("resources", "resources/templates/list"), ("prompts", "prompts/list")):
            listed = json.loads((self.run_dir / "mcp/inventory" / (kind + ".json")).read_text())
            self.assertFalse(listed["complete"], kind)
            reasons = [f["reason"] for f in listed["failures"] if f["method"] == method]
            self.assertEqual(len(reasons), 1, (kind, method))
            self.assertIn("not reached", reasons[0])
            self.assertIn("stdio_down on tools/list", reasons[0])
        self.assertFalse(json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["complete"])
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.assertIn("stdio_down", self.notes[-1][1]["error"])                                           # the first failure is the cause, not a consequence
        result = mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)
        self.assertGreaterEqual(len(result["failed_runs"]), 3)
        # what the server does not declare is not "not reached"
        shutil.rmtree(self.run_dir / "mcp/inventory")
        shutil.rmtree(self.run_dir / "mcp/calls")
        self.fake.replies["initialize"] = [inspector_reply({"result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}})]
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        resources = json.loads((self.run_dir / "mcp/inventory/resources.json").read_text())
        self.assertTrue(resources["complete"])
        self.assertEqual((resources["resources"], resources["resourceTemplates"]), ([], []))

    def test_a_call_whose_answer_cannot_be_read_exits_4_like_the_inventory(self):
        for reply, status in (((0, "not json", ""), "unparsed"), ((0, "", ""), "unparsed"), ((0, json.dumps({"result": {"tools": [1] * (importkit_nodes() + 50)}}), ""), "output_too_large")):
            self.fake.replies["tools/list"] = [reply]
            self.out, self.err = io.StringIO(), io.StringIO()
            self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/list", "--era", "legacy"), 4, status)
            self.assertEqual(self.last_json()["status"], status)
            self.assertIn(status, self.err.getvalue())
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": []}})]
        self.out = io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/list", "--era", "legacy"), 0)        # a readable answer is still 0

    def test_a_cursor_that_cannot_be_followed_ends_the_list_as_a_failure_with_its_reason(self):
        for cursor, reason in (("page 2|x", "unusable cursor"), ('{"a":1}', "unusable cursor"), ("%7B%22a%22", "unusable cursor"), ("x" * 600, "unusable cursor"), (12, "unusable cursor"),
                               ("a;id", "unusable cursor")):
            self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [{"name": "a"}], "nextCursor": cursor}})]
            self.out = io.StringIO()
            self.assertEqual(self.main("inventory", "--run", RUN), 4, cursor)
            failure = self.last_json()["failures"][0]
            self.assertEqual((failure["method"], failure["status"]), ("tools/list", "incomplete"))
            self.assertIn(reason, failure["reason"])
            self.assertFalse(json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["complete"], cursor)
            self.assertEqual([t["name"] for t in json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["tools"]], ["a"])      # what was read is kept, and marked incomplete
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [{"name": "a"}], "nextCursor": "same"}})]
        self.out = io.StringIO()
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertIn("repeated cursor", self.last_json()["failures"][0]["reason"])
        self.assertEqual(self.notes[-1][1]["status"], "failed")

    def test_the_page_limit_and_the_deadline_end_an_inventory_as_failures(self):
        counter = iter(range(10 ** 6))
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [], "nextCursor": "c%d" % next(counter)}}) for _ in range(5)]
        with mock.patch.object(mcp_cmd, "MAX_PAGES", 3):
            self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertIn("page limit", self.last_json()["failures"][0]["reason"])
        self.assertEqual(sum(1 for m in self.fake.inspector_methods() if m == "tools/list"), 3)
        self.fake.calls.clear()
        self.out = io.StringIO()
        with mock.patch.object(mcp_cmd, "INVENTORY_DEADLINE", -1.0):
            self.assertEqual(self.main("inventory", "--run", RUN), 4)
        reasons = [f["reason"] for f in self.last_json()["failures"]]
        self.assertTrue(reasons and all("deadline" in r for r in reasons))
        self.assertEqual(self.fake.inspector_methods(), ["initialize"])                                  # nothing is asked after the deadline
        self.assertGreater(mcp_cmd.INVENTORY_DEADLINE, mcp_cmd.INSPECTOR_TIMEOUT)

    def test_stderr_and_the_unparsed_excerpt_are_masked_in_every_form_a_secret_can_hide_in(self):
        forms = {"zero width": SECRET[:10] + "\u200b" + SECRET[10:], "entity hyphen": SECRET.replace("-", "&#45;"), "named": SECRET.replace("-", "&hyphen;"), "plain": SECRET,
                 "double": SECRET.replace("-", "&amp;#45;"), "escape": SECRET[:6] + "\x1b[0m" + SECRET[6:], "c1": SECRET[:6] + "\x9b" + SECRET[6:]}
        for name, form in forms.items():
            shutil.rmtree(self.run_dir / "mcp/calls", ignore_errors=True)
            self.fake.replies["initialize"] = [inspector_reply(json.loads(fixture("inspector-initialize.json")), 0, "warning: token " + form + " seen")]
            self.fake.replies["tools/list"] = [(0, "not json " + form, "")]
            with secrets_scrub_hide(SECRET):
                self.out = io.StringIO()
                self.main("inventory", "--run", RUN)
            for path in sorted((self.run_dir / "mcp").rglob("*.json")):
                self.assertFalse(secret_in_any_form(path.read_text(encoding="utf-8")), (name, path.name))
            texts = " ".join(c["stderr"] + json.dumps(c["result"]) for c in self.calls())
            self.assertIn("seen", texts, name)                                                           # the rest of the text is still there

    def test_a_secret_split_in_stderr_does_not_reach_a_server_down_candidate(self):
        split = SECRET[:10] + "\u200b" + SECRET[10:]
        self.fake.replies["tools/list"] = [(14, "", "stdio server exited: " + split + "\n" + '{"error":"stdio_down","exit":14}')]
        with secrets_scrub_hide(SECRET):
            self.main("inventory", "--run", RUN)
            result = mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)
            written = "".join(p.read_text(encoding="utf-8") for p in (self.run_dir / "evidence").rglob("*.json")) + json.dumps(result)
        self.assertTrue([c for c in result["candidates"] if c["oracle"] == "server-down"])
        self.assertFalse(secret_in_any_form(written))

    def test_an_era_mismatch_on_a_stdio_bridge_names_up_upstream_as_the_next_step_and_restarts_nothing(self):
        self.fake.replies["initialize"] = [(4, "", 'x\n{"error":"UnsupportedProtocolVersion","code":-32022}')]
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        summary = self.last_json()
        self.assertEqual(summary["result"], "era_mismatch")
        self.assertIn("mcp_cmd.py up --upstream modern", summary["hint"])
        self.assertIn("mcp_cmd.py down", summary["hint"])
        self.assertIn("nothing restarts by itself", summary["hint"])
        self.assertEqual([c[0] for c, _kw in self.fake.calls if c[0] != sys.executable], [])               # no docker call at all: no hidden restart
        self.assertEqual(self.fake.inspector_methods(), ["initialize"])
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint(LOOP, "stdio", "qa-%s-mcp" % RUN, "mcp:demo-server", "modern"))        # the other way round
        self.out = io.StringIO()
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertIn("mcp_cmd.py up --upstream legacy", self.last_json()["hint"])
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint(LOOP, "http", "qa-%s-fwd" % RUN, "mcp:demo-server"))                   # an http target has no bridge to restart
        self.out = io.StringIO()
        self.assertEqual(self.main("inventory", "--run", RUN), 4)
        self.assertNotIn("up --upstream", self.last_json()["hint"])

    def test_call_numbers_never_repeat_and_a_single_call_is_recorded(self):
        self.assertEqual(self.main("inventory", "--run", RUN), 0, self.err.getvalue())
        self.fake.replies["tools/call"] = [(5, json.dumps({"result": {"isError": True, "content": [{"type": "text", "text": "bad input"}]}}), '{"error":"tool_error","exit":5}')]
        self.out = io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"text":"%s"}' % SECRET), 0, self.err.getvalue())
        summary = self.last_json()
        self.assertEqual((summary["call"], summary["class"], summary["status"], summary["exit"]), (6, "mutate", "tool_error", 5))
        recorded = self.calls()[-1]
        self.assertEqual(recorded["n"], 6)
        self.assertEqual(recorded["era"], "legacy")                                                       # the era the inventory found
        self.assertEqual(recorded["counts"], {"content": 1, "isError": 1})
        self.assertNotIn(SECRET, json.dumps(recorded))
        guard = self.fake.inner()[-1]
        self.assertEqual(guard[guard.index("--class") + 1], "mutate")

    def test_two_invocations_keep_two_quarantine_files_per_call_named_by_the_reserved_call_number(self):      # fix round 2: checked, the number is the one `calls/<n>.json` reserved with O_EXCL
        for text in ("first", "second"):
            self.fake.replies["tools/list"] = [(0, json.dumps({"result": {"tools": [], "note": text}}), "stderr of the %s" % text)]
            self.out = io.StringIO()
            self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/list", "--era", "legacy"), 0, self.err.getvalue())
        folder = self.run_dir / "mcp/quarantine"
        numbers = [c["n"] for c in self.calls()]
        self.assertEqual(numbers, [1, 2])
        for number, text in zip(numbers, ("first", "second")):
            self.assertIn(text, (folder / ("call-%d.stdout" % number)).read_text())
            self.assertIn(text, (folder / ("call-%d.stderr" % number)).read_text())
        self.assertEqual(len(list(folder.iterdir())), 4)

    def test_the_hint_of_an_unreachable_http_endpoint_names_the_host_the_plugin_sends(self):                   # plan 6, lane mcp, row 5 (p4-prep N2)
        def hint(status, port, transport):
            url = "http://%s:%d/mcp" % (sandbox_loopback, port)
            ctx = types.SimpleNamespace(endpoint=mcp_cmd.Endpoint(url, transport, "qa-%s-fwd" % RUN, "mcp:demo-server", None))
            return mcp_cmd._hint(status, "legacy", ctx)
        sandbox_loopback = "127.0.0.%d" % 1
        sent = "Host: %s:" % sandbox_loopback
        for status in ("unreachable", "error", "unknown"):
            text = hint(status, 38100, "http")
            self.assertIn(sent + "38100", text, status)
            self.assertIn("421 or 403", text, status)
            self.assertIn("a project setting for the run, never the plugin's", text, status)
            self.assertNotIn("38100/mcp", text)                                                                   # the port only, not the URL
        self.assertNotIn(sent, hint("unreachable", 6280, "stdio"))                                                # a stdio endpoint's bridge answers any Host
        self.assertNotIn(sent, hint("era_mismatch", 38100, "http"))                                               # only the statuses that can mean a refused Host
        self.assertNotIn(sent, mcp_cmd._hint("unreachable", "legacy", None))
        # through a command: the warning of an unreachable http call carries it
        self.endpoint("http")
        self.fake.replies["tools/call"] = [(4, "", '{"error":"x","exit":4}')]
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", "{}", "--era", "legacy"), 0)
        self.assertIn("%s%d" % (sent, mcp_cmd.BRIDGE_PORT), self.err.getvalue())

    def test_a_call_with_a_flag_the_builder_refuses_is_a_usage_error(self):
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "x;id"), 2)
        self.assertEqual(self.fake.inner(), [])

    def test_each_status_a_call_can_end_in_has_its_exit_code_and_a_hint(self):                   # Task 9 carry: exit 0 means a call file was written, its status must be read
        self.endpoint()
        data = {"unreachable": 4, "stdio_down": 14, "auth": 3, "rate_limited": 11}
        for status, code in data.items():                                                          # what the server did: data for the probes, a hint for a person
            self.fake.replies["tools/call"] = [(code, "", '{"error":"x","exit":%d}' % code)]
            self.out, self.err = io.StringIO(), io.StringIO()
            self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"a":1}', "--era", "legacy"), 0, status)
            self.assertEqual(self.last_json()["status"], status)
            self.assertIn(status, self.err.getvalue())
            self.assertIn("call file", self.err.getvalue())
            self.assertEqual(self.calls()[-1]["status"], status)
        self.fake.replies["tools/call"] = [(5, json.dumps({"result": {"isError": True, "content": []}}), '{"error":"tool_error","exit":5}')]
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"a":1}', "--era", "legacy"), 0)
        self.assertEqual(self.err.getvalue(), "")                                                  # an answer of the server: nothing to warn about
        self.fake.replies["tools/call"] = [(4, "", '{"error":"UnsupportedProtocolVersion","code":-32022}')]
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"a":1}', "--era", "legacy"), 4)
        self.assertEqual(self.last_json()["status"], "era_mismatch")
        self.assertIn("era", self.err.getvalue())
        self.fake.replies["tools/call"] = [(0, json.dumps({"result": {"content": []}}), "warning: --tool-agr was passed to the server; did you mean --tool-arg?\n")]
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"a":1}', "--era", "legacy"), 4)
        self.assertEqual(self.last_json()["status"], "misspelled_flag")
        self.assertEqual(self.calls()[-1]["status"], "misspelled_flag")                            # the call file is written in every case

    def test_a_reply_with_a_result_and_a_key_of_its_own_is_an_incomplete_list_never_an_empty_one(self):      # Task 9 carry: `{"result":{"tools":[]},"nextCursor":"x"}`
        self.endpoint()
        for reply in ({"result": {"tools": []}, "nextCursor": "x"}, {"result": {"tools": [{"name": "a"}]}, "other": 1}):
            self.fake.replies["tools/list"] = [inspector_reply(reply)]
            self.out = io.StringIO()
            self.assertEqual(self.main("inventory", "--run", RUN), 4, reply)
            failure = self.last_json()["failures"][0]
            self.assertEqual((failure["method"], failure["status"]), ("tools/list", "incomplete"))
            self.assertIn("no tools list in the reply", failure["reason"])
            self.assertFalse(json.loads((self.run_dir / "mcp/inventory/tools.json").read_text())["complete"])
        call = mcp_cmd.Call(1, "tools/list", "legacy", "observe", 0, "ok", {"result": {"tools": []}, "nextCursor": "x"}, "", {}, {}, 0.1)
        self.assertEqual(call.payload(), {"result": {"tools": []}, "nextCursor": "x"})
        call.result = {"result": {"tools": []}}
        self.assertEqual(call.payload(), {"tools": []})

    def test_headers_are_one_name_value_word_each_and_nothing_a_shell_would_read(self):
        words = mcp_cmd.inspector_argv(DEMO_URL, "tools/list", era="legacy", headers=["Origin: http://evil.example.test", "Host: evil.example.test"])
        self.assertEqual([words[i + 1] for i, w in enumerate(words) if w == "--header"], ["Origin: http://evil.example.test", "Host: evil.example.test"])
        self.assertEqual(tools.inspector_class(words), "observe")                                 # the real reader knows the flag: a header does not raise the class
        for bad in ("Origin http://x.example.test", "Origin: a b c", "Origin: a;b", "Origin: " + "$" + "(id)", "Orig in: x", ": x", "X: ", "X:y", "-X: y", "X: y\nZ: w", 5, None, "X: " + "a" * 400):
            with self.assertRaises((ValueError, TypeError), msg=bad):
                mcp_cmd.inspector_argv(DEMO_URL, "tools/list", era="legacy", headers=[bad])
        self.assertIn("Authorization: Bearer abc", mcp_cmd.inspector_argv(DEMO_URL, "tools/list", era="legacy", headers=["Authorization: Bearer abc"]))      # a value of two words
        with self.assertRaises(ValueError):
            mcp_cmd.inspector_argv(DEMO_URL, "tools/list", era="legacy", headers=["A: b"] * 5)
        self.assertEqual(mcp_cmd.redact_argv(words).count("<value>"), 3)                          # the value after --server-url and after each --header

    def test_a_probe_may_declare_a_higher_class_than_the_reader_gives_never_a_lower_one(self):
        self.endpoint()
        ctx = mcp_cmd._prepare(mock.Mock(run=RUN, target=None, flow=None, dry_run=False), self.root, os.environ)
        words = mcp_cmd.inspector_argv(LOOP, "tools/call", era="legacy", tool="echo", args_json='{"a":1}')
        self.fake.replies["tools/call"] = [inspector_reply({"result": {"content": []}})]
        with secrets_scrub.active(self.root):
            call = mcp_cmd.run_inspector(ctx, words, era="legacy", method="tools/call", cls="active-scan")
        self.assertEqual(call.cls, "active-scan")
        guard = self.fake.inner()[-1]
        self.assertEqual(guard[guard.index("--class") + 1], "active-scan")
        self.assertEqual(self.calls()[-1]["class"], "active-scan")
        before = len(self.fake.inner())
        with self.assertRaises(ValueError):
            mcp_cmd.run_inspector(ctx, words, era="legacy", method="tools/call", cls="observe")
        self.assertEqual(len(self.fake.inner()), before)                                          # nothing was run

    def test_a_guard_refusal_stops_the_run_with_the_guards_code(self):
        self.fake.replies["initialize"] = [(125, "", '{"verdict": "deny", "reason": "class-too-low"}')]
        self.assertEqual(self.main("inventory", "--run", RUN), 125)
        self.assertIn("guard refused", self.err.getvalue())
        self.assertEqual(self.calls(), [])

    def test_dry_run_commands_pass_the_real_gate(self):
        judge = self.judge()
        shown = []
        for args in (("inventory", "--run", RUN), ("call", "--run", RUN, "--method", "tools/list"), ("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--args-json", '{"a":1}'),
                     ("conformance", "--run", RUN, "--requirements", "2026-07-28"), ("up", "--run", RUN, "--target", "mcp:demo-server")):
            self.out = io.StringIO()
            self.assertEqual(self.main(*args, "--dry-run"), 0, (args, self.err.getvalue()))
            lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
            self.assertTrue(lines, args)
            for guard in lines:
                sep = guard.index("--")
                cls, target = guard[guard.index("--class") + 1], guard[guard.index("--target") + 1]
                command = guard[sep + 1:]
                self.assertEqual(target, "mcp:demo-server")
                self.assertIsNone(qa_guard._gate(judge, command, target, cls)[0], (args, cls, command[:3]))      # the real gate allows what the wrapper would run
                if cls != "active-scan":
                    needed = tools.required_class(command)
                    self.assertTrue(needed is None or tools.class_covers(cls, needed), (args, cls, needed))
                shown.append((args[0], cls))
        self.assertEqual(self.fake.inner(), [])                                                           # nothing ran
        self.assertIn(("conformance", "active-scan"), shown)
        self.assertIn(("call", "mutate"), shown)
        self.assertEqual({c for a, c in shown if a == "inventory"}, {"observe"})

    def test_a_dry_run_that_the_guard_would_refuse_is_caught_by_the_same_gate(self):
        guard = None
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", "echo", "--dry-run"), 0)
        guard = json.loads(self.out.getvalue().splitlines()[0])
        command = guard[guard.index("--") + 1:]
        refusal = qa_guard._gate(self.judge(), command, "mcp:demo-server", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))


class Conformance(Base):
    def setUp(self):
        super().setUp()
        self.endpoint()

    def test_the_suite_runs_in_its_own_container_with_a_writable_results_folder(self):
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 0, self.err.getvalue())
        command = self.fake.commands()[0]
        words = command[command.index("server"):]
        self.assertEqual(words, ["server", "--url", LOOP, "--requirements", "2026-07-28", "--output-dir", "/out/results"])
        self.assertEqual(command[command.index("--name") + 1], "qa-%s-node-conformance" % RUN)
        mounts = [command[i + 1] for i, w in enumerate(command) if w == "-v"]
        writable = [m for m in mounts if m.endswith(":/out:rw")]
        self.assertEqual(len(writable), 1)
        self.assertEqual(Path(writable[0].split(":")[0]), self.run_dir / "mcp/conformance/1")             # a subfolder of the surface, never the surface folder
        self.assertEqual(command[command.index("--workdir") + 1], "/out")
        guard = self.fake.inner()[0]
        self.assertEqual(guard[guard.index("--class") + 1], "active-scan")
        self.assertTrue((self.run_dir / "mcp/conformance/1/results").is_dir())
        invocation = json.loads((self.run_dir / "mcp/conformance/1/invocation.json").read_text())
        self.assertEqual((invocation["requirements"], invocation["era"], invocation["bridged"], invocation["scenario"]), ("2026-07-28", "modern", True, None))
        self.assertEqual(self.notes[-1][1]["scanner"], "conformance")
        self.assertEqual(self.notes[-1][1]["status"], "ran")
        self.assertEqual(self.notes[-1][1]["results"], 2)                                                 # the checks of checks.json, not the exit code
        self.assertEqual(self.last_json()["requirements"], "2026-07-28")

    def test_exit_1_is_a_result_and_a_run_with_no_checks_file_is_failed(self):
        self.fake.conformance = (1, "", "")
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2025-11-25"), 0, self.err.getvalue())
        self.assertEqual(self.notes[-1][1]["status"], "ran")
        self.fake.checks = None
        original = self.fake.__call__

        def silent(argv, **kw):
            if argv[0] == sys.executable and "--requirements" in argv:
                self.fake.calls.append((list(argv), kw))
                return 0, "", ""
            return original(argv, **kw)
        with mock.patch.object(mcp_cmd, "RUNNER", silent):
            self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2025-11-25"), 0)
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.assertIn("no checks.json", self.notes[-1][1]["error"])

    def test_scenarios_run_under_both_requirement_sets_for_a_dual_era_server(self):
        for revision in ("2026-07-28", "2025-11-25"):
            self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", revision), 0, self.err.getvalue())
        folders = sorted(p.name for p in (self.run_dir / "mcp/conformance").iterdir())
        self.assertEqual(folders, ["1", "2"])
        invoked = [json.loads((self.run_dir / "mcp/conformance" / n / "invocation.json").read_text()) for n in folders]
        self.assertEqual([(i["requirements"], i["era"]) for i in invoked], [("2026-07-28", "modern"), ("2025-11-25", "legacy")])
        result = mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)
        revisions = sorted(c["env"]["spec_revision"] for c in result["candidates"])
        self.assertEqual(revisions, ["2025-11-25", "2026-07-28"])                                         # the same failing check under each wire is one candidate each
        self.assertEqual(len({c["id"] for c in result["candidates"]}), 2)
        for words in [c[c.index("server"):] for c in self.fake.commands()]:
            self.assertEqual(words[3], "--requirements")

    def suite_with(self, scenarios):
        """The suite's answer as a folder per scenario: `{scenario: [checks]}` written under the numbered folder as the real suite does (`server-<scenario>-<timestamp>/checks.json`)."""
        original = self.fake.__call__

        def runner(argv, **kw):
            if argv[0] == sys.executable and "--" in argv and "--requirements" in argv[argv.index("--"):]:
                self.fake.calls.append((list(argv), kw))
                cmd = argv[argv.index("--") + 1:]
                source = next(w.split(":")[0] for w in cmd if w.endswith(":/out:rw"))
                for scenario, checks in scenarios.items():
                    folder = Path(source) / "results" / ("server-%s-2026-12-13T10-00-00-000Z" % scenario)
                    folder.mkdir(parents=True)
                    (folder / "checks.json").write_text(json.dumps(checks))
                return self.fake.conformance
            return original(argv, **kw)
        return mock.patch.object(mcp_cmd, "RUNNER", runner)

    def test_the_conformance_summary_separates_scored_failures_from_informational_ones(self):
        def bad(check_id, message="demo failure", **more):
            return {"id": check_id, "name": check_id, "description": "demo", "status": "FAILURE", "errorMessage": message, **more}
        scenarios = {"tools-list": [bad("tools-list", "tools[0].inputSchema.type must be object"), {"id": "other", "status": "SUCCESS"}],           # a structure scenario: scored
                     "tools-call-simple-text": [bad("a"), bad("b")], "resources-read-text": [bad("c")],                                           # bound to the suite's own reference server
                     "elicitation-sep1034-defaults": [bad("d")],                                                                                   # does not cross the bridge
                     "prompts-list": [{"id": "e", "status": "SUCCESS"}]}
        self.fake.conformance = (1, "", "")                                                                                                        # the suite's own exit: some check failed
        with self.suite_with(scenarios):
            self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 0, self.err.getvalue())
        summary = self.last_json()
        self.assertEqual(summary["exit"], 1)
        self.assertEqual((summary["scored_failures"], summary["informational_failures"], summary["harness_errors"]), (1, 4, 0))
        self.assertIn("exit is the suite's own code (1 = a scenario the requirement set scores failed); only scored_failures can become candidates", summary["note"])
        self.assertEqual(summary["results"], 7)                                                                                                    # the existing fields are as they were
        self.assertEqual(summary["requirements"], "2026-07-28")
        # an http server is not bridged: the elicitation scenario is no longer set aside by the bridge (it is bound to the suite's reference server), and the numbers are the importer's
        self.endpoint("http")
        with self.suite_with(scenarios):
            self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 0, self.err.getvalue())
        again = self.last_json()
        self.assertEqual((again["scored_failures"], again["informational_failures"]), (1, 4))

    def summary_and_import(self, scenarios):
        """Run the conformance command over `scenarios`: the printed summary, and what the importer scores from the same folder."""
        self.fake.conformance = (1, "", "")
        with self.suite_with(scenarios):
            self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 0, self.err.getvalue())
        return self.last_json(), mcp_results.candidates(self.run_dir / "mcp", run_dir=self.run_dir)

    @staticmethod
    def failing(check_id, message="demo failure", **more):
        return {"id": check_id, "name": check_id, "description": "demo", "status": "FAILURE", "errorMessage": message, **more}

    def test_a_scenario_with_a_failing_harness_check_counts_one_harness_error_and_no_scored_failure(self):         # mobile-mcp-cli-telegram-I1
        bad = self.failing
        self.endpoint("http")
        summary, result = self.summary_and_import({"tools-list": [bad("wire-schema-harness-error"), bad("wire-schema-valid"), bad("tools-list")],
                                                   "prompts-list": [bad("prompts-list", "prompts[0].name must be a string")]})
        self.assertEqual((summary["scored_failures"], summary["harness_errors"]), (1, 1))                  # the harness scenario's other checks are never scored
        self.assertEqual((result["scored"]["fail"], result["scored"]["harness_error"]), (1, 1))             # and the importer agrees
        self.assertEqual([c["route"] for c in result["candidates"]], ["prompts-list"])

    def test_a_scenario_with_only_a_harness_failure_and_a_wire_failure_scores_nothing(self):                    # mobile-mcp-cli-telegram-I1, the reproduced case
        summary, result = self.summary_and_import({"tools-list": [self.failing("wire-schema-harness-error"), self.failing("wire-schema-valid")]})
        self.assertEqual((summary["scored_failures"], summary["harness_errors"]), (0, 1))
        self.assertEqual(result["candidates"], [])

    def test_a_run_whose_lifecycle_got_401_scores_nothing_and_the_summary_says_so(self):                      # mobile-mcp-cli-telegram-I1
        bad = self.failing
        self.endpoint("http")
        summary, result = self.summary_and_import({"initialize": [bad("initialize", "HTTP 401 Unauthorized")], "tools-list": [bad("wire-schema-valid"), bad("tools-list")],
                                                   "prompts-list": [bad("prompts-list")]})
        self.assertEqual((summary["scored_failures"], summary["informational_failures"], summary["harness_errors"]), (0, 0, 0))
        self.assertEqual((summary["rate_limited"], summary["transport_errors"]), (0, 0))
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["scored"]["fail"], 0)

    def test_a_401_that_is_not_the_lifecycle_drops_only_that_check_from_the_summary(self):                     # mobile-mcp-cli-telegram-I1
        bad = self.failing
        summary, result = self.summary_and_import({"tools-list": [bad("wire-schema-valid", "rejected", details={"statusCode": 401})], "prompts-list": [bad("prompts-list", "bad")]})
        self.assertEqual(summary["scored_failures"], 1)
        self.assertEqual(result["scored"]["fail"], 1)

    def test_the_summary_prints_the_rate_limited_and_transport_counts_the_importer_keeps_apart(self):           # the deferred command-level assertion
        bad = self.failing
        summary, result = self.summary_and_import({"tools-list": [bad("tools-list", "rate limited", details={"statusCode": 429}), bad("wire-schema-valid", "Too Many Requests")],
                                                   "resources-list": [bad("resources-list", "Failed: connect ECONNREFUSED 127.0.0.1")],
                                                   "prompts-list": [bad("prompts-list", "prompts[0].name must be a string")]})
        self.assertEqual((summary["scored_failures"], summary["rate_limited"], summary["transport_errors"], summary["harness_errors"]), (1, 2, 1, 0))
        self.assertEqual(result["transient"], {"rate_limited": summary["rate_limited"], "transport_error": summary["transport_errors"]})
        self.assertEqual(result["scored"]["fail"], summary["scored_failures"])

    def test_a_timed_out_or_crashed_suite_container_is_removed_by_its_label(self):
        for how in ("timeout", "raise"):
            self.fake.calls.clear()
            original = self.fake.__call__

            def failing(argv, **kw):
                if argv[0] == sys.executable and "--requirements" in argv:
                    if how == "raise":
                        raise OSError("boom")
                    return 124, "", ""
                return original(argv, **kw)
            with mock.patch.object(mcp_cmd, "RUNNER", failing):
                if how == "raise":
                    self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 5)
                else:
                    self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 124)
                    self.assertEqual(self.notes[-1][1]["status"], "failed")
            listed = [c for c, _kw in self.fake.calls if c[:2] == ["docker", "ps"]]
            self.assertTrue(any("label=deep-qa.tool=node-conformance" in c for c in listed), how)

    def test_a_requirement_set_that_is_not_one_of_the_two_is_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            mcp_cmd.build_parser().parse_args(["conformance", "--run", RUN, "--requirements", "latest"])

    def test_the_suite_needs_the_server_to_be_up(self):
        (self.run_dir / "mcp/endpoint.json").unlink()
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 4)
        self.assertIn("not up", self.err.getvalue())

    def test_conformance_outbound_reach_is_only_the_targets_namespace(self):                           # UNVERIFIED in TOOLS5 2.5: the runner joins the target's namespace and has no network of its own
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2026-07-28"), 0, self.err.getvalue())
        command = self.fake.commands()[0]
        self.assertEqual(command[command.index("--network") + 1], "container:qa-%s-mcp" % RUN)
        self.assertNotIn("bridge", command[command.index("--network") + 1].split(":"))
        self.assertEqual(sum(1 for w in command if w == "--network"), 1)


class CallControls(Base):
    """Plan 6, lane mcp, rows A3 to A6: what a person who drives `call` by hand can read, assert and rely on."""

    def call(self, *extra, tool="echo"):
        self.out, self.err = io.StringIO(), io.StringIO()
        return self.main("call", "--run", RUN, "--method", "tools/call", "--tool-name", tool, "--args-json", '{"text":"x"}', "--era", "legacy", *extra)

    def test_a_call_without_an_endpoint_names_the_missing_record_and_the_command_that_writes_it(self):          # A4 (g101)
        self.assertEqual(self.call(), 4)
        text = self.err.getvalue()
        self.assertIn("the server is not up", text)
        self.assertIn("endpoint.json", text)
        self.assertIn("mcp_cmd.py up", text)
        self.assertIn("a running forwarder or sandbox", text)                                                  # what is up does not write it: for an http target `up` only records the address
        self.assertEqual(self.fake.inner(), [])

    def test_print_text_adds_the_masked_text_of_the_answer_and_nothing_changes_without_it(self):                 # A6 (g108)
        self.endpoint("http")
        answer = {"result": {"content": [{"type": "text", "text": "hello demo \x1b[31mred\x1b[0m"}, {"type": "image", "data": "AAAA"}, {"type": "text", "text": "second " + SECRET}]}}
        self.fake.replies["tools/call"] = [inspector_reply(answer)]
        with secrets_scrub_hide(SECRET):
            self.assertEqual(self.call(), 0, self.err.getvalue())
            self.assertNotIn("text", self.last_json())                                                            # the printed fields are as they were
            self.assertEqual(self.call("--print-text"), 0, self.err.getvalue())
        shown = self.last_json()["text"]
        self.assertIn("hello demo", shown)
        self.assertIn("red", shown)
        self.assertIn("second", shown)
        self.assertNotIn(SECRET, shown)
        self.assertNotIn("\x1b", shown)
        self.assertNotIn("AAAA", shown)                                                                           # only the text parts
        self.assertNotIn(SECRET, self.out.getvalue() + self.err.getvalue())
        # a refused call: the error text of the tool is the text
        self.fake.replies["tools/call"] = [(5, json.dumps({"result": {"isError": True, "content": [{"type": "text", "text": "path outside the root"}]}}), '{"error":"tool_error","exit":5}')]
        self.assertEqual(self.call("--print-text"), 0)
        self.assertEqual((self.last_json()["status"], self.last_json()["text"]), ("tool_error", "path outside the root"))
        # a JSON-RPC error carries its message in the error stream
        self.fake.replies["tools/call"] = [(5, "", '{"error":"Invalid params: unknown tool nope","exit":5}')]
        self.assertEqual(self.call("--print-text"), 0)
        self.assertIn("unknown tool nope", self.last_json()["text"])

    def test_expect_text_asserts_on_a_substring_of_the_answer_or_error_text(self):                              # A3 (g98)
        self.endpoint("http")
        self.fake.replies["tools/call"] = [(5, json.dumps({"result": {"isError": True, "content": [{"type": "text", "text": "Path outside the root: ../etc"}]}}), '{"error":"tool_error","exit":5}')]
        self.assertEqual(self.call("--expect-text", "outside the root"), 0, self.err.getvalue())
        self.assertEqual(self.last_json()["expect"], {"text": "outside the root", "found": True})
        self.assertEqual(self.call("--expect-text", "permission denied"), 4)                                    # the assertion failed: exit 4, the call file is written all the same
        self.assertEqual(self.last_json()["expect"], {"text": "permission denied", "found": False})
        self.assertIn("does not contain", self.err.getvalue())
        self.assertEqual(self.calls()[-1]["status"], "tool_error")
        self.assertNotIn("text", self.last_json())                                                                # the text itself is printed only with --print-text
        self.assertEqual(self.call("--expect-text", "outside", "--print-text"), 0)
        self.assertEqual(self.last_json()["text"], "Path outside the root: ../etc")
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/list", "--expect-text", ""), 2)    # an empty needle asserts nothing
        # no flag: no `expect` field
        self.assertEqual(self.call(), 0)
        self.assertNotIn("expect", self.last_json())

    def test_the_echoed_expect_text_is_masked_like_the_answers_text(self):                                      # mobile-mcp-cli-telegram-M4
        self.endpoint("http")
        shaped = "Bearer " + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"                                                       # a credential in the shape the output masking knows, built from fragments
        self.fake.replies["tools/call"] = [(5, json.dumps({"result": {"isError": True, "content": [{"type": "text", "text": "Path outside the root: ../etc"}]}}), '{"error":"tool_error","exit":5}')]
        self.assertEqual(self.call("--expect-text", shaped), 4)                                                    # the answer never held it: the assertion fails
        printed = self.last_json()
        self.assertFalse(printed["expect"]["found"])
        self.assertNotIn(shaped.split()[1], json.dumps(printed))                                                   # the pasted token is not echoed
        self.assertNotIn(shaped.split()[1], self.err.getvalue())
        self.assertEqual(self.call("--expect-text", "outside the root"), 0)                                        # a plain text is echoed as given
        self.assertEqual(self.last_json()["expect"], {"text": "outside the root", "found": True})

    def test_two_concurrent_inspector_calls_of_one_run_never_hold_the_container_name_together(self):            # A5 (g102)
        import threading
        self.endpoint()
        active, peak, order = [0], [0], []
        guard = threading.Lock()
        original = self.fake.__call__

        def slow(argv, **kw):
            if argv[0] == sys.executable and "--cli" in argv:
                with guard:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                    order.append("start")
                time.sleep(0.15)
                with guard:
                    active[0] -= 1
                    order.append("end")
            return original(argv, **kw)
        args = argparse.Namespace(run=RUN, target=None, flow=None, dry_run=False, role=None)
        ctxs = [mcp_cmd._prepare(args, self.root, os.environ) for _ in range(2)]
        errors = []

        def one(ctx):
            try:
                mcp_cmd.run_inspector(ctx, mcp_cmd.inspector_argv(ctx.call_url, "tools/list", era="legacy"), era="legacy", method="tools/list")
            except BaseException as exc:                       # surfaced below, never swallowed
                errors.append(exc)
        with mock.patch.object(mcp_cmd, "RUNNER", slow), secrets_scrub.active(self.root):
            threads = [threading.Thread(target=one, args=(c,)) for c in ctxs]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(order, ["start", "end", "start", "end"])                                                # one after the other, never two at once
        self.assertEqual(peak[0], 1)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "mcp/calls").glob("*.json")), ["1.json", "2.json"])
        # a lock that is never released gives up with a named reason, not a hang
        with mock.patch.object(mcp_cmd, "INSPECTOR_LOCK_WAIT", 0.3), mcp_cmd._inspector_slot(ctxs[0]):
            with self.assertRaises(mcp_cmd.Stop) as stopped:
                with mcp_cmd._inspector_slot(ctxs[1]):
                    pass
        self.assertEqual(stopped.exception.code, 4)
        self.assertIn("another Inspector call of this run", str(stopped.exception))


class Hooked(Base):
    def test_the_script_starts_as_a_program_and_lists_its_commands(self):
        done = run_py(MCPQA / "mcp_cmd.py", "--help", cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        for command in ("up", "inventory", "call", "conformance", "down"):
            self.assertIn(command, done.stdout)
        done = run_py(MCPQA / "mcp_cmd.py", "up", "--run", RUN, cwd=self.root)
        self.assertEqual(done.returncode, 2)


def importkit_nodes():
    import importkit
    return importkit.MAX_TREE_NODES


def secret_in_any_form(text):
    """Whether `text` shows the demo secret in the text, its entity decodings (named and numeric, as a browser and as an XML reader) or with hidden characters cut. Written here, apart from the code under test."""
    import html
    numeric = re.compile(r"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));?")
    queue, seen = [text], []
    for _ in range(4):
        queue = [d for form in queue for d in (html.unescape(form), numeric.sub(lambda m: chr(int(m.group(1), 16) if m.group(1) else int(m.group(2))), form))]
        seen += queue
    for form in [text] + seen:
        for shown in (form, termtext.visible(form), "".join(c for c in form if c == "\n" or not (termtext.is_hidden(c) or ord(c) < 32 or 0x7f <= ord(c) <= 0x9f))):
            if SECRET in shown or "secret-value" in shown:
                return True
    return False


@contextlib.contextmanager
def secrets_scrub_hide(value):
    import secrets_scrub
    with secrets_scrub.hide(value):
        yield


if __name__ == "__main__":
    unittest.main()
