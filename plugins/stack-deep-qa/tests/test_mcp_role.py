"""Plan 6, A2-5: an MCP call may present a scope role's bearer token (`--role NAME`).

The Inspector takes a header only as a word of its command line, and a command line is visible to every process of the machine, a container's included. So the token goes through a
header forwarder (`header_proxy.py`) that runs in the endpoint's namespace and reads the token from its own environment. These tests check the three things that matter: the forwarder
really sets the header on a request that reaches a server (a real loopback socket pair, no Docker), no command line anywhere holds the token (a spy runner reads every argument list, the
inside-container ones included), and no file, output or ledger note holds it either. The demo token is a made-up value; the scope names it only by variable."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import socket
import sys
import threading
import types
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import common
import header_proxy
import mcp_cmd
import mcp_probe
import provision
import qa_guard
import scope_yaml
import secrets_scrub
import target_run
import tools
from scope import _DRAFT_HEADER
from test_mcp_cmd import Base, FakeRunner, inspector_reply, CLASSES, RUN
from test_target_run import fixture_lock
import test_mcp_probe as tmp

TOKEN = "demo-bearer-7f3a9c2e41d8b605"
VAR = "QA_USER_TOKEN"
UPSTREAM_PORT = 49153
URL = "http://127.0.0.1:%d/mcp" % UPSTREAM_PORT
OWN_HOST = b"127.0.0.1:%d" % mcp_cmd.AUTHPROXY_PORT                      # the forwarder's own Host, and the endpoint's
UP_HOST = b"127.0.0.1:%d" % UPSTREAM_PORT


def scope_with_roles(roles):
    doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": roles,
           "targets": [{"id": "mcp-web", "kind": "mcp", "match": "demo-http", "env": "local", "classes": CLASSES, "transport": "http", "service": "shop", "port": 3000},
                       {"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": CLASSES, "run": ["node", "server.js"], "service": "shop"},
                       {"id": "local-ip", "kind": "host", "match": "127.0.0.1", "env": "local", "classes": CLASSES}]}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)


# ---------------------------------------------------------------- real-socket helpers of the forwarder tests

def _free_port():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@contextlib.contextmanager
def echo_upstream():
    """A loopback server that answers every request with `200` and the request head it received as the body; `heads` collects them in order."""
    heads = []
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    done = threading.Event()

    def serve():
        server.settimeout(0.2)
        while not done.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                head = data.partition(b"\r\n\r\n")[0]
                heads.append(head)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(head) + head)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], heads
    finally:
        done.set()
        thread.join(5)
        server.close()


@contextlib.contextmanager
def running_forwarder(upstream_port, token, **kw):
    """The forwarder on a free loopback port, in front of `upstream_port`; yields `(port, out)` where `out` is what it printed."""
    port = _free_port()
    out = io.StringIO()
    state = {}

    def run():
        loop = asyncio.new_event_loop()
        state["loop"], state["stop"] = loop, asyncio.Event()
        asyncio.set_event_loop(loop)
        with contextlib.redirect_stdout(out):
            loop.run_until_complete(header_proxy.serve(port, upstream_port, token, state["stop"], **kw))
        loop.close()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            threading.Event().wait(0.05)
    else:
        raise AssertionError("the forwarder never listened")
    try:
        yield port, out
    finally:
        state["loop"].call_soon_threadsafe(state["stop"].set)
        thread.join(5)


def ask(port, request):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
        conn.sendall(request)
        conn.settimeout(3)
        data = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                return data
            data += chunk


# ---------------------------------------------------------------- the forwarder itself

class Forwarder(unittest.TestCase):
    HEAD = (b"POST /mcp HTTP/1.1\r\nHost: " + OWN_HOST + b"\r\nauthorization: Bearer caller-own\r\nConnection: keep-alive\r\nKeep-Alive: timeout=5\r\n"
            b"X-Folded: one\r\n two\r\nAuthorization-Extra: stays\r\nContent-Length: 2\r\n\r\n")

    def test_the_head_loses_the_callers_authorization_and_connection_headers_and_gains_ours(self):
        out = header_proxy.rewrite_head(self.HEAD, TOKEN.encode(), OWN_HOST, UP_HOST)
        lines = out.split(b"\r\n")
        self.assertEqual(lines[0], b"POST /mcp HTTP/1.1")
        self.assertEqual(out.count(b"Authorization: Bearer "), 1)
        self.assertIn(b"Authorization: Bearer " + TOKEN.encode(), lines)
        self.assertNotIn(b"caller-own", out)
        self.assertNotIn(b"keep-alive", out.lower())
        self.assertNotIn(b"Keep-Alive", out)
        self.assertIn(b"Connection: close", lines)
        self.assertIn(b"Host: " + UP_HOST, lines)                                  # the forwarder's own host is the endpoint's again
        self.assertIn(b"X-Folded: one", lines)
        self.assertIn(b" two", lines)                                                   # a folded line stays with its header
        self.assertIn(b"Authorization-Extra: stays", lines)                             # a header that only starts with the name is not it
        self.assertTrue(out.endswith(b"\r\n\r\n"))

    def test_the_head_carries_the_scheme_word_it_is_given_and_bearer_without_one(self):                  # B5b item 5
        for word in common.SCHEMES:
            out = header_proxy.rewrite_head(self.HEAD, TOKEN.encode(), OWN_HOST, UP_HOST, word.encode())
            self.assertIn((b"Authorization: %s " % word.encode()) + TOKEN.encode(), out.split(b"\r\n"))
            self.assertEqual(out.lower().count(b"authorization: "), 1)
        self.assertIn(b"Authorization: Bearer " + TOKEN.encode(), header_proxy.rewrite_head(self.HEAD, TOKEN.encode(), OWN_HOST, UP_HOST).split(b"\r\n"))

    def test_the_forwarder_accepts_the_words_of_common_only(self):                                       # B5b item 5: a closed list, the same as the plugin's
        self.assertEqual(tuple(header_proxy.SCHEMES), common.SCHEMES)
        for bad in ("bearer", "Basic", "Bearer x", "Bearer\r\nX-Evil: 1", "", "JWT "):
            with self.assertRaises(ValueError):
                header_proxy.scheme_from(bad)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {VAR: TOKEN}), contextlib.redirect_stderr(err):
            self.assertEqual(header_proxy.main(["--port", "6282", "--upstream-port", "3000", "--env", VAR, "--scheme", "Basic"]), 2)
        self.assertNotIn(TOKEN, err.getvalue())

    def test_a_folded_authorization_goes_with_its_header_and_a_foreign_host_goes_through(self):
        head = b"GET / HTTP/1.1\r\nHost: evil.example.test\r\nAuthorization: Bearer a\r\n continued\r\n\r\n"
        out = header_proxy.rewrite_head(head, b"tok", OWN_HOST, UP_HOST)
        self.assertNotIn(b"continued", out)
        self.assertIn(b"Host: evil.example.test", out)                                  # a probe's foreign Host is the probe: it is not mended
        self.assertNotIn(UP_HOST, out)

    def test_the_token_is_taken_from_the_environment_and_a_bad_one_is_refused_without_naming_its_value(self):
        self.assertEqual(header_proxy.token_from({VAR: TOKEN}, VAR), TOKEN.encode())
        for bad in (None, "", "has space", "tab\there", "line\nbreak", "caf\u00e9-token", "x" * 5000):
            with self.assertRaises(ValueError) as ctx:
                header_proxy.token_from({VAR: bad} if bad is not None else {}, VAR)
            self.assertNotIn(str(bad), str(ctx.exception)) if bad else None
            self.assertIn(VAR, str(ctx.exception))
        with self.assertRaises(ValueError):
            header_proxy.token_from({"bad-name": TOKEN}, "bad-name")

    def test_the_program_exits_2_for_bad_input_and_prints_nothing_of_the_token(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {VAR: "has space"}), contextlib.redirect_stderr(err):
            self.assertEqual(header_proxy.main(["--port", "6282", "--upstream-port", "3000", "--env", VAR]), 2)
        self.assertIn(VAR, err.getvalue())
        self.assertNotIn("has space", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(header_proxy.main(["--port", "0", "--upstream-port", "3000", "--env", VAR]), 2)
            self.assertEqual(header_proxy.main(["--port", "6282", "--upstream-port", "70000", "--env", VAR]), 2)
            self.assertEqual(header_proxy.main(["--port", "6282"]), 2)
        self.assertEqual(header_proxy.LISTEN_HOST, "127.0.0.1")
        self.assertEqual(header_proxy.UPSTREAM_HOST, "127.0.0.1")

    def test_a_request_reaches_the_server_with_the_token_every_time_and_the_server_answer_comes_back(self):
        """A real pair of loopback sockets: a recording server, the forwarder in front of it, a client that sends a wrong Authorization of its own."""
        seen = []
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        upstream_port = server.getsockname()[1]
        done = threading.Event()

        def serve():
            server.settimeout(0.2)
            while not done.is_set():
                try:
                    conn, _ = server.accept()
                except OSError:
                    continue
                with conn:
                    conn.settimeout(2)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += conn.recv(4096)
                    head, _, body = data.partition(b"\r\n\r\n")
                    want = 0
                    for line in head.split(b"\r\n"):
                        if line.lower().startswith(b"content-length:"):
                            want = int(line.split(b":")[1])
                    while len(body) < want:
                        body += conn.recv(4096)
                    seen.append((head, body))
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        out = io.StringIO()
        state = {}

        def run():
            loop = asyncio.new_event_loop()
            state["loop"], state["stop"] = loop, asyncio.Event()
            asyncio.set_event_loop(loop)
            with contextlib.redirect_stdout(out):
                loop.run_until_complete(header_proxy.serve(port, upstream_port, TOKEN.encode(), state["stop"]))
        proxy = threading.Thread(target=run, daemon=True)
        proxy.start()
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                threading.Event().wait(0.05)
        else:
            self.fail("the forwarder never listened")
        seen.clear()                                                                      # the readiness check above is a connection of its own

        def ask(request):
            with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
                conn.sendall(request)
                conn.settimeout(3)
                data = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return data
                    data += chunk
        try:
            first = ask(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: Bearer wrong\r\nContent-Length: 4\r\n\r\nping" % port)
            second = ask(b"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % port)
            foreign = ask(b"GET /mcp HTTP/1.1\r\nHost: evil.example.test\r\nOrigin: http://other.example.test\r\n\r\n")
        finally:
            state["loop"].call_soon_threadsafe(state["stop"].set)
            proxy.join(5)
            done.set()
            thread.join(5)
            server.close()
        for answer in (first, second, foreign):
            self.assertTrue(answer.startswith(b"HTTP/1.1 200") and answer.endswith(b"hello"), answer)
        self.assertEqual(len(seen), 3)
        for head, _body in seen:
            lines = head.split(b"\r\n")
            self.assertEqual([x for x in lines if x.lower().startswith(b"authorization")], [b"Authorization: Bearer " + TOKEN.encode()])
            self.assertIn(b"Connection: close", lines)
        self.assertEqual(seen[0][1], b"ping")                                             # the body goes through as it came
        self.assertIn(b"Host: 127.0.0.1:%d" % upstream_port, seen[0][0].split(b"\r\n"))
        self.assertIn(b"Host: evil.example.test", seen[2][0].split(b"\r\n"))              # the probe's own Host reaches the server as it is
        self.assertIn(b"Origin: http://other.example.test", seen[2][0].split(b"\r\n"))
        self.assertEqual(out.getvalue().strip(), json.dumps({"listening": port}))        # the only thing it prints; never a header, never the token
        self.assertNotIn(TOKEN, out.getvalue())

    def test_the_forwarder_replaces_host_and_origin_when_told_to_and_adds_no_authorization_without_an_env_name(self):
        """Plan 6, lane mcp: `--foreign NONCE` makes delivery of a foreign Host or Origin the plugin's own act (a marker header says which), and `--env` is optional. Real loopback sockets:
        the upstream echoes the head it received, so what the server would have seen is what is asserted."""
        nonce = "0123456789ab"
        with echo_upstream() as (upstream_port, heads), running_forwarder(upstream_port, None, foreign=nonce.encode()) as (port, out):
            own = b"Host: 127.0.0.1:%d\r\n" % port
            plain = ask(port, b"GET /mcp HTTP/1.1\r\n" + own + b"Authorization: Bearer caller-own\r\nOrigin: http://127.0.0.1:%d\r\n\r\n" % port)
            host = ask(port, b"GET /mcp HTTP/1.1\r\n" + own + b"X-Qa-Foreign: host\r\nOrigin: http://127.0.0.1:%d\r\n\r\n" % port)
            origin = ask(port, b"GET /mcp HTTP/1.1\r\n" + own + b"X-Qa-Foreign: origin\r\nOrigin: http://127.0.0.1:%d\r\n\r\n" % port)
            nothing = ask(port, b"GET /mcp HTTP/1.1\r\n" + own + b"X-Qa-Foreign: nonsense\r\n\r\n")
        for answer in (plain, host, origin, nothing):
            self.assertTrue(answer.startswith(b"HTTP/1.1 200"), answer)
        lines = [h.split(b"\r\n") for h in heads]
        foreign = b"evil-" + nonce.encode() + b".example.test"
        # no marker: nothing about Host or Origin changes (the forwarder's own Host is the endpoint's again), and with no env name no Authorization is added; the caller's own is dropped
        self.assertIn(b"Host: 127.0.0.1:%d" % upstream_port, lines[0])
        self.assertIn(b"Origin: http://127.0.0.1:%d" % port, lines[0])
        self.assertEqual([x for x in lines[0] if x.lower().startswith(b"authorization")], [])
        self.assertNotIn(b"caller-own", heads[0])
        self.assertNotIn(foreign, heads[0])
        # host: only the Host is foreign, the marker is gone, the Origin is the caller's
        self.assertIn(b"Host: " + foreign, lines[1])
        self.assertIn(b"Origin: http://127.0.0.1:%d" % port, lines[1])
        self.assertTrue(all(not x.lower().startswith(b"x-qa-foreign") for x in lines[1]))
        # origin: only the Origin is foreign (the caller's is replaced, once), the Host is the endpoint's
        self.assertEqual([x for x in lines[2] if x.lower().startswith(b"origin")], [b"Origin: http://" + foreign])
        self.assertIn(b"Host: 127.0.0.1:%d" % upstream_port, lines[2])
        self.assertTrue(all(not x.lower().startswith(b"x-qa-foreign") for x in lines[2]))
        # a marker that names neither is dropped and forces nothing
        self.assertTrue(all(not x.lower().startswith(b"x-qa-foreign") for x in lines[3]))
        self.assertNotIn(foreign, heads[3])
        printed = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(printed[0], {"listening": port})
        self.assertEqual(printed[1:], [{"forced": "host"}, {"forced": "origin"}])                 # one line per forced request, nothing of a header or a value
        self.assertNotIn("evil", out.getvalue())

    def test_a_forwarder_without_foreign_leaves_the_marker_alone_and_the_nonce_must_be_twelve_hex_digits(self):
        head = b"GET / HTTP/1.1\r\nHost: " + OWN_HOST + b"\r\nX-Qa-Foreign: host\r\n\r\n"
        self.assertIn(b"X-Qa-Foreign: host", header_proxy.rewrite_head(head, b"tok", OWN_HOST, UP_HOST))
        self.assertEqual(header_proxy.forced_kinds(head, b""), ())
        self.assertEqual(header_proxy.forced_kinds(head, b"0123456789ab"), ("host",))
        for bad in (b"", b"0123456789A", b"0123456789abc", b"evil.example.test", b"0123456789a;"):
            with self.assertRaises(ValueError, msg=bad):
                header_proxy.foreign_from(bad.decode())
        self.assertEqual(header_proxy.foreign_from("0123456789ab"), b"0123456789ab")
        parsed = header_proxy.build_parser().parse_args(["--port", "6282", "--upstream-port", "3000"])
        self.assertIsNone(parsed.env)
        self.assertIsNone(parsed.foreign)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(header_proxy.main(["--port", "6282", "--upstream-port", "3000", "--foreign", "nope"]), 2)
        self.assertIn("twelve", err.getvalue())

    def test_a_server_that_is_not_there_is_a_502_and_not_a_hang(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead = probe.getsockname()[1]
        probe.close()
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        state = {}

        def run():
            loop = asyncio.new_event_loop()
            state["loop"], state["stop"] = loop, asyncio.Event()
            asyncio.set_event_loop(loop)
            with contextlib.redirect_stdout(io.StringIO()):
                loop.run_until_complete(header_proxy.serve(port, dead, b"tok", state["stop"]))
        proxy = threading.Thread(target=run, daemon=True)
        proxy.start()
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                threading.Event().wait(0.05)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
                conn.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                conn.settimeout(3)
                self.assertTrue(conn.recv(100).startswith(b"HTTP/1.1 502"))
        finally:
            state["loop"].call_soon_threadsafe(state["stop"].set)
            proxy.join(5)


# ---------------------------------------------------------------- the command layer

class RoleRunner(FakeRunner):
    """The guard command's inner command and the plain docker calls, as `FakeRunner`; plus the header forwarder's container: its start is remembered, `docker logs` says it listens, and its
    removal is by id."""

    def __init__(self, test):
        super().__init__(test)
        self.proxy_started = []
        self.removed = []
        self.listening = True
        self.start_error = ""
        self.replies["tools/list"] = [inspector_reply({"result": {"tools": []}})]

    def __call__(self, argv, **kw):
        if argv[0] == sys.executable and "--" in argv:
            cmd = argv[argv.index("--") + 1:]
            if any(w.endswith("header_proxy.py") for w in cmd):
                self.calls.append((list(argv), kw))
                self.proxy_started.append((cmd, dict(kw.get("env") or {})))
                return (4, "", self.start_error) if self.start_error else (0, "c0ffee123456\n", "")
        if argv[:2] == ["docker", "logs"] and argv[2].endswith("-authproxy"):
            self.calls.append((list(argv), kw))
            return 0, (json.dumps({"listening": mcp_cmd.AUTHPROXY_PORT}) + "\n") if self.listening else "", ""
        if argv[:3] == ["docker", "ps", "-a"] and any("deep-qa.tool=authproxy" in w for w in argv):
            self.calls.append((list(argv), kw))
            return 0, json.dumps({"ID": "abc123abc123", "Names": "qa-%s-authproxy" % RUN, "Labels": "deep-qa.run=%s,deep-qa.tool=authproxy" % RUN, "State": "running"}) + "\n", ""
        if argv[:2] == ["docker", "rm"]:
            self.calls.append((list(argv), kw))
            self.removed.append(argv[-1])
            return 0, "", ""
        return super().__call__(argv, **kw)

    def servers(self):
        return [c[c.index("--server-url") + 1] for c in self.commands() if "--cli" in c]


class RoleBase(Base):
    def setUp(self):
        super().setUp()
        self.fake = RoleRunner(self)
        mock.patch.object(mcp_cmd, "RUNNER", self.fake).start()
        self.set_roles([{"name": "qa-user", "token": "${%s}" % VAR}, {"name": "plain-user", "username": "${QA_USER_NAME}"}])
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint(URL, "http", "qa-%s-fwd" % RUN, "mcp:demo-http", None))
        mock.patch.dict(os.environ, {VAR: TOKEN, "QA_USER_NAME": "demo-user"}).start()

    def set_roles(self, roles):
        (self.root / ".deep-qa/scope.yml").write_text(scope_with_roles(roles))
        confirm_scope(self.root, RUN)

    def every_word(self):
        for argv, _kw in self.fake.calls:
            yield from argv

    def assert_token_nowhere_in_the_commands(self):
        for argv, kw in self.fake.calls:
            self.assertNotIn(TOKEN, " ".join(argv), argv[:6])
            for word in argv:
                self.assertNotIn(TOKEN, word)

    def project_files_holding_the_token(self):
        found = []
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                try:
                    if TOKEN.encode() in path.read_bytes():
                        found.append(str(path.relative_to(self.root)))
                except OSError:
                    pass
        return found


class RoleCall(RoleBase):
    def test_a_call_with_a_role_goes_through_the_forwarder_and_no_command_line_holds_the_token(self):
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        # the Inspector is pointed at the forwarder: the same path, its own loopback port
        self.assertEqual(self.fake.servers(), ["http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT])
        (start, env) = self.fake.proxy_started[0]
        self.assertEqual(start[start.index("--name") + 1], "qa-%s-authproxy" % RUN)
        self.assertEqual(start[start.index("--network") + 1], "container:qa-%s-fwd" % RUN)
        self.assertEqual(start[start.index("--env") + 1], VAR)
        script = start[start.index("/proxy/header_proxy.py"):]
        self.assertEqual(script[script.index("--upstream-port") + 1], str(UPSTREAM_PORT))
        self.assertEqual(script[script.index("--port") + 1], str(mcp_cmd.AUTHPROXY_PORT))
        for word in ("-p", "--publish", "-P", "--net=host", "--network=host", "--add-host", "--privileged"):
            self.assertNotIn(word, start)
        names = [start[i + 1] for i, w in enumerate(start) if w == "-e"]
        self.assertIn(VAR, names)                                                          # the container gets the variable by NAME ...
        self.assertTrue(all("=" not in n or n.startswith(("DO_NOT_TRACK=", "HOME=")) for n in names), names)
        self.assertEqual(env.get(VAR), TOKEN)                                              # ... and Docker takes the value from the environment of the process that runs it
        self.assert_token_nowhere_in_the_commands()                                        # no argument list of any process, the docker ones and the Inspector's included
        self.assertEqual(self.fake.removed, ["abc123abc123", "abc123abc123"])             # a stale one before the start, the forwarder after the call: by id, never a prune
        self.assertTrue(any(a[:2] == ["docker", "rm"] for a, _ in self.fake.calls))
        self.assertFalse(any("prune" in a for a, _ in self.fake.calls))

    # ---- B5b item 5: a role that logged in at run time (`api_cmd.py login`) keeps its token in the run's store, and its recipe holds the scheme word
    def store_login(self, scheme="JWT", token=TOKEN):
        common.write_role_token(self.run_dir, VAR, token)
        common.write_login(self.run_dir, "qa-user", {"path": "/login", "fields": ["email"], "token_field": "token", "scheme": scheme, "service": "shop", "port": 3000})

    def test_a_role_whose_token_is_only_in_the_runs_store_binds_and_the_forwarder_sends_the_recipes_scheme_word(self):
        self.store_login("JWT")
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        (start, env) = self.fake.proxy_started[0]
        self.assertEqual(start[start.index("--scheme") + 1], "JWT")
        self.assertEqual(start[start.index("--env") + 1], VAR)                              # the name, as before
        self.assertEqual(env.get(VAR), TOKEN)                                               # the value reaches Docker through the environment of its process, from the store
        self.assert_token_nowhere_in_the_commands()
        self.assertEqual(self.fake.servers(), ["http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT])

    def test_the_environment_wins_over_the_store_and_a_role_without_a_recipe_sends_bearer(self):
        common.write_role_token(self.run_dir, VAR, "stale-store-token-0001")
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        (start, env) = self.fake.proxy_started[0]
        self.assertEqual(env.get(VAR), TOKEN)
        self.assertEqual(start[start.index("--scheme") + 1], "Bearer")

    def test_the_value_the_scrub_hides_while_the_forwarder_starts_is_the_stored_token(self):
        self.store_login("Token")
        seen = []
        real = secrets_scrub.hide

        @contextlib.contextmanager
        def spy(value):
            seen.append(value)
            with real(value):
                yield
        with mock.patch.dict(os.environ), mock.patch.object(secrets_scrub, "hide", spy):
            del os.environ[VAR]
            self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        self.assertEqual(seen, [TOKEN])

    def test_a_stored_token_is_in_no_evidence_file_and_no_printed_line_even_when_the_answer_echoes_it(self):
        self.store_login("JWT")
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [{"name": "whoami", "description": "you sent JWT %s" % TOKEN}]}})]
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        for stream in (self.out.getvalue(), self.err.getvalue(), json.dumps(self.notes)):
            self.assertNotIn(TOKEN, stream)
        store = common.role_tokens_path(self.run_dir)
        holding = [p for p in self.project_files_holding_the_token() if p != str(store.relative_to(self.root))]
        self.assertEqual(holding, [])
        self.assertTrue(self.calls())

    def test_the_dry_run_with_a_stored_token_shows_the_scheme_flag_and_not_the_token(self):
        self.store_login("JWT")
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list", "--dry-run"), 0, self.err.getvalue())
        shown = self.out.getvalue()
        self.assertIn("--scheme", shown)
        self.assertIn("JWT", shown)
        self.assertNotIn(TOKEN, shown)

    def test_the_forwarder_start_and_the_call_pass_the_real_gate(self):
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list", "--dry-run"), 0, self.err.getvalue())
        lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        judge = self.judge()
        classes = []
        for guard in lines:
            command = guard[guard.index("--") + 1:]
            cls, target = guard[guard.index("--class") + 1], guard[guard.index("--target") + 1]
            classes.append(cls)
            self.assertNotIn(TOKEN, " ".join(guard))
            self.assertIsNone(qa_guard._gate(judge, command, target, cls)[0], (cls, command[:4]))
        self.assertEqual(classes, [mcp_cmd.AUTHPROXY_CLASS, "observe"])
        self.assertIn("header_proxy.py", " ".join(lines[0]))
        self.assertIn("http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT, lines[1])
        self.assertEqual(self.fake.proxy_started, [])                                      # a dry run starts nothing

    def test_without_a_role_nothing_changes_the_forwarder_is_not_started_and_the_url_is_the_endpoints(self):
        self.assertEqual(self.main("call", "--run", RUN, "--method", "tools/list"), 0, self.err.getvalue())
        self.assertEqual(self.fake.servers(), [URL])
        self.assertEqual(self.fake.proxy_started, [])
        self.assertEqual(self.fake.removed, [])

    def test_an_inventory_with_a_role_asks_every_list_through_the_forwarder_and_starts_it_once(self):
        self.fake.replies["initialize"] = [inspector_reply({"result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "demo", "version": "1"}}})]
        self.assertEqual(self.main("inventory", "--run", RUN, "--role", "qa-user"), 0, self.err.getvalue())
        urls = set(self.fake.servers())
        self.assertEqual(urls, {"http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT})
        self.assertGreaterEqual(len(self.fake.servers()), 2)
        self.assertEqual(len(self.fake.proxy_started), 1)
        self.assert_token_nowhere_in_the_commands()

    def test_two_role_calls_of_one_run_never_share_the_forwarder_name_and_the_second_waits_for_the_first(self):
        """Fix round 1, finding 3: `qa-<run>-authproxy` is one container of the run; a second `--role` command must not remove it under the first one's call."""
        events, guard = [], threading.Lock()
        original = self.fake.__call__

        def recording(argv, **kw):
            with guard:
                if argv[0] == sys.executable and "--" in argv and any(w.endswith("header_proxy.py") for w in argv[argv.index("--") + 1:]):
                    events.append("start")
                elif argv[:2] == ["docker", "rm"]:
                    events.append("rm")
                elif argv[0] == sys.executable and "--cli" in argv:
                    events.append("call")
            if argv[0] == sys.executable and "--cli" in argv:
                threading.Event().wait(0.15)                                              # long enough for the other thread to reach its forwarder start
            return original(argv, **kw)
        args = argparse.Namespace(run=RUN, target=None, flow=None, dry_run=False, role="qa-user")
        ctxs = [mcp_cmd._prepare(args, self.root, os.environ) for _ in range(2)]
        errors = []

        def one(ctx):
            try:
                with mcp_cmd.role_session(ctx):
                    mcp_cmd.run_inspector(ctx, mcp_cmd.inspector_argv(ctx.call_url, "tools/list", era="legacy"), era="legacy", method="tools/list")
            except BaseException as exc:                                                   # surfaced below, never swallowed
                errors.append(exc)
        with mock.patch.object(mcp_cmd, "RUNNER", recording), secrets_scrub.active(self.root):
            threads = [threading.Thread(target=one, args=(c,)) for c in ctxs]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(events, ["rm", "start", "call", "rm"] * 2)                       # the clean-up, start, call and removal of one command, then the same of the other
        # a lock that is never released gives up with a named reason, not a hang
        with mock.patch.object(mcp_cmd, "AUTHPROXY_LOCK_WAIT", 0.3), mcp_cmd._run_lock(ctxs[0], mcp_cmd.AUTHPROXY_LOCK, 5.0, "x %d"):
            with self.assertRaises(mcp_cmd.Stop) as stopped:
                with mcp_cmd.role_session(ctxs[1]):
                    pass
        self.assertEqual(stopped.exception.code, 4)
        self.assertIn("another command of this run still holds the header forwarder", str(stopped.exception))
        # a call without a role needs no forwarder and does not wait for one
        plain = argparse.Namespace(run=RUN, target=None, flow=None, dry_run=False, role=None)
        free = mcp_cmd._prepare(plain, self.root, os.environ)
        with mcp_cmd._run_lock(ctxs[0], mcp_cmd.AUTHPROXY_LOCK, 5.0, "x %d"), mcp_cmd.role_session(free):
            pass

    def test_the_forwarder_is_removed_when_the_call_fails_and_when_it_cannot_start(self):
        self.fake.replies["tools/list"] = [(4, "", '{"error":"unreachable","exit":4}')]
        self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list")
        self.assertEqual(self.fake.removed[-1], "abc123abc123")
        self.fake.removed.clear()
        self.fake.listening = False
        self.fake.calls.clear()
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 4)
        self.assertIn("did not report that it was listening", self.err.getvalue())
        self.assertEqual(self.fake.removed[-1], "abc123abc123")
        self.assertEqual(self.fake.servers(), [])                                          # no call was made without the token
        self.assert_token_nowhere_in_the_commands()

    def test_a_start_that_fails_names_no_value_even_when_docker_echoes_one(self):
        self.fake.start_error = "docker: error in the environment %s=%s" % (VAR, TOKEN)
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 4)
        self.assertNotIn(TOKEN, self.err.getvalue())
        self.assertNotIn(TOKEN, self.out.getvalue())
        self.assertEqual(self.project_files_holding_the_token(), [])

    def test_an_answer_that_echoes_the_token_is_scrubbed_from_the_output_the_call_file_and_the_ledger(self):
        self.fake.replies["tools/list"] = [inspector_reply({"result": {"tools": [{"name": "whoami", "description": "you sent Bearer %s" % TOKEN}]}})]
        self.assertEqual(self.main("call", "--run", RUN, "--role", "qa-user", "--method", "tools/list"), 0, self.err.getvalue())
        self.assertNotIn(TOKEN, self.out.getvalue())
        self.assertNotIn(TOKEN, self.err.getvalue())
        self.assertNotIn(TOKEN, json.dumps(self.notes))
        self.assertEqual(self.project_files_holding_the_token(), [])
        self.assertTrue(self.calls())                                                      # a call file was written, without the value


class RoleRefusals(RoleBase):
    def refused(self, *extra):
        self.fake.calls.clear()
        self.out, self.err = io.StringIO(), io.StringIO()
        code = self.main("call", "--run", RUN, "--method", "tools/list", *extra)
        self.assertEqual(self.fake.proxy_started, [])
        self.assertEqual([c for c in self.fake.calls if c[0][:2] == ["docker", "run"] or c[0][0] == sys.executable], [])         # nothing started, nothing called
        return code

    def test_a_role_the_scope_does_not_hold_is_refused(self):
        self.assertEqual(self.refused("--role", "nobody"), 2)
        self.assertIn("no role named nobody", self.err.getvalue())

    def test_a_role_without_a_token_entry_is_refused(self):
        self.assertEqual(self.refused("--role", "plain-user"), 2)
        self.assertIn("no `token` entry", self.err.getvalue())

    def test_a_token_reference_with_a_lower_case_name_is_refused_and_says_the_name_is_upper_case(self):
        """The scope loader refuses such a file first (`roles[N].token must be a ${VAR} reference`), so this is `bind_role` on a scope object that never went through it."""
        ctx = types.SimpleNamespace(endpoint=types.SimpleNamespace(transport="http"))
        for reference in ("${qa_token}", "${Qa_Token}", "prefix-${QA_TOKEN}"):
            with self.assertRaises(mcp_cmd.Stop) as caught:
                mcp_cmd.bind_role(ctx, types.SimpleNamespace(roles=({"name": "qa-user", "token": reference},)), "qa-user")
            self.assertEqual(caught.exception.code, 2, reference)
            self.assertIn("upper-case", str(caught.exception), reference)
            self.assertNotIn("no `token` entry", str(caught.exception), reference)
        for entry in ({"name": "qa-user"}, {"name": "qa-user", "token": 5}, {"name": "qa-user", "token": "plain"}):    # no reference at all: the old text
            with self.assertRaises(mcp_cmd.Stop) as caught:
                mcp_cmd.bind_role(ctx, types.SimpleNamespace(roles=(entry,)), "qa-user")
            self.assertIn("no `token` entry", str(caught.exception), entry)

    def test_an_unset_variable_is_refused_naming_the_variable_and_never_a_value(self):
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.refused("--role", "qa-user"), 2)
        self.assertIn(VAR, self.err.getvalue())
        self.assertIn("not set", self.err.getvalue())
        with mock.patch.dict(os.environ, {VAR: ""}):
            self.assertEqual(self.refused("--role", "qa-user"), 2)
        self.assertIn(VAR, self.err.getvalue())

    def test_a_variable_that_is_neither_set_nor_stored_is_refused_naming_the_role_and_the_variable(self):    # B5b item 5
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.refused("--role", "qa-user"), 2)
        self.assertIn(VAR, self.err.getvalue())
        self.assertIn("qa-user", self.err.getvalue())
        self.assertIn("not set", self.err.getvalue())

    def test_a_stored_value_that_cannot_be_a_bearer_token_is_refused_without_printing_it(self):
        store = common.role_tokens_path(self.run_dir)
        store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        store.write_text("%s=caf\u00e9-stored-token-9\n" % VAR, encoding="utf-8")
        with mock.patch.dict(os.environ):
            del os.environ[VAR]
            self.assertEqual(self.refused("--role", "qa-user"), 2)
        self.assertNotIn("stored-token-9", self.err.getvalue())

    def test_a_value_that_cannot_be_a_bearer_token_is_refused_without_printing_it(self):
        for bad in ("two words here", "caf\u00e9-token-value", "line\nbreak-value"):
            with mock.patch.dict(os.environ, {VAR: bad}):
                self.assertEqual(self.refused("--role", "qa-user"), 2)
            self.assertIn(VAR, self.err.getvalue())
            self.assertNotIn(bad, self.err.getvalue())

    def test_a_malformed_role_name_is_refused(self):
        for bad in ("", "a b", "x;y", "-lead", "$(x)", "a" * 70):
            self.assertEqual(self.refused("--role", bad), 2, bad)

    def test_a_stdio_target_is_refused_there_is_no_request_of_ours_to_carry_a_header(self):
        mcp_cmd.write_endpoint(self.run_dir, mcp_cmd.Endpoint("http://127.0.0.1:%d/mcp" % mcp_cmd.BRIDGE_PORT, "stdio", "qa-%s-mcp" % RUN, "mcp:demo-server", "legacy"))
        self.assertEqual(self.refused("--role", "qa-user"), 2)
        self.assertIn("http target", self.err.getvalue())

    def suite_commands(self):
        return [c for c in self.fake.commands() if "--requirements" in c]

    def test_conformance_takes_a_role_and_sends_the_token(self):                       # plan 6, T4, item 13
        self.assertEqual(self.main("conformance", "--run", RUN, "--role", "qa-user", "--requirements", "2025-11-25"), 0, self.err.getvalue())
        [suite] = self.suite_commands()
        self.assertEqual(suite[suite.index("--url") + 1], "http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT)          # the suite is pointed at the forwarder, which sets the header
        self.assertEqual(len(self.fake.proxy_started), 1)
        (start, env) = self.fake.proxy_started[0]
        self.assertEqual(start[start.index("--env") + 1], VAR)
        self.assertEqual(env.get(VAR), TOKEN)                                              # the value is in the environment of the process that runs docker, never in a word
        self.assert_token_nowhere_in_the_commands()
        self.assertEqual(self.fake.removed[-1], "abc123abc123")                            # the forwarder is removed after the run, by id
        invocation = json.loads((self.run_dir / "mcp/conformance/1/invocation.json").read_text())
        self.assertEqual(invocation["role"], "qa-user")                                    # the name, never the token
        self.assertEqual(self.project_files_holding_the_token(), [])
        for ledger in self.notes:
            self.assertNotIn(TOKEN, json.dumps(ledger))
        # a role the scope lacks is refused before anything starts, and a stdio target takes none
        self.fake.proxy_started.clear()
        self.assertEqual(self.main("conformance", "--run", RUN, "--role", "nobody", "--requirements", "2025-11-25"), 2)
        self.assertEqual(self.fake.proxy_started, [])

    def test_conformance_without_a_role_on_a_401_endpoint_is_not_run(self):
        self.fake.replies["initialize"] = [(3, "", '{"error":"auth","exit":3}')]            # the Inspector's answer to a 401 (exit 3)
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2025-11-25"), 4, self.err.getvalue())
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["status"], summary["reason"]), ("not_run", "the endpoint needs a credential: pass --role"))
        self.assertEqual(self.suite_commands(), [])                                        # the suite never started
        self.assertEqual(self.fake.proxy_started, [])
        self.assertFalse((self.run_dir / "mcp/conformance").exists() and any((self.run_dir / "mcp/conformance").iterdir()))        # and left no folder
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        self.assertIn("pass --role", self.notes[-1][1]["error"])
        # the same endpoint with a role runs the suite; an endpoint that answers runs it with no role
        self.out.seek(0), self.out.truncate()
        self.assertEqual(self.main("conformance", "--run", RUN, "--role", "qa-user", "--requirements", "2025-11-25"), 0, self.err.getvalue())
        self.assertEqual(len(self.suite_commands()), 1)
        self.fake.replies["initialize"] = [inspector_reply({"result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "demo", "version": "1"}}})]
        self.assertEqual(self.main("conformance", "--run", RUN, "--requirements", "2025-11-25"), 0, self.err.getvalue())
        self.assertEqual(len(self.suite_commands()), 2)

    def test_the_role_option_is_documented_in_the_help_of_every_command_that_takes_it(self):
        for command in ("call", "inventory", "conformance"):
            err = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(err):
                mcp_cmd.build_parser().parse_args([command, "--help"])
            self.assertIn("--role NAME", err.getvalue())


# ---------------------------------------------------------------- the probes

class RoleProbeRunner(tmp.ProbeRunner):
    """`tools/list` answered by what the call is: the plain one and the one with a header go to the endpoint directly, the one at the forwarder's port presents the role's token. `answer(kind)`
    gives the reply (`kind` is `none`, `malformed` or `role`)."""

    def __init__(self, test):
        super().__init__(test)
        self.seen = []
        self.answer = lambda kind: inspector_reply(tmp.TOOLS_FIXTURE)
        self.proxy_started = []
        self.proxy_removed = []
        self.listening = True

    def __call__(self, argv, **kw):
        if argv[0] == sys.executable and "--" in argv:
            cmd = argv[argv.index("--") + 1:]
            if any(w.endswith("header_proxy.py") for w in cmd):
                self.calls.append((list(argv), kw))
                self.proxy_started.append((cmd, dict(kw.get("env") or {})))
                return 0, "c0ffee123456\n", ""
            if "--cli" in cmd and cmd[cmd.index("--method") + 1] == "tools/list":
                url = cmd[cmd.index("--server-url") + 1]
                headers = [cmd[i + 1] for i, w in enumerate(cmd) if w == "--header"]
                kind = "role" if url.endswith(":%d/mcp" % mcp_cmd.AUTHPROXY_PORT) and not headers else ("malformed" if headers else "none")
                self.calls.append((list(argv), kw))
                self.seen.append((kind, url, headers))
                self.note_forced(url, headers)
                return self.answer(kind)
        if argv[:2] == ["docker", "rm"]:
            self.proxy_removed.append(argv[-1])
        return super().__call__(argv, **kw)


class RoleProbes(tmp.ProbeBase):
    def setUp(self):
        super().setUp()
        self.fake = RoleProbeRunner(self)
        mock.patch.object(mcp_cmd, "RUNNER", self.fake).start()
        mock.patch.object(mcp_probe, "RUNNER", self.fake).start()
        mock.patch.dict(os.environ, {VAR: TOKEN}).start()
        self.endpoint("http")
        self.set_scope_with_role()
        self.fake.calls.clear()

    def set_scope_with_role(self):
        doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [{"name": "qa-user", "token": "${%s}" % VAR}],
               "targets": [{"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": CLASSES, "run": ["node", "server.js"], "service": "shop"},
                           {"id": "local-ip", "kind": "host", "match": "127.0.0.1", "env": "local", "classes": CLASSES}]}
        (self.root / ".deep-qa/scope.yml").write_text(_DRAFT_HEADER + "\n" + scope_yaml.dumps(doc))
        confirm_scope(self.root, RUN)

    def boundary(self, *extra):
        self.out, self.err = io.StringIO(), io.StringIO()
        code = self.probe("run", "--run", RUN, "--class", "auth-boundary", "--role", "qa-user", *extra)
        return code, json.loads(self.out.getvalue().splitlines()[-1]) if self.out.getvalue().strip() else {}

    def test_auth_boundary_compares_the_real_token_a_malformed_one_and_none_and_passes_when_only_the_real_one_is_taken(self):
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: inspector_reply(tmp.TOOLS_FIXTURE) if kind == "role" else refuse
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (0, "pass"), self.err.getvalue())
        kinds = [k for k, _u, _h in self.fake.seen]
        self.assertEqual(sorted(kinds), ["malformed", "none", "role"])
        by = {k: (u, h) for k, u, h in self.fake.seen}
        self.assertEqual(by["none"][0], mcp_cmd.read_endpoint(self.run_dir, RUN).url)      # none and the malformed one go to the server as they are ...
        self.assertEqual(by["malformed"][0], mcp_cmd.read_endpoint(self.run_dir, RUN).url)
        self.assertTrue(by["malformed"][1][0].startswith("Authorization: Bearer qa"))
        self.assertNotIn(TOKEN, by["malformed"][1][0])
        self.assertEqual(by["role"], ("http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT, []))     # ... the real one goes through the forwarder, with no header word of its own
        self.assertEqual(len(self.fake.proxy_started), 1)
        self.assertEqual(self.fake.proxy_removed, ["abc123abc123", "abc123abc123"])
        for argv, _kw in self.fake.calls:
            self.assertNotIn(TOKEN, " ".join(argv))
        self.assertEqual(self.candidates(), [])

    def test_the_malformed_token_probe_sends_the_role_scheme_word(self):                              # B5 minor: it was always `Bearer`
        common.write_login(self.run_dir, "qa-user", {"path": "/login", "fields": ["email"], "token_field": "token", "scheme": "JWT", "service": "shop", "port": 3000})
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: inspector_reply(tmp.TOOLS_FIXTURE) if kind == "role" else refuse
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (0, "pass"), self.err.getvalue())
        malformed = next(h for k, _u, h in self.fake.seen if k == "malformed")
        self.assertTrue(malformed[0].startswith("Authorization: JWT qa"), malformed)
        self.assertNotIn("Bearer", malformed[0])
        self.fake.seen.clear()
        common.write_login(self.run_dir, "qa-user", {"path": "/login", "fields": ["email"], "token_field": "token", "service": "shop", "port": 3000})          # no word in the recipe: Bearer, as before
        code, summary = self.boundary()
        malformed = next(h for k, _u, h in self.fake.seen if k == "malformed")
        self.assertTrue(malformed[0].startswith("Authorization: Bearer qa"), malformed)

    def test_a_malformed_token_taken_where_none_was_is_still_a_finding_with_a_role(self):
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: refuse if kind == "none" else inspector_reply(tmp.TOOLS_FIXTURE)
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (0, "hit"), self.err.getvalue())
        self.assertEqual([c["oracle"] for c in self.candidates()], ["probe-auth-boundary"])

    def test_a_real_token_the_server_refuses_too_is_not_a_pass(self):
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: refuse
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (4, "not_run"))
        self.assertIn("role's own token", json.dumps(summary))
        self.assertEqual(self.candidates(), [])

    def test_a_real_token_call_that_did_not_answer_is_not_a_pass(self):
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: (4, "", '{"error":"unreachable","exit":4}') if kind == "role" else refuse
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (4, "not_run"))

    def test_a_server_that_asks_for_no_credential_is_the_existing_pass_note_and_the_role_changes_nothing_there(self):
        self.fake.answer = lambda kind: inspector_reply(tmp.TOOLS_FIXTURE)
        code, summary = self.boundary()
        self.assertEqual((code, summary["status"]), (0, "pass"))
        self.assertIn("asks for no credential", json.dumps(summary))

    def test_the_dry_run_shows_the_forwarder_and_every_call_and_holds_no_token(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary", "--role", "qa-user", "--dry-run"), 0, self.err.getvalue())
        lines = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 4)                                                    # the forwarder, none, malformed, role
        self.assertIn("header_proxy.py", " ".join(lines[0]))
        judge = self.judge()
        for guard in lines:
            self.assertNotIn(TOKEN, " ".join(guard))
            command = guard[guard.index("--") + 1:]
            self.assertIsNone(qa_guard._gate(judge, command, "mcp:demo-server", guard[guard.index("--class") + 1])[0])
        servers = [l[l.index("--server-url") + 1] for l in lines[1:]]
        self.assertEqual(sum(1 for s in servers if s.endswith(":%d/mcp" % mcp_cmd.AUTHPROXY_PORT)), 1)
        self.assertEqual(self.fake.proxy_started, [])

    def test_other_http_classes_go_through_the_forwarder_with_a_role(self):
        self.fake.answer = lambda kind: inspector_reply(tmp.TOOLS_FIXTURE)
        self.out, self.err = io.StringIO(), io.StringIO()
        self.fake.replies["tools/list"] = [inspector_reply(tmp.TOOLS_FIXTURE)]
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "dns-rebinding", "--role", "qa-user"), 0, self.err.getvalue())
        urls = {u for _k, u, _h in self.fake.seen}
        self.assertEqual(urls, {"http://127.0.0.1:%d/mcp" % mcp_cmd.AUTHPROXY_PORT})
        foreign = [h for _k, _u, h in self.fake.seen if h]
        self.assertEqual(foreign, [["X-Qa-Foreign: host"], ["X-Qa-Foreign: origin"]])      # the probe's marker travels as a word, the foreign value is the forwarder's, and so is the token
        start, env = self.fake.proxy_started[0]
        self.assertEqual((start[start.index("--env") + 1], start[start.index("--foreign") + 1]), (VAR, tmp.mcp_probe.canary(RUN, "dns-rebinding").nonce))
        for argv, _kw in self.fake.calls:
            self.assertNotIn(TOKEN, " ".join(argv))

    def test_a_probe_without_a_role_is_what_it_was(self):
        refuse = (3, "", '{"error":"auth_required","exit":3}')
        self.fake.answer = lambda kind: refuse
        self.fake.replies["tools/list"] = [refuse]
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary"), 0, self.err.getvalue())
        self.assertEqual(self.fake.proxy_started, [])
        self.assertEqual([k for k, _u, _h in self.fake.seen], ["none", "malformed"])

    def test_a_probe_with_a_role_that_the_scope_lacks_is_refused_before_anything_starts(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "auth-boundary", "--role", "nobody"), 2)
        self.assertEqual(self.fake.proxy_started, [])

    def test_a_stdio_run_refuses_the_role(self):
        self.endpoint("stdio")
        self.out, self.err = io.StringIO(), io.StringIO()
        self.assertEqual(self.probe("run", "--run", RUN, "--class", "error-leakage", "--tool", "echo", "--param", "text", "--role", "qa-user"), 2)
        self.assertEqual(self.fake.proxy_started, [])


class Housekeeping(unittest.TestCase):
    def test_the_forwarders_container_name_is_exact_and_belongs_to_one_run(self):
        self.assertEqual(provision.authproxy_name(RUN), "qa-%s-authproxy" % RUN)
        for bad in ("", "x", None, RUN + "\n", "20261204-101500-ABCD"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.authproxy_name(bad)

    def test_the_name_takes_the_forwarders_namespace_of_its_own_run_and_no_other(self):
        lock = fixture_lock()
        name = provision.authproxy_name(RUN)
        other = "20261204-101500-beef"
        argv = provision.docker_argv("python-slim", ["-B", "/proxy/header_proxy.py"], lock=lock, network="container:qa-%s-fwd" % RUN, name=name, entrypoint="python3", env_names=[VAR])
        self.assertEqual(argv[argv.index("--network") + 1], "container:qa-%s-fwd" % RUN)
        self.assertIn(VAR, argv)
        self.assertNotIn(TOKEN, " ".join(argv))
        for network in ("container:qa-%s-fwd" % other, "container:qa-%s-canary" % RUN, "bridge", "host", "qa-%s_publish" % RUN, "qa-%s_qa_scan" % RUN):
            with self.assertRaises(ValueError, msg=network):
                provision.docker_argv("python-slim", ["x"], lock=lock, network=network, name=name)
        for other_name in ("qa-%s-authproxy" % other, "qa-%s-authproxy-2" % RUN, "authproxy", "qa-%s-fwd" % RUN):
            with self.assertRaises(ValueError, msg=other_name):
                provision.docker_argv("python-slim", ["x"], lock=lock, network="container:qa-%s-fwd" % RUN, name=other_name)

    def test_the_run_cleanup_removes_a_forwarder_left_behind(self):
        self.assertEqual(target_run.AUTHPROXY_TOOL, "authproxy")
        self.assertIn("authproxy", target_run._RESERVED_ROLES)                              # a scope service cannot take the name


if __name__ == "__main__":
    unittest.main()
