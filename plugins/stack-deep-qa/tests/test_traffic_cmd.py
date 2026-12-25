"""Plan 4 task 13: `traffic_cmd.py`, the app's traffic through an allowlisted proxy, turned into an OpenAPI draft and app-model nodes.

No test runs mitmdump, openssl, adb, Maestro or ssh, and none reaches a network: every process seam of `kvm.py` (the runner, the spawner, the port check, the clock, the
process table and the kill) is a fake, `/proc` is a temporary folder, the pinned mitmproxy2swagger of `api_cmd` is a fake, and the Maestro flow is a fake. The commands go
through the real gate of the guard (plan 3 ruling J1), not through a fake judge. The demo app is `com.example.shop`, the demo backends `*.shop.example.test`, the demo host
of a remote run `203.0.113.7` with the login `tester`: neither may ever be printed, written to a file or put in the ledger. The fixture capture is
`tests/fixtures/mitm/flows.har`; every secret in it is a demo value that must never reach `runs/<run>/api/device.har`.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import tempfile
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
from hopmachine import vouch_lease
import api_cmd
import app_model
import common
import devstate
import doctor
import kvm
import provision
import qa_guard
import sshopts
import state
import tools
import traffic_cmd
from scope import draft_text, parse_scope

APP = "com.example.shop"
OTHER = "com.example.other"
SERIAL = "emulator-5554"
HOST = "203.0.113.7"
LOGIN = "tester"
LOCK = provision.load_lock()
FIXTURES_MITM = FIXTURES / "mitm"
RAW_HAR = (FIXTURES_MITM / "flows.har").read_bytes()
DRAFT = (FIXTURES_MITM / "openapi.yaml").read_text(encoding="utf-8")
ROLE_PASSWORD = "Pw-demo-ZZ-4471-secret"
KEY_TEXT, CERT_TEXT = "demo-key-material\n", "demo-cert-material\n"
DEMO_SECRETS = ("demo-bearer-0001", "demo-cookie-0001", "demo-cookie-0002", "demo-api-key-0001", "demo-auth-token-0002", "demo-body-password-0001", "demo-body-secret-0002",
                "demo-access-token-0003", "query-token-0001", "demo-userinfo-0001", "jane.doe@example.test")
HASH = "5ed36f99"
LOOP = "127.0.0.1"
PORT = 43111
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}}]}).replace(
    "third_party: []", "third_party:\n  - https://cdn.example.test").replace(
    "roles: []", "roles:\n  - name: alice\n    password: ${DEEP_QA_ALICE_PASSWORD}").replace(
    "    backends: []", "    backends:\n      - https://api.shop.example.test\n      - https://auth.shop.example.test:8443\n      - https://old.legacy.example.test\n"
                       "      - http://203.0.113.20:8080")
for _n, (_kind, _match) in enumerate((("host", "api.shop.example.test"), ("url", "https://auth.shop.example.test:8443"), ("host", '"*.legacy.example.test"'),
                                      ("host", "admin.shop.example.test"), ("host", "203.0.113.20"))):
    SCOPE += "  - id: t%d\n    kind: %s\n    match: %s\n    env: staging\n    classes: [observe, mutate]\n" % (_n, _kind, _match)
setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project
EXPECTED_ALLOW = [["api.shop.example.test", 443], ["auth.shop.example.test", 8443], ["203.0.113.20", 8080], ["cdn.example.test", 443]]
HANDSHAKE = "Client TLS handshake failed. The client does not trust the proxy's certificate for api.shop.example.test (OpenSSL Error)\n"
DEFAULT_ADB = {"root": (0, "restarting adbd as root\n", ""), "wait": (0, "", ""), "id": (0, "0\n", ""), "push": (0, "1 file pushed\n", ""),
               "install": (0, "copying\ndeep-qa-ca: installed\n", ""), "rm": (0, "", ""), "curl": (0, "200", ""), "reverse": (0, "", ""), "reverse-remove": (0, "", ""), "reverse-list": (0, "", ""),
               "proxy-set": (0, "", ""), "proxy-clear": (0, "", "")}


def adb_key(command):
    """The step of an adb command (the words after `adb -s SERIAL`)."""
    if command[:1] == ["root"]:
        return "root"
    if command[:1] == ["wait-for-device"]:
        return "wait"
    if command[:3] == ["shell", "id", "-u"]:
        return "id"
    if command[:1] == ["push"]:
        return "push"
    if command[:2] == ["shell", "sh"]:
        return "install"
    if command[:3] == ["shell", "rm", "-rf"]:
        return "rm"
    if command[:2] == ["shell", "curl"]:
        return "curl"
    if command[:2] == ["reverse", "--list"]:
        return "reverse-list"
    if command[:1] == ["reverse"]:
        return "reverse-remove" if "--remove" in command else "reverse"
    if command[:5] == ["shell", "settings", "put", "global", "http_proxy"]:
        return "proxy-clear" if command[5] == ":0" else "proxy-set"
    return "other"


class Fake:
    """Every seam of `kvm.py`, recording what happened in one ordered `timeline`; `proc` is a stand-in for `/proc`. The proxy of a session is a process of the fake table that
    leaves the HAR file a real one would (at its hardump path here, in the host's folder there) when it is stopped."""

    def __init__(self, test: unittest.TestCase, proc=None) -> None:
        self.test = test
        self.timeline = []
        self.proc = proc if proc is not None else make_project(test, {})
        self.now = 1000.0
        self.pids = iter(range(6100, 6300))
        self.adb_answers = dict(DEFAULT_ADB)
        self.openssl_req = (0, "", "")
        self.openssl_hash = (0, HASH + "\n", "")
        self.on_req = None                      # called after `openssl req` has written its files (a test plants a link there)
        self.checkend = (0, "Certificate will not expire\n", "")
        self.har = RAW_HAR                      # what the proxy writes when it is stopped (None: nothing)
        self.proxy_log = ""
        self.die_at = None                      # the clock at which the proxy ends by itself
        self.listening = set()
        self.proxy_pid = None
        self.hardump = None
        self.seen = {}                          # what the proxy's files held when it started
        self.seen_config = None
        self.remote_files = {}                  # the host's private folder: name -> text
        self.remote_folders = set()
        self.remote_codes = {}                  # a marker of a remote script -> its exit code
        self.fetch_digest = None                # replaces the sha256 the host answers with
        self.gateway_ports = False
        self.remote_removed = []
        self.remote_stopped = 0

    def reset(self):
        """A new session on the same fake: what a test that runs several captures in a row starts each of them with."""
        proc = self.proc
        self.__init__(self.test, proc)

    # ---- the seams
    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, kw.get("input"), dict(env or {})))
        if argv[0] == "openssl":
            return self.openssl(argv)
        if argv[0] == "ssh":
            return self.ssh(argv, kw.get("input"))
        if argv[0] == "adb":                                   # infrastructure (not guarded): `adb reverse` of the sandbox's ports
            return 0, "", ""
        if len(argv) > 2 and argv[2].endswith("qa_guard.py"):
            tail = argv[argv.index("--") + 1:]
            if tail[:1] == ["adb"]:
                key = adb_key(tail[3:])
                self.timeline.append(("adb", key, tail[3:]))
                return self.adb_answers.get(key, (0, "", ""))
        return 0, "", ""

    def openssl(self, argv):
        if argv[1] == "req":
            if self.openssl_req[0] == 0:
                Path(argv[argv.index("-keyout") + 1]).write_text(KEY_TEXT, encoding="utf-8")
                Path(argv[argv.index("-out") + 1]).write_text(CERT_TEXT, encoding="utf-8")
                if self.on_req is not None:
                    self.on_req(argv)
            return self.openssl_req
        if "-checkend" in argv:
            return self.checkend
        return self.openssl_hash

    def ssh(self, argv, given):
        script = argv[-1]
        token = re.search(r"traffic-([0-9a-f]{12})", script)
        name = re.search(r"traffic-[0-9a-f]{12}/([A-Za-z0-9._/-]+)", script)
        for marker, code in self.remote_codes.items():
            if marker in script:
                return code, "", "ssh: connect to host %s port 22: Connection refused (%s)" % (HOST, LOGIN)
        if script.endswith("ss -ltn"):
            address = "0.0.0.0" if self.gateway_ports else LOOP
            return 0, "State Recv-Q Send-Q Local Address:Port Peer Address:Port\n" + "".join("LISTEN 0 128 %s:%d 0.0.0.0:*\n" % (address, p) for p in sorted(self.listening)), ""
        if "mkdir -m 700" in script and token:
            self.remote_folders.add(token.group(1))
            return 0, "", ""
        if "cat >" in script and name:
            self.remote_files[name.group(1)] = given
            return 0, "", ""
        if "kill -TERM" in script and token:
            self.remote_stopped += 1
            if self.har is not None:
                self.remote_files["raw.har"] = self.har.decode("utf-8")
            return 0, "", ""
        if "sha256sum < \"$f\"" in script and name:
            data = self.remote_files.get(name.group(1))
            if data is None:
                return 3, "", ""
            digest = self.fetch_digest or hashlib.sha256(data.encode("utf-8")).hexdigest()
            return 0, digest + "\n" + data, ""
        if "rm -rf" in script and token:
            self.remote_removed.append(token.group(1))
            self.remote_folders.discard(token.group(1))
            self.remote_files.clear()
            return 0, "", ""
        return 0, "", ""

    def spawn(self, argv, *, env=None, log=None):
        argv = [str(w) for w in argv]
        pid = next(self.pids)
        self.timeline.append(("spawn", argv, pid, dict(env or {})))
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in argv) + b"\0")
        tail = argv[argv.index("--") + 1:]
        self.proxy_pid = pid
        if tail[0] == "ssh":
            self.listening.add(int(re.search(r"--listen-port (\d+)", tail[-1]).group(1)))
            if "-F" in tail:                                                          # a lease: the alias configuration the guarded command line names
                config = Path(tail[tail.index("-F") + 1])
                self.seen_config = {"text": config.read_text(encoding="utf-8"), "mode": stat.S_IMODE(config.stat().st_mode),
                                    "folder_mode": stat.S_IMODE(config.parent.stat().st_mode), "path": str(config)}
        else:
            self.listening.add(int(tail[tail.index("--listen-port") + 1]))
            options = {w.split("=", 1)[0]: w.split("=", 1)[1] for w in tail if "=" in w and not w.startswith("-")}
            self.hardump = options.get("hardump")
            allow = Path(options["allowlist_file"])
            self.seen = {"allow": json.loads(allow.read_text(encoding="utf-8")), "allow_mode": stat.S_IMODE(allow.stat().st_mode), "allow_path": str(allow),
                         "addon": Path(tail[tail.index("-s") + 1]).read_bytes(), "ca": (Path(options["confdir"]) / "mitmproxy-ca.pem").read_text(encoding="utf-8"),
                         "folder_mode": stat.S_IMODE(allow.parent.stat().st_mode), "folder": sorted(os.listdir(str(allow.parent))),
                         "class": tools.required_class(tail, tools.MitmContext(str(self.test.root), self.test.run_id, None))}      # as the gate reads it, the folder made and the proxy not started
            self.seen["gate"] = qa_guard._gate(self.test.judge(), tail, "app:" + APP, "observe")[0]       # the real gate, the folder made and the proxy not started
        if log is not None:
            Path(log).write_text(self.proxy_log, encoding="utf-8")
        return pid

    def port_free(self, port):
        return port not in self.listening

    def kill(self, pid, sig):
        self.timeline.append(("kill", pid, sig))
        folder = self.proc / str(pid)
        if folder.is_dir():
            (folder / "cmdline").unlink()
            folder.rmdir()
        if pid == self.proxy_pid and self.hardump and self.har is not None and sig == signal.SIGTERM:
            Path(self.hardump).write_bytes(self.har)

    def sleep(self, seconds):
        self.now += seconds
        if self.die_at is not None and self.now >= self.die_at and self.proxy_pid is not None and (self.proc / str(self.proxy_pid)).is_dir():
            self.kill(self.proxy_pid, signal.SIGKILL)

    def clock(self):
        return self.now

    # ---- reading the timeline
    def steps(self):
        return [e[1] for e in self.timeline if e[0] == "adb"]

    def adb_commands(self):
        return [e[2] for e in self.timeline if e[0] == "adb"]

    def spawns(self):
        return [e for e in self.timeline if e[0] == "spawn"]

    def index(self, kind, key=None):
        for number, entry in enumerate(self.timeline):
            if entry[0] == kind and (key is None or entry[1] == key):
                return number
        raise AssertionError("no %s %s in %r" % (kind, key, [e[:2] for e in self.timeline]))

    def guarded(self):
        """The guard command line of every guarded step, spawns included."""
        found = [e[1] for e in self.timeline if e[0] == "run" and len(e[1]) > 2 and e[1][2].endswith("qa_guard.py") and "--" in e[1]]
        return found + [e[1] for e in self.timeline if e[0] == "spawn"]


class Base(unittest.TestCase):
    BACKEND = "local-kvm"

    def judge(self):
        """The real judge of this run, its scope confirmed (a run's judge asks for that first)."""
        confirm_scope(self.root, self.run_id)
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), self.run_id, None)

    def ctx(self, allowed=None):
        """Which project and run the gate judges for: what `qa_guard._gate` hands to `tools.required_class`."""
        return tools.MitmContext(str(self.root), self.run_id, allowed)

    def sessions(self):
        """The session folders of this run: what a capture leaves behind when it does not clean up (they live in the run's `mobile/traffic`, no longer in the temporary folder)."""
        traffic = self.run_dir / "mobile" / "traffic"
        return sorted(name for name in os.listdir(str(traffic)) if name.startswith("session-")) if traffic.is_dir() else []

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_id = state.new_run(self.root, "standard")
        self.run_dir = common.paths.run_dir(self.root, self.run_id)
        self.tools_dir = make_project(self, {})
        self.home = make_project(self, {})
        self.tmp = make_project(self, {})
        self.environ = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "TMPDIR": str(self.tmp), "LANG": "C.UTF-8",
                        "DEEP_QA_ALICE_PASSWORD": ROLE_PASSWORD, "SCW_SECRET_KEY": "scw-demo-secret-value", "DEEP_QA_KVM_SSH": "%s@%s" % (LOGIN, HOST)}
        self.fake = Fake(self)
        self.flows = []                                # what the fake Maestro was asked to run
        self.roles = []                                # and as which role (None: as no role)
        self.flow_error = None
        self.mitmdump = self.tools_dir / "mitmproxy/.venv/bin/mitmdump"

        def bin_path(name, bin_name, lock, environ):
            return self.tools_dir / name / bin_name if name != "mitmproxy" else self.mitmdump

        def run_flow(root, run_id, flow, role=None):
            self.flows.append(flow)
            self.roles.append(role)
            self.fake.timeline.append(("flow", flow))
            if self.flow_error is not None:
                raise self.flow_error
            return 0, "{}"

        patchers = [mock.patch.object(kvm, "RUNNER", self.fake.runner), mock.patch.object(kvm, "SPAWN", self.fake.spawn),
                    mock.patch.object(kvm, "PORT_FREE", self.fake.port_free), mock.patch.object(kvm, "KILL", self.fake.kill),
                    mock.patch.object(kvm, "SLEEP", self.fake.sleep), mock.patch.object(kvm, "CLOCK", self.fake.clock),
                    mock.patch.object(kvm, "PROC_ROOT", self.fake.proc), mock.patch.object(kvm, "tunnel_alive", lambda pids: True),
                    mock.patch.object(provision, "bin_path", bin_path), mock.patch.object(tempfile, "tempdir", str(self.tmp)),
                    mock.patch.object(traffic_cmd, "FREE_LOCAL_PORT", lambda: PORT), mock.patch.object(traffic_cmd, "RUN_FLOW", run_flow),
                    mock.patch.object(common, "subprocess", LedgerAppendInProcess()), mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.plant_device()

    def plant_device(self, **over):
        found = dict(backend=self.BACKEND, serial=SERIAL, api=35, adb_server=5037, app=APP, ssh="DEEP_QA_KVM_SSH" if self.BACKEND == "remote-kvm" else None, lease=None,
                     tunnels=[4711] if self.BACKEND == "remote-kvm" else [], emulator_pid=None, ports=[], snapshot=False, adb_started=False)
        found.update(over)
        devstate.save(self.root, self.run_id, devstate.Device(**found))

    def plant_ca(self):
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mitmproxy-ca.pem").write_text(KEY_TEXT + CERT_TEXT, encoding="utf-8")
        (folder / "mitmproxy-ca-cert.pem").write_text(CERT_TEXT, encoding="utf-8")

    def main(self, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if environ is not None:
                with mock.patch.dict(os.environ, environ, clear=True):
                    code = traffic_cmd.main(["--root", str(self.root), *args])
            else:
                code = traffic_cmd.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def capture(self, seconds=30, *extra, expect=0):
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", str(seconds), *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def notes(self):
        found = []
        for line in (self.run_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry.get("event") == "note" and entry.get("detail", {}).get("scanner") == "traffic":
                found.append(entry["detail"])
        return found

    def everything_written(self):
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)

    def har(self):
        return json.loads((self.run_dir / "api" / "device.har").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- what is kept of a capture

class Strip(unittest.TestCase):
    def stripped(self):
        return traffic_cmd.strip_har(json.loads(RAW_HAR))

    def test_har_has_no_bodies_and_no_credential_headers(self):             # Review Focus 3
        har = self.stripped()
        text = json.dumps(har)
        for secret in DEMO_SECRETS:
            self.assertNotIn(secret, text, secret)
        for entry in har["log"]["entries"]:
            self.assertNotIn("postData", entry["request"])
            self.assertNotIn("text", entry["response"]["content"])
            self.assertEqual(entry["request"]["cookies"], [])
            self.assertEqual(entry["response"]["cookies"], [])
            self.assertEqual(set(entry["request"]) - {"method", "url", "httpVersion", "cookies", "headers", "queryString", "headersSize", "bodySize"}, set())
            for message in (entry["request"], entry["response"]):
                for header in message["headers"]:
                    if re.search(r"authorization|cookie|token|key", header["name"], re.I):
                        self.assertEqual(header["value"], "", header)
            self.assertNotIn("serverIPAddress", entry)
            self.assertNotIn("_resourceType", entry)
        first = har["log"]["entries"][0]
        by_name = {h["name"]: h["value"] for h in first["request"]["headers"]}
        self.assertEqual(by_name["Authorization"], "")                          # the header stays, its value does not
        self.assertEqual(by_name["Cookie"], "")
        self.assertEqual(by_name["X-Api-Key"], "")
        self.assertEqual(by_name["Content-Type"], "application/json")           # an ordinary header keeps its value
        self.assertEqual(by_name["User-Agent"], "okhttp/4.12.0")
        self.assertEqual({h["name"]: h["value"] for h in first["response"]["headers"]}["Set-Cookie"], "")
        self.assertEqual({h["name"]: h["value"] for h in first["response"]["headers"]}["X-Auth-Token"], "")

    def test_the_url_keeps_its_path_and_the_names_of_its_query_and_nothing_else(self):
        entries = self.stripped()["log"]["entries"]
        first = entries[0]["request"]
        self.assertEqual(first["url"], "https://api.shop.example.test/v1/orders?token=&page=")
        self.assertEqual(first["queryString"], [{"name": "token", "value": ""}, {"name": "page", "value": ""}])
        self.assertEqual(entries[3]["request"]["url"], "https://auth.shop.example.test:8443/oauth/token")       # no user-info, no fragment
        self.assertEqual([e["request"]["url"] for e in entries][1:3], ["https://api.shop.example.test/v1/orders/1042", "https://api.shop.example.test/v1/orders"])

    def test_a_link_in_a_header_value_loses_its_query_values_fragment_and_user_info(self):
        def header(name, value):
            return {"name": name, "value": value}
        raw = {"log": {"entries": [{"startedDateTime": "2026-12-12T10:00:00.000Z", "time": 1,
                                    "request": {"method": "GET", "url": "https://api.shop.example.test/v1/me",
                                                "headers": [header("Referer", "https://shop.example.test/page?access_token=demo-referer-0001&view=2#frag"),
                                                            header("Origin", "https://user:demo-userinfo-0002@shop.example.test"),
                                                            header("Content-Type", "application/json; charset=utf-8")]},
                                    "response": {"status": 302, "headers": [header("Location", "https://auth.shop.example.test:8443/cb?code=demo-code-0001&state=demo-state-0002"),
                                                                            header("LoCaTiOn", "/cb?code=demo-code-0003"),
                                                                            header("location", "/other#token=demo-fragment-0004"),
                                                                            header("Link", '<https://api.shop.example.test/v1/me?page=2&key2=demo-link-0005>; rel="next", </v1/x?sig=demo-link-0006>; rel="prev"'),
                                                                            header("Content-Location", "/v1/me/1?ticket=demo-ticket-0007"),
                                                                            header("Refresh", "0; url=/next?session2=demo-refresh-0008")],
                                                 "content": {}}}]}}
        har = traffic_cmd.strip_har(raw)
        text = json.dumps(har)
        for secret in ("demo-referer-0001", "demo-userinfo-0002", "demo-code-0001", "demo-state-0002", "demo-code-0003", "demo-fragment-0004", "demo-link-0005", "demo-link-0006",
                       "demo-ticket-0007", "demo-refresh-0008", "#frag"):
            self.assertNotIn(secret, text, secret)
        entry = har["log"]["entries"][0]
        request = {h["name"]: h["value"] for h in entry["request"]["headers"]}
        self.assertTrue(request["Referer"].startswith("https://shop.example.test/page?access_token="))          # the names of the query stay (a masked value may follow)
        self.assertEqual(request["Origin"], "https://shop.example.test")
        self.assertEqual(request["Content-Type"], "application/json; charset=utf-8")
        response = [(h["name"], h["value"]) for h in entry["response"]["headers"]]
        self.assertTrue(response[0][1].startswith("https://auth.shop.example.test"))
        self.assertEqual(response[1:3], [("LoCaTiOn", "/cb?code="), ("location", "/other")])                    # repeated, any case
        self.assertIn("/v1/me?page=", response[3][1])
        self.assertEqual(response[4][1], "/v1/me/1?ticket=")
        self.assertTrue(response[5][1].startswith("0; url=/next?session2="))

    def test_a_token_in_the_first_segment_or_after_whitespace_is_not_kept(self):
        token = "0123456789abcdef0123456789abcdef01234567"
        for value, expected in (("/" + token, "/***"), ("0; url=/" + token + "?a=1", "0; url=/***?a="), ("see /%s/x" % token, "see /***/x"), ("/%s" % token + "/", "/***/"),
                                ("https://%s.example.test/p" % token[:30], "https://%s.example.test/p" % token[:30])):        # a host after // is not a path segment
            self.assertEqual(traffic_cmd._links_cleaned(value), expected, value)
            self.assertNotIn(token, traffic_cmd._header_value(value) if "//" not in value else "")

    def test_a_token_in_a_path_and_a_bearer_credential_next_to_a_link_do_not_reach_the_file(self):
        jwt = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0In0", "demoSignature0001abc"])        # written in pieces: the gate reads a whole one as a secret
        value = "https://web.shop.example.test/reset/%s?lang=en&token=demo-q-0001 Bearer demo-bearer-0010" % jwt
        hexed = "https://web.shop.example.test/verify/0123456789abcdef0123456789abcdef01234567/done?lang=en"
        raw = {"log": {"entries": [{"request": {"method": "GET", "url": "https://api.shop.example.test/x", "headers": [
            {"name": "Referer", "value": value}, {"name": "X-Back", "value": hexed}, {"name": "Link", "value": "</a/%s?x=1>; rel=next" % jwt}]},
                                    "response": {"status": 200}}]}}
        text = json.dumps(traffic_cmd.strip_har(raw))
        for secret in ("eyJhbGciOiJIUzI1NiJ9", "demoSignature0001abc", "demo-q-0001", "demo-bearer-0010", "0123456789abcdef0123456789abcdef01234567"):
            self.assertNotIn(secret, text, secret)
        headers = {h["name"]: h["value"] for h in traffic_cmd.strip_har(raw)["log"]["entries"][0]["request"]["headers"]}
        self.assertTrue(headers["Referer"].startswith("https://web.shop.example.test/reset/***?lang="))        # the shape of the link stays
        self.assertEqual(headers["X-Back"], "https://web.shop.example.test/verify/***/done?lang=")
        self.assertEqual(traffic_cmd._links_cleaned("https://d1234567890abcdef12345678.cdn.example.test/img/logo-large-final-version.png"),
                         "https://d1234567890abcdef12345678.cdn.example.test/img/logo-large-final-version.png")    # a host and a plain long name are not tokens

    def test_what_is_not_an_http_request_is_dropped_and_the_shape_stays_a_har(self):
        har = self.stripped()
        entries = har["log"]["entries"]
        self.assertEqual(len(entries), 5)                                        # the ftp entry and the entry without a request are gone
        self.assertEqual(set(har), {"log"})
        self.assertEqual(har["log"]["version"], "1.2")
        self.assertNotIn("mitmproxy", json.dumps(har["log"]["creator"]))
        for entry in entries:
            self.assertEqual(set(entry), {"startedDateTime", "time", "request", "response", "cache", "timings"})
            self.assertEqual(entry["response"]["content"]["size"] >= 0, True)
        self.assertEqual(entries[0]["response"]["content"], {"size": len('{"id": 1042, "email": "jane.doe@example.test", "secret": "demo-body-secret-0002"}'),
                                                              "mimeType": "application/json"})
        with self.assertRaises(ValueError):
            traffic_cmd.strip_har({"log": {}})
        with self.assertRaises(ValueError):
            traffic_cmd.strip_har([])

    def test_the_result_is_bounded(self):
        many = {"log": {"entries": [{"startedDateTime": "x" * 500, "time": 1e30, "request": {"method": "get", "url": "https://api.shop.example.test/" + "p" * 5000,
                                                                                            "headers": [{"name": "X-H%d" % n, "value": "v" * 5000} for n in range(500)]},
                                     "response": {"status": 200, "statusText": "s" * 500, "headers": [], "content": {"mimeType": "m" * 500}}} for _ in range(40)]}}
        with mock.patch.object(traffic_cmd, "MAX_ENTRIES", 10):
            har = traffic_cmd.strip_har(many)
        self.assertEqual(len(har["log"]["entries"]), 10)
        self.assertIn("10 of 40", har["log"]["comment"])
        entry = har["log"]["entries"][0]
        self.assertLessEqual(len(entry["request"]["headers"]), traffic_cmd.MAX_HEADERS)
        self.assertLessEqual(max(len(h["value"]) for h in entry["request"]["headers"]), traffic_cmd.MAX_VALUE)
        self.assertLessEqual(len(entry["request"]["url"]), traffic_cmd.MAX_URL)
        self.assertEqual(entry["request"]["method"], "GET")
        self.assertLessEqual(len(entry["startedDateTime"]), 40)
        self.assertLessEqual(len(entry["response"]["statusText"]), 64)
        self.assertLessEqual(len(entry["response"]["content"]["mimeType"]), 100)
        self.assertEqual(entry["time"], 0.0)                                       # a number that is not a plausible duration is not kept


# ---------------------------------------------------------------- the allow list

class AllowList(unittest.TestCase):
    def scope(self, text=SCOPE):
        scope = parse_scope(text, {"DEEP_QA_ALICE_PASSWORD": ROLE_PASSWORD})
        self.assertEqual(scope.errors, ())
        return scope

    def test_allowlist_comes_from_backends_and_third_party_only(self):
        pairs, left = traffic_cmd.allow_pairs(self.scope(), APP)
        self.assertEqual([list(p) for p in pairs], EXPECTED_ALLOW)
        self.assertNotIn(("admin.shop.example.test", 443), pairs)              # a target of the scope that is not a backend of the app
        self.assertNotIn(("old.legacy.example.test", 443), pairs)              # a backend that only a wildcard host target covers: left out, and named
        self.assertEqual(left, ["https://old.legacy.example.test"])
        self.assertEqual(traffic_cmd.allow_pairs(self.scope(), OTHER), ([("cdn.example.test", 443)], []))      # another app's backends are not this app's

    def test_a_host_target_covers_any_port_and_a_url_target_only_its_own(self):
        text = SCOPE.replace("https://auth.shop.example.test:8443\n      - https://old", "https://auth.shop.example.test:8443\n      - https://api.shop.example.test:9443\n      - https://old")
        pairs, _left = traffic_cmd.allow_pairs(self.scope(text), APP)
        self.assertIn(("api.shop.example.test", 9443), pairs)                   # the host target of api.shop.example.test takes any port
        self.assertIn(("auth.shop.example.test", 8443), pairs)

    def test_a_secure_websocket_backend_is_the_https_port_of_its_host(self):
        text = SCOPE.replace("      - http://203.0.113.20:8080", "      - wss://api.shop.example.test\n      - ws://203.0.113.20:8080")
        pairs, left = traffic_cmd.allow_pairs(self.scope(text), APP)
        self.assertEqual(left, ["https://old.legacy.example.test"])
        self.assertEqual([list(p) for p in pairs], EXPECTED_ALLOW)            # wss is port 443 of a host target, ws the listed port: no pair twice


# ---------------------------------------------------------------- capture, on this machine

class Local(Base):
    def test_a_capture_keeps_the_stripped_har_and_nothing_else(self):
        self.plant_ca()
        out, _err = self.capture(30)
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["entries"]), ("ran", 5))
        har_file = self.run_dir / "api" / "device.har"
        self.assertEqual(summary["out"], str(har_file))
        self.assertEqual(stat.S_IMODE(har_file.stat().st_mode), 0o600)
        text = self.everything_written() + out
        for secret in DEMO_SECRETS + (ROLE_PASSWORD,):
            self.assertNotIn(secret, text, secret)
        self.assertEqual(len(self.har()["log"]["entries"]), 5)
        notes = self.notes()
        self.assertEqual([(n["status"], n["results"]) for n in notes], [("ran", 5)])

    def test_a_role_value_in_a_path_is_scrubbed_before_the_file_lands(self):
        har = json.loads(RAW_HAR)
        har["log"]["entries"][1]["request"]["url"] = "https://api.shop.example.test/v1/orders/%s" % ROLE_PASSWORD
        self.fake.har = json.dumps(har).encode("utf-8")
        self.plant_ca()
        self.capture(30)
        text = (self.run_dir / "api" / "device.har").read_text(encoding="utf-8")
        self.assertNotIn(ROLE_PASSWORD, text)
        self.assertIn("/v1/orders/***", text)
        self.assertEqual(os.listdir(str(self.run_dir / "api")), ["device.har"])       # the staging folder is gone

    def test_the_proxy_listens_on_the_emulators_host_loopback_and_the_device_uses_it(self):
        self.plant_ca()
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        tail = proxy[proxy.index("--") + 1:]
        self.assertEqual(tail[0], str(self.mitmdump))                                # the pinned mitmdump of the lock
        self.assertEqual(tail[tail.index("--listen-host") + 1], LOOP)
        self.assertEqual(tail[tail.index("--listen-port") + 1], str(PORT))
        self.assertEqual(proxy[proxy.index("--class") + 1], "observe")
        self.assertEqual(proxy[proxy.index("--target") + 1], "app:" + APP)
        self.assertEqual(self.fake.adb_commands()[:2], [["reverse", "tcp:%d" % PORT, "tcp:%d" % PORT],
                                                        ["shell", "settings", "put", "global", "http_proxy", "%s:%d" % (LOOP, PORT)]])
        everything = json.dumps(self.fake.timeline, default=str)
        self.assertNotIn("10.0.2.2", everything)                                     # the emulator's host alias is never used
        self.assertNotIn("0.0.0.0", everything)
        self.assertEqual([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"], [])      # no ssh on a local run

    def test_the_proxy_runs_the_plugins_own_addon_with_every_file_in_the_runs_session_folder(self):       # N1, ruling PF-1: the guard pins both
        self.plant_ca()
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        tail = proxy[proxy.index("--") + 1:]
        self.assertEqual(tools.required_class(tail, self.ctx()), "observe", tail)
        addon = tail[tail.index("-s") + 1]
        self.assertEqual(addon, os.path.realpath(str(PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py")))        # the plugin's file by its real path, not a copy in a temporary folder
        options = {w.split("=", 1)[0]: w.split("=", 1)[1] for w in tail if "=" in w and not w.startswith("-")}
        traffic = self.run_dir / "mobile" / "traffic"
        sessions = {str(Path(options[key]).parent) for key in ("confdir", "allowlist_file", "hardump")}
        self.assertEqual(len(sessions), 1)
        session = Path(sessions.pop())
        self.assertEqual((session.parent, re.fullmatch(r"session-[0-9a-f]{12}", session.name) is not None), (traffic, True))
        self.assertEqual((Path(options["confdir"]).name, Path(options["allowlist_file"]).name, Path(options["hardump"]).name), ("conf", "allow.json", "raw.har"))
        self.assertEqual(self.fake.seen["folder"], ["allow.json", "conf", "proxy.log"])
        self.assertIsNone(self.fake.seen["gate"])                                                                    # the real gate lets it start at `observe`: scope, run and origins agree
        self.assertEqual(self.fake.seen["class"], "observe")                                                       # with the folder really there: only the CA, the builder's allow file, an empty log                          # no copy of the addon: the proxy loads the plugin's file
        self.assertEqual(os.listdir(str(self.tmp)), [])                                                           # and nothing is made in the temporary folder
        for words in (tail[:tail.index("-s") + 1] + [str(self.tmp / "allowlist.py")] + tail[tail.index("-s") + 2:],                    # a copy elsewhere
                      [w.replace(str(session), str(self.tmp)) for w in tail]):                                                       # the files in the temporary folder
            self.assertEqual(tools.required_class(words, self.ctx()), "mutate", words)
        judge = self.judge()                                  # the real gate: the plugin's form passes at `observe`, a copy of the addon does not
        self.assertIsNone(qa_guard._gate(judge, tail, "app:" + APP, "observe")[0])
        copied = tail[:tail.index("-s") + 1] + [str(self.tmp / "allowlist.py")] + tail[tail.index("-s") + 2:]
        self.assertEqual(qa_guard._gate(judge, copied, "app:" + APP, "observe")[0]["reason"], "class-too-low")
        self.assertIsNone(qa_guard._gate(judge, copied, "app:" + APP, "mutate")[0])

    def test_a_project_path_with_a_control_character_is_refused_before_anything_starts(self):          # the one character the guard cannot read as the own capture: a clear stop, never a late class-too-low
        self.plant_ca()
        with mock.patch.object(traffic_cmd.Site, "session_dir", lambda site: site.traffic / ("session-%s\n" % site.token)):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("control character", err)
        self.assertEqual((self.fake.spawns(), self.fake.steps()), ([], []))

    def test_the_dry_run_shows_the_same_pinned_form(self):
        self.plant_ca()
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        self.assertEqual(code, 0, err)
        proxy = json.loads(out)["commands"][0]
        tail = proxy[proxy.index("--") + 1:]
        self.assertEqual(tools.required_class(tail, self.ctx()), "observe", tail)
        self.assertIn(str(self.run_dir / "mobile" / "traffic" / "session-"), " ".join(tail))
        self.assertEqual(self.sessions(), [])

    def test_the_proxy_environment_is_an_allow_list(self):
        self.plant_ca()
        self.capture(30)
        env = self.fake.spawns()[0][3]
        self.assertEqual(set(env) - {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "DO_NOT_TRACK"}, set())
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertNotIn("scw-demo-secret-value", json.dumps(env))
        self.assertNotIn(ROLE_PASSWORD, json.dumps(env))

    def test_the_proxy_gets_the_list_as_a_private_file_by_path_only(self):
        self.plant_ca()
        self.capture(30)
        seen, proxy = self.fake.seen, self.fake.spawns()[0][1]
        self.assertEqual(seen["allow"], {"schema": "deep-qa/proxy-allowlist@1", "allow": EXPECTED_ALLOW})
        self.assertEqual(seen["allow_mode"], 0o600)
        self.assertEqual(seen["folder_mode"], 0o700)
        self.assertEqual(seen["addon"], (PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py").read_bytes())
        self.assertEqual(seen["ca"], (self.run_dir / "mobile/traffic/ca/mitmproxy-ca.pem").read_text(encoding="utf-8"))
        self.assertIn("allowlist_file=" + seen["allow_path"], proxy)
        for host, _port in EXPECTED_ALLOW:
            self.assertFalse([w for w in proxy if host in w], host)                  # the origins are in the file and in no command line

    def test_raw_flows_are_removed_after_conversion_and_on_failure(self):
        self.plant_ca()
        self.capture(30)
        self.assertEqual(self.sessions(), [])                              # the private folder, with the raw flows, is gone
        self.assertNotIn("demo-body-secret-0002", self.everything_written())
        self.assertFalse(list((self.root / ".deep-qa").rglob("raw.har")))
        for how in ("the proxy ends early", "the capture is not a HAR file", "the flow raises", "no file"):
            with self.subTest(how):
                self.fake.reset()
                self.flow_error = None
                if how == "the proxy ends early":
                    self.fake.die_at = self.fake.now + 5
                elif how == "the capture is not a HAR file":
                    self.fake.har = b"{ this is not json"
                elif how == "no file":
                    self.fake.har = None
                else:
                    self.flow_error = RuntimeError("the flow broke")
                args = ["capture", "--run", self.run_id, "--seconds", "30"] + (["--flow", "flows/login.yaml"] if self.flow_error is not None else [])
                if self.flow_error is not None:
                    with self.assertRaises(RuntimeError):
                        self.main(*args)
                else:
                    self.assertEqual(self.main(*args)[0], 4)
                self.assertEqual(self.sessions(), [], how)
                self.assertFalse(list((self.root / ".deep-qa").rglob("raw.har")), how)
                self.assertNotIn("demo-body-secret-0002", self.everything_written(), how)
                self.assertNotIn("demo-bearer-0001", self.everything_written(), how)

    def test_the_proxy_setting_is_cleared_in_finally(self):
        self.plant_ca()
        self.capture(30)
        steps = self.fake.steps()
        self.assertEqual(steps, ["reverse", "proxy-set", "proxy-clear", "reverse-remove"])
        self.assertLess(self.fake.index("adb", "proxy-clear"), self.fake.index("kill"))      # the device is released before the proxy goes
        self.assertEqual(self.fake.adb_commands()[2], ["shell", "settings", "put", "global", "http_proxy", ":0"])
        self.assertEqual(self.fake.adb_commands()[3], ["reverse", "--remove", "tcp:%d" % PORT])
        for how in ("the flow raises", "the proxy ends early", "a signal"):
            with self.subTest(how):
                self.fake.reset()
                self.flow_error = None
                if how == "the flow raises":
                    self.flow_error = RuntimeError("the flow broke")
                elif how == "a signal":
                    self.flow_error = SystemExit(128 + signal.SIGTERM)
                else:
                    self.fake.die_at = self.fake.now + 3
                args = ["capture", "--run", self.run_id, "--seconds", "30"] + (["--flow", "flows/login.yaml"] if self.flow_error is not None else [])
                if self.flow_error is not None:
                    with self.assertRaises(type(self.flow_error)):
                        self.main(*args)
                else:
                    self.assertEqual(self.main(*args)[0], 4)
                self.assertEqual(self.fake.steps(), ["reverse", "proxy-set", "proxy-clear", "reverse-remove"], how)
                self.assertEqual(self.sessions(), [], how)

    def test_a_proxy_that_cannot_be_cleared_is_a_failed_capture_that_says_so(self):
        self.plant_ca()
        self.fake.adb_answers["proxy-clear"] = (1, "", "settings: error")
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4, out + err)
        self.assertIn("http_proxy :0", err)
        note = self.notes()[-1]
        self.assertEqual((note["status"], note["hint"]), ("failed", "proxy-still-set"))
        self.assertFalse((self.run_dir / "api" / "device.har").exists())
        self.assertIn("reverse-remove", self.fake.steps())                           # the rest of the cleanup still ran

    def test_capture_is_bounded_by_its_window_and_the_guard_timeout(self):
        self.plant_ca()
        began = self.fake.now
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        self.assertEqual(int(proxy[proxy.index("--timeout") + 1]), int(30 + traffic_cmd.SETUP_S))       # the guard stops the proxy at the window plus its start and shutdown
        self.assertLessEqual(self.fake.now - began, 30 + 2)
        self.assertGreaterEqual(self.fake.now - began, 30)
        for bad in ("4", "901", "0", "-1", "x", "30.5"):
            self.assertEqual(self.main("capture", "--run", self.run_id, "--seconds", bad)[0], 2, bad)
        self.assertEqual(self.main("capture", "--run", self.run_id)[0], 2)
        for good in (5, 900):
            self.fake.listening.clear()
            self.assertEqual(self.main("capture", "--run", self.run_id, "--seconds", str(good))[0], 0)
        self.assertEqual(int(self.fake.spawns()[-1][1][self.fake.spawns()[-1][1].index("--timeout") + 1]), int(900 + traffic_cmd.SETUP_S))

    def test_a_flow_runs_inside_the_window(self):
        self.plant_ca()
        out, _err = self.capture(30, "--flow", "flows/login.yaml")
        self.assertEqual(self.flows, ["flows/login.yaml"])
        self.assertLess(self.fake.index("adb", "proxy-set"), self.fake.index("flow"))
        self.assertLess(self.fake.index("flow"), self.fake.index("adb", "proxy-clear"))
        self.assertEqual(json.loads(out)["flow_exit"], 0)

    def test_a_capture_flow_runs_as_the_named_role_and_keeps_none_of_its_values(self):                 # plan 6 pilot gap g16: a flow with no role sees only the anonymous calls
        har = json.loads(RAW_HAR)
        request = har["log"]["entries"][1]["request"]
        request["url"] = "https://api.shop.example.test/v1/login?note=%s&x=1" % ROLE_PASSWORD
        request["headers"].append({"name": "X-Demo-Note", "value": "typed %s here" % ROLE_PASSWORD})
        self.fake.har = json.dumps(har).encode("utf-8")
        self.plant_ca()
        out, _err = self.capture(30, "--flow", "flows/login.yaml", "--role", "alice")
        self.assertEqual((self.flows, self.roles), (["flows/login.yaml"], ["alice"]))
        self.assertEqual(json.loads(out)["flow_exit"], 0)
        text = (self.run_dir / "api" / "device.har").read_text(encoding="utf-8") + self.everything_written() + out
        self.assertNotIn(ROLE_PASSWORD, text)                                                        # neither the URL query nor the header kept the typed value
        self.assertIn("note=", text)                                                                 # the query name stays
        self.assertFalse(self.har()["log"]["entries"][1]["request"].get("postData"))                 # and no body
        self.flows.clear()
        self.roles.clear()
        self.capture(30, "--flow", "flows/login.yaml")
        self.assertEqual(self.roles, [None])                                                         # no --role: the flow runs as no role, as before
        self.flows.clear()
        spawned = len(self.fake.spawns())
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--role", "alice")
        self.assertEqual(code, 2)
        self.assertIn("--role needs --flow", err)
        self.assertEqual(len(self.fake.spawns()), spawned)                                           # no proxy was started
        self.assertEqual(self.flows, [])

    def test_a_pinned_app_is_reported_as_pinned(self):                      # TLS handshake failures only -> note, no HAR entries, no claim
        self.fake.har = json.dumps({"log": {"version": "1.2", "creator": {"name": "x", "version": "1"}, "entries": []}}).encode("utf-8")
        self.fake.proxy_log = HANDSHAKE * 3 + "deep-qa-blocked tracker.example.test:443\n"
        self.plant_ca()
        out, err = self.capture(30)
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["entries"], summary["tls_handshake_failures"]), ("pinned", 0, 3))
        self.assertFalse((self.run_dir / "api" / "device.har").exists())
        note = self.notes()[-1]
        self.assertEqual(note["hint"], "pinned")
        self.assertIn("nothing is claimed", note["skipped"])
        self.assertNotIn("status", note)                                             # a skipped scanner: the report says so, and no result is claimed
        self.assertEqual(note["results"], 0)
        self.assertIn("pins its certificates", err)

    def test_an_empty_capture_without_handshake_failures_is_a_failed_run(self):
        self.fake.har = json.dumps({"log": {"entries": []}}).encode("utf-8")
        self.plant_ca()
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        note = self.notes()[-1]
        self.assertEqual((note["status"], note["hint"]), ("failed", "no-traffic"))
        self.assertFalse((self.run_dir / "api" / "device.har").exists())

    def test_some_entries_and_some_handshake_failures_are_a_run_not_a_pin(self):
        self.fake.proxy_log = HANDSHAKE
        self.plant_ca()
        out, _err = self.capture(30)
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["tls_handshake_failures"]), ("ran", 1))
        self.assertEqual(self.notes()[-1]["tls_handshake_failures"], 1)

    def test_the_proxy_logs_no_line_per_flow_and_what_remains_of_its_log_is_masked(self):                     # final fix wave C10
        self.plant_ca()
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        words = next(c for c in json.loads(out)["commands"] if "mitmdump" in " ".join(c))
        self.assertIn("flow_detail=0", words)                                                                        # mitmdump's own per-flow line carries the full URL, query string included
        self.fake.proxy_log = ("GET https://api.shop.example.test/cart?token=Abcdef0123456789Zz HTTP/2.0 200\n" + HANDSHAKE + "deep-qa-blocked tracker.example.test:443\n")
        out, _err = self.capture(30)
        summary = json.loads(out)
        self.assertEqual((summary["tls_handshake_failures"], summary["blocked"]), (1, ["tracker.example.test:443"]))
        self.assertNotIn("Abcdef0123456789Zz", out + _err + json.dumps(self.notes()))

    def test_the_capture_and_the_ca_stop_with_android_only_on_an_ios_device_before_any_ca_work(self):             # final fix wave E
        devstate.remove(self.root, self.run_id)
        devstate.save(self.root, self.run_id, devstate.Device("mac-ssh", None, 18, None, "com.example.shop", "DEEP_QA_MAC_SSH", None, [], None, udid="AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"))
        for command in (("ca-install",), ("ca-install", "--dry-run"), ("capture", "--seconds", "30"), ("capture", "--seconds", "30", "--dry-run")):
            code, out, err = self.main(command[0], "--run", self.run_id, *command[1:])
            self.assertEqual(code, 4, (command, err))
            self.assertIn("Android only", err)
        self.assertFalse((self.run_dir / "mobile" / "traffic").exists())                                         # no certificate authority was made
        self.assertEqual(self.fake.timeline, [])

    def test_the_places_that_down_undoes_are_the_places_a_capture_makes(self):                          # final fix wave E: two modules name the same files
        self.assertEqual(devstate.MARKER_PARTS, tuple(traffic_cmd.FOLDER) + (traffic_cmd.ACTIVE_FILE,))
        self.assertEqual(devstate.CA_PARTS, tuple(traffic_cmd.FOLDER) + (traffic_cmd.CA_FOLDER,))

    def test_blocked_origins_are_counted_and_named(self):
        self.fake.proxy_log = "deep-qa-blocked tracker.example.test:443\ndeep-qa-blocked 203.0.113.99:443\ndeep-qa-blocked tracker.example.test:443\nnoise\n"
        self.plant_ca()
        out, _err = self.capture(30)
        self.assertEqual(json.loads(out)["blocked"], ["tracker.example.test:443", "203.0.113.99:443"])
        self.assertEqual(self.notes()[-1]["blocked"], 2)

    def test_unlisted_backends_are_named_and_a_scope_without_any_origin_is_refused(self):
        self.plant_ca()
        out, _err = self.capture(30)
        self.assertEqual(json.loads(out)["unlisted_backends"], ["https://old.legacy.example.test"])
        bare = SCOPE.replace("third_party:\n  - https://cdn.example.test", "third_party: []")
        bare = re.sub(r"    backends:\n(      - .*\n)+", "    backends: []\n", bare)
        (self.root / ".deep-qa" / "scope.yml").write_text(bare, encoding="utf-8")
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("refuse everything", err)

    def test_capture_needs_the_ca_the_device_trusts(self):
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("ca-install", err)
        self.assertEqual(self.fake.spawns(), [])
        self.assertEqual(self.fake.steps(), [])

    def test_a_missing_mitmproxy_is_refused_with_the_install_command(self):
        self.plant_ca()
        with mock.patch.object(provision, "bin_path", mock.Mock(side_effect=provision.NotInstalled("mitmproxy: not installed"))):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("provision.py install --tool mitmproxy", err)
        self.assertIn("Python 3.12", err)
        self.assertEqual(self.fake.spawns(), [])

    def test_a_proxy_that_never_listens_is_a_failed_run_and_everything_is_undone(self):
        self.plant_ca()
        with mock.patch.object(kvm, "PORT_FREE", lambda port: True):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("did not start listening", err)
        self.assertEqual(self.fake.steps(), [])                                      # the device was never touched
        self.assertEqual(self.sessions(), [])
        self.assertIn("kill", [e[0] for e in self.fake.timeline])                    # and the proxy that was started is stopped
        self.assertEqual(self.notes()[-1]["hint"], "proxy-not-listening")

    def test_a_proxy_that_ends_at_once_says_why_from_its_own_log(self):
        self.plant_ca()
        self.fake.proxy_log = "Error: [Errno 98] Address already in use\n"
        self.fake.die_at = self.fake.now
        with mock.patch.object(kvm, "PORT_FREE", lambda port: True):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("Address already in use", err)

    def test_dry_run_prints_the_guarded_commands_and_runs_nothing(self):
        for command in (("capture", "--seconds", "30"), ("ca-install",)):
            code, out, err = self.main(command[0], "--run", self.run_id, "--dry-run", *command[1:])
            self.assertEqual(code, 0, err)
            document = json.loads(out)
            self.assertEqual(document["schema"], "deep-qa/traffic-dry-run@1")
            self.assertTrue(all(argv[2].endswith("qa_guard.py") and "--" in argv for argv in document["commands"]))
        self.assertEqual(self.fake.spawns(), [])
        self.assertEqual(self.fake.timeline, [])
        self.assertEqual(self.sessions(), [])

    def test_capture_through_the_proxy_passes_the_real_gate(self):                      # plan 3 ruling J1
        judge = self.judge()
        self.assertEqual(judge.state.status, "ok")
        self.plant_ca()
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        self.assertEqual(code, 0, err)
        ran = json.loads(out)["commands"]
        self.capture(30)
        self.main("ca-install", "--run", self.run_id)
        ran += self.fake.guarded()
        shown = classes = 0
        for argv in ran:
            cut = argv.index("--")
            guard, command = argv[:cut], argv[cut + 1:]
            cls = guard[guard.index("--class") + 1]
            self.assertEqual(guard[guard.index("--target") + 1], "app:" + APP)
            self.assertIsNone(qa_guard._gate(judge, command, "app:" + APP, cls)[0], argv)
            self.assertEqual(qa_guard._gate(judge, command, "app:" + OTHER, cls)[0]["reason"], "out-of-scope", argv)
            low = qa_guard._gate(judge, command, "app:" + APP, "observe")[0]
            if cls == "mutate":
                self.assertEqual(low["reason"], "class-too-low", argv)                    # the class of the wrapper is the one the gate needs, not more
                classes += 1
            else:
                self.assertEqual((cls, tools.required_class(command, self.ctx())), ("observe", "observe"))
            shown += 1
        self.assertGreaterEqual(shown, 14)
        self.assertGreaterEqual(classes, 10)

    def test_a_scope_whose_app_target_lacks_mutate_is_refused_by_the_gate(self):
        judge_scope = SCOPE.replace("classes: [observe, mutate, active-scan]", "classes: [observe]")
        (self.root / ".deep-qa" / "scope.yml").write_text(judge_scope, encoding="utf-8")
        judge = self.judge()
        code, out, _err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        proxy, reverse = json.loads(out)["commands"][:2]
        self.assertIsNone(qa_guard._gate(judge, proxy[proxy.index("--") + 1:], "app:" + APP, "observe")[0])
        self.assertEqual(qa_guard._gate(judge, reverse[reverse.index("--") + 1:], "app:" + APP, "mutate")[0]["reason"], "class-not-allowed")

    def plant_killed_capture(self, port=40999):
        token = "a1b2c3d4e5f6"
        marker = self.run_dir / "mobile" / "traffic"
        marker.mkdir(parents=True, exist_ok=True)
        folder = marker / ("session-%s" % token)
        folder.mkdir()
        (folder / "raw.har").write_text("RAW-LEFTOVER", encoding="utf-8")
        common.write_json_atomic(marker / "active.json", {"token": token, "port": port, "remote": False})
        self.plant_ca()
        return folder, marker / "active.json"

    def clear_mobile(self):
        mobile = self.run_dir / "mobile"
        if mobile.is_symlink():
            mobile.unlink()
        else:
            shutil.rmtree(str(mobile), ignore_errors=True)

    def test_a_link_at_any_level_of_the_ca_folder_is_refused_and_nothing_is_written_through_it(self):
        elsewhere = make_project(self, {"mobile/.keep": "", "traffic/.keep": "", "ca/.keep": ""})
        run = self.run_dir
        for level, parent, name, target in (("mobile", run, "mobile", elsewhere / "mobile"), ("traffic", run / "mobile", "traffic", elsewhere / "traffic"),
                                            ("ca", run / "mobile" / "traffic", "ca", elsewhere / "ca")):
            with self.subTest(level):
                self.fake.reset()
                self.clear_mobile()
                parent.mkdir(parents=True, exist_ok=True)
                os.symlink(str(target), str(parent / name))
                code, _out, err = self.main("ca-install", "--run", self.run_id)
                self.assertEqual(code, 4, err)
                self.assertIn(level, err)
                self.assertIn("link", err)
                self.assertEqual(sorted(p.name for p in target.iterdir()), [".keep"], level)                  # nothing was written where the link points
                self.assertEqual([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]], [])
                self.assertEqual(self.fake.steps(), [])

    def test_a_capture_refuses_a_link_in_the_chain_before_it_reads_the_ca(self):
        """The CA is really there behind the link, so the old `is_file()` found it and went on; the refusal must come from the walk, not from "this run has no CA"."""
        for level in ("mobile", "traffic", "ca"):
            with self.subTest(level):
                self.fake.reset()
                self.clear_mobile()
                elsewhere = make_project(self, {})
                target = elsewhere / level
                if level == "mobile":
                    (target / "traffic" / "ca").mkdir(parents=True)
                    ca = target / "traffic" / "ca"
                    os.symlink(str(target), str(self.run_dir / "mobile"))
                elif level == "traffic":
                    (target / "ca").mkdir(parents=True)
                    ca = target / "ca"
                    (self.run_dir / "mobile").mkdir()
                    os.symlink(str(target), str(self.run_dir / "mobile" / "traffic"))
                else:
                    target.mkdir()
                    ca = target
                    (self.run_dir / "mobile" / "traffic").mkdir(parents=True)
                    os.symlink(str(target), str(self.run_dir / "mobile" / "traffic" / "ca"))
                (ca / "mitmproxy-ca.pem").write_text(KEY_TEXT + CERT_TEXT, encoding="utf-8")
                (ca / "mitmproxy-ca-cert.pem").write_text(CERT_TEXT, encoding="utf-8")
                before = sorted(str(p.relative_to(elsewhere)) for p in elsewhere.rglob("*"))
                code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
                self.assertEqual(code, 4, err)
                self.assertIn("link", err)
                self.assertIn(level, err)
                self.assertNotIn("no CA", err)
                self.assertEqual(sorted(str(p.relative_to(elsewhere)) for p in elsewhere.rglob("*")), before)       # no marker, no folder made where the link points
                self.assertEqual(self.fake.spawns(), [])
                self.assertEqual(self.fake.steps(), [])

    def test_a_killed_capture_is_recovered_by_the_next_command_and_its_ca_goes_with_it(self):
        folder, marker = self.plant_killed_capture()
        self.fake.adb_answers["reverse-list"] = (0, "%s tcp:40999 tcp:40999\n" % SERIAL, "")
        code, _out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.adb_commands()[:3], [["shell", "settings", "put", "global", "http_proxy", ":0"], ["reverse", "--list"], ["reverse", "--remove", "tcp:40999"]])
        self.assertFalse(folder.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]]), 1)       # the CA was removed, so a new one was made
        self.assertIn("run's CA was removed", err)
        self.assertEqual(self.sessions(), [])

    def test_a_capture_after_a_killed_one_needs_a_new_ca(self):
        _folder, marker = self.plant_killed_capture()
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("ca-install", err)
        self.assertFalse((self.run_dir / "mobile" / "traffic" / "ca").exists())
        self.assertFalse(marker.exists())
        self.assertEqual(self.fake.spawns(), [])

    def test_a_recovery_that_cannot_restore_the_device_keeps_the_marker_and_says_so(self):
        for answers, said in (({"proxy-clear": (1, "", "settings: error")}, "the device's proxy is still set"), ({"reverse-remove": (1, "", "error")}, "the reverse of the proxy's port"),
                              ({"proxy-clear": (125, "", "refused")}, "the device's proxy is still set")):
            with self.subTest(said, answers=answers):
                self.fake.reset()
                folder, marker = self.plant_killed_capture()
                self.fake.adb_answers = dict(DEFAULT_ADB, **{"reverse-list": (0, "%s tcp:40999 tcp:40999\n" % SERIAL, "")}, **answers)
                code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
                self.assertIn(said, err)
                self.assertIn("could not be undone", err)
                self.assertEqual(self.fake.spawns(), [])                                           # nothing new starts over a device that is still half set
                self.assertTrue(marker.exists())                                                  # the next command tries again
                self.assertFalse(folder.exists())                                                  # what could be removed is removed
                self.assertFalse((self.run_dir / "mobile" / "traffic" / "ca").exists())
                self.assertEqual(code, 4)
                self.assertIn("read mobile/traffic/active.json of the run first", err)                # the hint reads the marker before it deletes anything
                self.assertIn("(skip them when the device is gone)", err)
                self.assertIn("mobile/traffic/ca", err)
                self.assertIn("delete the marker last", err)
                self.assertNotIn("and delete mobile/traffic/active.json", err)
                marker.unlink()

    def test_a_reverse_that_is_no_longer_listed_counts_as_removed(self):               # a restarted device, or a `down` and an `up`: `reverse --remove` fails for it
        folder, marker = self.plant_killed_capture()
        self.fake.adb_answers["reverse-remove"] = (1, "", "error: listener 'tcp:40999' not found")
        code, _out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        self.assertNotIn("reverse-remove", self.fake.steps()[:3])                       # asked first, and nothing to remove
        self.assertFalse(marker.exists())
        self.assertFalse(folder.exists())

    def test_a_reverse_that_is_still_listed_after_a_failed_removal_is_left_and_said(self):
        _folder, marker = self.plant_killed_capture()
        self.fake.adb_answers["reverse-remove"] = (1, "", "error")
        self.fake.adb_answers["reverse-list"] = (0, "%s tcp:40999 tcp:40999\n" % SERIAL, "")
        self.assertEqual(self.main("ca-install", "--run", self.run_id)[0], 4)
        self.assertTrue(marker.exists())

    def test_a_marker_with_a_bad_port_or_token_still_clears_the_proxy(self):
        for what, content in (("a bad port and token", {"token": "not-a-token", "port": "x"}), ("a port out of range", {"token": "a1b2c3d4e5f6", "port": 70000}),
                              ("no port", {"token": "a1b2c3d4e5f6", "port": None}), ("not json", None)):
            with self.subTest(what):
                self.fake.reset()
                marker = self.run_dir / "mobile" / "traffic" / "active.json"
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("{ not json" if content is None else json.dumps(content), encoding="utf-8")
                code, _out, err = self.main("ca-install", "--run", self.run_id)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.fake.adb_commands()[0], ["shell", "settings", "put", "global", "http_proxy", ":0"])
                self.assertNotIn("reverse-list", self.fake.steps()[:2])                                  # no valid port: no reverse is looked for
                self.assertFalse(marker.exists())
                self.assertIn("named no valid", err)
                shutil.rmtree(str(self.run_dir / "mobile"), ignore_errors=True)
        self.fake.reset()
        marker = self.run_dir / "mobile" / "traffic" / "active.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{ not json", encoding="utf-8")
        self.fake.adb_answers["proxy-clear"] = (1, "", "error")
        code, _out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("the device's proxy is still set", err)
        self.assertTrue(marker.exists())                                                                 # the proxy could not be cleared: the marker stays

    def test_a_reverse_that_cannot_be_removed_at_the_end_of_a_capture_but_is_gone_is_not_a_problem(self):
        self.plant_ca()
        self.fake.adb_answers["reverse-remove"] = (1, "", "error: listener not found")
        out, _err = self.capture(30)
        self.assertEqual(json.loads(out)["status"], "ran")
        self.assertEqual(self.fake.steps()[-2:], ["reverse-remove", "reverse-list"])
        self.fake.reset()
        self.fake.adb_answers["reverse-remove"] = (1, "", "error")
        self.fake.adb_answers["reverse-list"] = (0, "%s tcp:%d tcp:%d\n" % (SERIAL, PORT, PORT), "")
        code, out, _err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 0)
        self.assertIn("reverse-left", json.loads(out)["hints"])                                       # still listed after the failed removal: said

    def test_the_capture_ca_is_made_again_when_it_is_expired_or_about_to_be(self):
        self.install_first()
        self.fake.checkend = (1, "Certificate will expire\n", "")
        self.fake.listening.clear()
        out, _err = self.install()
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]]), 2)
        margins = [e[1][e[1].index("-checkend") + 1] for e in self.fake.timeline if e[0] == "run" and "-checkend" in e[1]]
        self.assertIn("3600", margins)                                                                       # an hour before the end
        self.assertEqual(traffic_cmd.RENEW_BEFORE_S, 3600)
        self.assertEqual(json.loads(out)["status"], "ran")

    def test_a_capture_with_an_expired_ca_is_refused_and_says_to_install_again(self):
        self.plant_ca()
        self.fake.checkend = (1, "Certificate will expire\n", "")
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("has expired", err)
        self.assertEqual(self.fake.spawns(), [])
        self.assertEqual(self.sessions(), [])

    def install_first(self):
        code, out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)

    def install(self):
        code, out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        return out, err

    def test_a_recovery_that_cannot_remove_a_folder_keeps_the_marker(self):
        folder, marker = self.plant_killed_capture()
        with mock.patch.object(traffic_cmd.shutil, "rmtree", lambda *a, **k: None):
            code, _out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("a private folder is left on this machine", err)
        self.assertTrue(marker.exists())
        self.assertTrue(folder.exists())


# ---------------------------------------------------------------- capture, on the host of a remote device

class Remote(Base):
    BACKEND = "remote-kvm"

    def setUp(self):
        super().setUp()
        self.plant_ca()

    def ssh_calls(self):
        return [e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"]

    def test_the_proxy_runs_on_the_host_through_the_kvm_ssh_builder(self):
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        cut = proxy.index("--")
        command = proxy[cut + 1:]
        host = kvm.host_from_env(self.root, self.run_id, os.environ)
        self.assertEqual(command[:-1], host.command("x")[:-1])                       # the words of `Host.command`: the shared options, the forwards cleared, `--`, the target
        self.assertIn("ClearAllForwardings=yes", command)
        self.assertEqual(command[0], "ssh")
        script = command[-1]
        self.assertIn("--listen-host %s " % LOOP, script)
        self.assertRegex(script, r"--listen-port [0-9]{5} ")
        self.assertIn('"$HOME"', script)
        self.assertIn(".cache/deep-qa/tools/mitmproxy/12.3.1/.venv/bin/mitmdump", script)       # the pinned install on the host, not this machine's
        self.assertNotIn(str(self.tools_dir), script)
        self.assertIn("exec timeout --signal=TERM %d " % int(30 + traffic_cmd.SETUP_S), script)      # the host ends the proxy by itself when the guard's limit does
        self.assertIn("allowlist_file=", script)
        self.assertEqual(proxy[proxy.index("--class") + 1], "observe")
        self.assertEqual(int(proxy[proxy.index("--timeout") + 1]), int(30 + traffic_cmd.SETUP_S))
        self.assertEqual(self.fake.steps(), ["reverse", "proxy-set", "proxy-clear", "reverse-remove"])
        self.assertNotIn("10.0.2.2", json.dumps(self.fake.timeline, default=str))

    def test_the_command_on_the_host_reads_observe_in_its_one_exact_shape(self):                  # N1, ruling PF-1: the host's folder, only after `ssh`
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        command = proxy[proxy.index("--") + 1:]
        self.assertEqual(command[0], "ssh")
        self.assertEqual(tools.required_class(command), "observe", command)
        script = command[-1]
        self.assertRegex(script, r'-s "\$HOME"/\.cache/deep-qa/traffic-[0-9a-f]{12}/allowlist\.py ')
        self.assertEqual(tools.required_class(command[:-1] + [script.replace("allowlist.py", "evil.py")]), "mutate")            # a host's addon of another name
        self.assertEqual(tools.required_class(command[:-1] + [script.replace("--set hardump=", "--set hardump=/tmp")]), "mutate")  # a file outside the session's folder
        self.assertNotEqual(tools.required_class(["bash", "-c", script]), "observe")                                               # not by ssh: `$HOME` is this machine's

    def test_the_files_reach_the_host_by_stdin_and_never_by_a_command_line(self):
        self.capture(30)
        files = self.fake.remote_files
        self.assertEqual(set(files) - {"raw.har"}, set())                            # removed with the folder at the end
        uploads = [e for e in self.ssh_calls() if e[2] is not None]
        self.assertEqual(sorted(re.search(r"traffic-[0-9a-f]{12}/([\w./-]+)", e[1][-1]).group(1) for e in uploads), ["allow.json", "allowlist.py", "conf/mitmproxy-ca.pem"])
        for _kind, argv, given, _env in [e for e in self.ssh_calls() if e[2] is not None]:
            self.assertNotIn(KEY_TEXT.strip(), " ".join(argv))
            self.assertTrue(given)
        allow = next(e for e in uploads if "allow.json" in e[1][-1])[2]
        self.assertEqual(json.loads(allow), {"schema": "deep-qa/proxy-allowlist@1", "allow": EXPECTED_ALLOW})
        self.assertTrue(all("umask 077" in e[1][-1] for e in uploads))

    def test_raw_flows_are_fetched_with_a_checksum_and_deleted_on_both_sides(self):
        out, _err = self.capture(30)
        self.assertEqual(json.loads(out)["entries"], 5)
        self.assertEqual(self.fake.remote_stopped, 1)
        self.assertEqual(len(self.fake.remote_removed), 1)
        self.assertEqual(self.fake.remote_folders, set())
        self.assertEqual(self.sessions(), [])
        fetch = next(e for e in self.ssh_calls() if "sha256sum" in e[1][-1] and "cat \"$f\"" in e[1][-1])
        self.assertIn("-le %d" % traffic_cmd.RAW_LIMIT, fetch[1][-1])                # bounded on the host before anything is read
        self.assertLess(self.fake.timeline.index(fetch), max(i for i, e in enumerate(self.fake.timeline) if e[0] == "run" and e[1][0] == "ssh" and "rm -rf" in e[1][-1]))
        self.assertNotIn("demo-body-secret-0002", self.everything_written())

    def test_a_capture_that_does_not_match_its_checksum_is_not_read_and_the_folders_still_go(self):
        self.fake.fetch_digest = "0" * 64
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4, out + err)
        self.assertIn("sha256", err)
        self.assertFalse((self.run_dir / "api" / "device.har").exists())
        self.assertEqual(len(self.fake.remote_removed), 1)
        self.assertEqual(self.sessions(), [])

    def test_the_host_folder_is_removed_when_the_capture_fails_too(self):
        self.fake.die_at = self.fake.now + 5
        code, _out, _err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertEqual(len(self.fake.remote_removed), 1)
        self.assertEqual(self.fake.remote_stopped, 1)
        self.assertEqual(self.fake.steps(), ["reverse", "proxy-set", "proxy-clear", "reverse-remove"])

    def test_a_folder_that_cannot_be_removed_is_said_loudly(self):
        self.fake.remote_codes["rm -rf"] = 255
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertIn("a private folder is left on the host", err)
        self.assertIn("folder-left", json.loads(out)["hints"])
        self.assertTrue((self.run_dir / "mobile" / "traffic" / "active.json").exists())      # the next command finds it again
        self.assertNotIn(HOST, err + out)

    def test_a_host_without_the_pinned_mitmproxy_is_refused_before_anything_starts(self):
        self.fake.remote_codes["exit 21"] = 21
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("not installed on the host", err)
        self.assertIn("lease.py prepare", err)
        self.assertEqual(self.fake.spawns(), [])
        self.assertEqual(self.fake.remote_folders, set())
        self.assertNotIn(HOST, err)

    def test_a_proxy_that_listens_beyond_the_hosts_loopback_is_refused_and_undone(self):
        self.fake.gateway_ports = True
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("listens beyond the host's loopback address", err)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(len(self.fake.remote_removed), 1)

    def test_a_host_named_by_a_bare_ip_address_is_refused_with_the_reason(self):
        for named in (HOST, "2001:db8::7"):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", environ=dict(self.environ, DEEP_QA_KVM_SSH=named))
            self.assertEqual(code, 4, named)
            self.assertIn("bare IP address", err)
            self.assertIn("login@address", err)
            self.assertNotIn(named, err)
        self.assertEqual(self.fake.spawns(), [])
        code, _out, _err = self.main("capture", "--run", self.run_id, "--seconds", "30", environ=dict(self.environ, DEEP_QA_KVM_SSH="ci-host"))        # a name of the ssh configuration is fine
        self.assertEqual(code, 0)

    def test_a_remote_ca_install_verifies_through_the_proxy_on_the_host(self):
        out, _err = self.main("ca-install", "--run", self.run_id)[1:]
        self.assertTrue(json.loads(out)["verified"])
        self.assertEqual(len(self.fake.remote_removed), 1)
        self.assertEqual(self.fake.steps()[7:], ["reverse", "proxy-set", "curl", "proxy-clear", "reverse-remove"])
        self.assertEqual(self.fake.steps()[:2], ["root", "wait"])

    def test_the_host_is_never_shown_or_kept(self):
        self.capture(30)
        self.main("ca-install", "--run", self.run_id)
        text = self.everything_written()
        self.assertNotIn(HOST, text)
        self.assertNotIn(LOGIN, text)

    def test_a_dead_tunnel_is_refused(self):
        with mock.patch.object(kvm, "tunnel_alive", lambda pids: False):
            code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 4)
        self.assertIn("tunnel", err)
        self.assertEqual(self.fake.spawns(), [])

    def test_remote_dry_run_shows_the_ssh_command_and_runs_nothing(self):
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        self.assertEqual(code, 0, err)
        proxy = json.loads(out)["commands"][0]
        self.assertEqual(proxy[proxy.index("--") + 1], "ssh")
        self.assertEqual(self.ssh_calls(), [])
        judge = self.judge()
        self.assertIsNone(qa_guard._gate(judge, proxy[proxy.index("--") + 1:], "app:" + APP, "observe")[0])


# ---------------------------------------------------------------- capture, on a leased machine

LEASE_IP, LEASE_USER, LEASE_ID = "203.0.113.9", "ubuntu", "lease-one"


class Leased(Base):
    """The machine is a lease: its record holds an address and a login, and the guarded command line must hold neither."""
    BACKEND = "remote-kvm"

    def setUp(self):
        super().setUp()
        os.environ.pop("DEEP_QA_KVM_SSH")
        os.environ["DEEP_QA_SSH_KEY"] = str(self.home / "id_demo")
        import lease
        record = {"id": LEASE_ID, "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                  "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASE_IP, "ssh_user": LEASE_USER, "prepared_at": "2026-12-12T12:00:00Z"}
        lease.save_record(self.root, record)
        vouch_lease(self.root, record, os.environ)                                    # the key file of the state home vouches for the address of the record (rr-lease)
        self.plant_device(ssh="lease", lease=LEASE_ID)
        self.plant_ca()

    def test_the_guarded_command_names_an_alias_and_no_address(self):
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        command = proxy[proxy.index("--") + 1:]
        self.assertEqual(command[0], "ssh")
        self.assertEqual(command[1], "-F")
        self.assertEqual(command[3:5], ["--", "deepqa-lease-%s" % LEASE_ID])
        self.assertEqual(len(command), 6)                                              # ssh -F FILE -- ALIAS SCRIPT: no `-o`, no `-l`, no `-i`
        everything = json.dumps(self.fake.guarded())
        for private in (LEASE_IP, LEASE_USER, str(self.home / "id_demo")):
            self.assertNotIn(private, everything)
        self.assertIn("--listen-host %s " % LOOP, command[-1])
        self.assertEqual(self.fake.steps(), ["reverse", "proxy-set", "proxy-clear", "reverse-remove"])

    def test_the_alias_configuration_holds_the_machine_and_the_shared_options_and_is_removed_with_the_session(self):
        self.capture(30)
        seen = self.fake.seen_config
        self.assertEqual((seen["mode"], seen["folder_mode"]), (0o600, 0o700))
        lines = [line.strip() for line in seen["text"].splitlines()]
        self.assertEqual(lines[0], "Host deepqa-lease-%s" % LEASE_ID)
        for wanted in ("HostName " + LEASE_IP, "User " + LEASE_USER, "IdentityFile " + str(self.home / "id_demo"), "IdentitiesOnly yes", "StrictHostKeyChecking accept-new",
                       "UserKnownHostsFile " + str(self.root / ".deep-qa" / "leases" / (LEASE_ID + ".known_hosts")), "BatchMode yes", "IdentityAgent none"):
            self.assertIn(wanted, lines)
        for setting in sshopts.SAFE_SETTINGS + (sshopts.CLEAR_FORWARDINGS,):
            self.assertIn(setting.replace("=", " ", 1), lines)                          # every option of the shared set, forwards cleared (command-only calls)
        self.assertEqual(self.sessions(), [])                                # the configuration went with the session's private folder
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file() and path.name != "leases.json":                          # the lease's own record holds its address; nothing the capture wrote does
                self.assertNotIn(LEASE_IP, path.read_text(encoding="utf-8", errors="replace"), str(path))

    def test_the_configuration_is_removed_when_the_capture_fails(self):
        self.fake.die_at = self.fake.now + 5
        self.assertEqual(self.main("capture", "--run", self.run_id, "--seconds", "30")[0], 4)
        self.assertEqual(self.sessions(), [])

    def test_a_capture_on_a_lease_passes_the_real_gate_and_the_guard_sees_no_address(self):          # plan 3 ruling J1
        judge = self.judge()
        self.assertEqual(judge.state.status, "ok")
        code, out, err = self.main("capture", "--run", self.run_id, "--seconds", "30", "--dry-run")
        self.assertEqual(code, 0, err)
        ran = json.loads(out)["commands"]
        self.capture(30)
        ran += self.fake.guarded()
        checked = 0
        for argv in ran:
            cut = argv.index("--")
            command = argv[cut + 1:]
            cls = argv[argv.index("--class") + 1]
            self.assertIsNone(qa_guard._gate(judge, command, "app:" + APP, cls)[0], argv)
            self.assertEqual(qa_guard._gate(judge, command, "app:" + OTHER, cls)[0]["reason"], "out-of-scope", argv)
            self.assertFalse([w for w in argv if LEASE_IP in w or LEASE_USER in w], argv)
            checked += command[0] == "ssh"
        self.assertEqual(checked, 2)                                                   # the dry run's proxy and the real one

    def test_the_command_on_a_lease_reads_observe_in_its_one_exact_shape(self):
        self.capture(30)
        proxy = self.fake.spawns()[0][1]
        command = proxy[proxy.index("--") + 1:]
        self.assertEqual(command[0], "ssh")
        self.assertEqual(tools.required_class(command), "observe", command)

    def test_a_lease_whose_record_is_a_bare_ip_is_not_refused_as_one(self):
        code, _out, err = self.main("capture", "--run", self.run_id, "--seconds", "30")
        self.assertEqual(code, 0, err)
        self.assertNotIn("bare IP", err)

    def test_the_other_ssh_calls_keep_their_lease_command_line(self):                 # the files, the listeners and the stop are not guarded: kvm.Host.command, as before
        self.capture(30)
        calls = [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"]
        self.assertTrue(calls)
        for argv in calls:
            self.assertEqual(argv[argv.index("-F") + 1], os.devnull)
            self.assertIn(LEASE_IP, argv)


# ---------------------------------------------------------------- the CA

class Ca(Base):
    def install(self, *extra, expect=0):
        code, out, err = self.main("ca-install", "--run", self.run_id, *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def test_ca_install_makes_the_ca_pushes_it_removes_it_and_verifies_through_the_proxy(self):
        self.plant_device(ports=[41001])
        out, _err = self.install()
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["ca"], summary["verified"]), ("ran", HASH + ".0", True))
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(sorted(os.listdir(str(folder))), ["mitmproxy-ca-cert.pem", "mitmproxy-ca.pem"])           # the key alone is not left
        self.assertEqual((folder / "mitmproxy-ca.pem").read_text(encoding="utf-8"), KEY_TEXT + CERT_TEXT)          # the key and the certificate, as mitmproxy loads its authority
        self.assertEqual((folder / "mitmproxy-ca-cert.pem").read_text(encoding="utf-8"), CERT_TEXT)             # what goes to the device carries no key
        self.assertEqual(stat.S_IMODE((folder / "mitmproxy-ca.pem").stat().st_mode), 0o600)
        req = next(e[1] for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"])
        self.assertIn("basicConstraints=critical,CA:TRUE", req)
        self.assertEqual(req[req.index("-days") + 1], "1")                        # the CA lives as long as the run's device, a day at most
        steps = self.fake.steps()
        self.assertEqual(steps[:6], ["root", "wait", "id", "push", "push", "install"])
        self.assertEqual(steps[6], "rm")                                              # the files of the install are removed from the device
        commands = self.fake.adb_commands()
        cert, script = commands[3][2], commands[4][2]
        for path in (cert, script):
            self.assertRegex(path, r"^/sdcard/deepqa-[0-9a-f]{12}\.(pem|sh)$")
        self.assertEqual(commands[3][1], str(folder / "mitmproxy-ca-cert.pem"))
        self.assertEqual(commands[4][1], str(PLUGIN / "skills/mobile-qa/assets/android/install-system-ca.sh"))
        self.assertEqual(commands[5], ["shell", "sh", script, cert, HASH + ".0"])
        self.assertEqual(commands[6], ["shell", "rm", "-rf", cert, script])
        self.assertTrue(any(e[0] == "run" and e[1][:5] == ["adb", "-s", SERIAL, "reverse", "tcp:41001"] for e in self.fake.timeline))      # adbd restarted: the sandbox's ports again
        curl = next(c for c in commands if c[:2] == ["shell", "curl"])
        self.assertEqual(curl[curl.index("-x") + 1], "%s:%d" % (LOOP, PORT))
        self.assertTrue(curl[-1].startswith("https://") and curl[-1].endswith("/"))
        self.assertEqual(steps[7:], ["reverse", "proxy-set", "curl", "proxy-clear", "reverse-remove"])
        note = self.notes()[-1]
        self.assertEqual((note["status"], note["results"], note["ca"], note["verified"]), ("ran", 1, HASH + ".0", True))
        self.assertEqual(self.sessions(), [])

    def test_a_link_at_a_file_of_the_ca_folder_is_refused_and_nothing_is_written_through_it(self):
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        for name in ("mitmproxy-ca.pem", "mitmproxy-ca-cert.pem", "key.pem"):
            with self.subTest(name):
                self.fake.reset()
                shutil.rmtree(str(self.run_dir / "mobile"), ignore_errors=True)
                folder.mkdir(parents=True)
                outside = make_project(self, {"keep.txt": "outside-sentinel"}) / "keep.txt"
                os.symlink(str(outside), str(folder / name))
                code, _out, err = self.main("ca-install", "--run", self.run_id)
                self.assertEqual(code, 4, err)
                self.assertIn(name, err)
                self.assertEqual(outside.read_text(encoding="utf-8"), "outside-sentinel")
                self.assertEqual([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]], [])
                self.assertEqual(self.fake.steps(), [])
                self.assertEqual(sorted(os.listdir(str(folder))), [name])                  # the link is still there and is all there is: nothing was made beside it

    def test_a_link_planted_while_openssl_runs_is_not_followed(self):
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        for name in ("mitmproxy-ca.pem", "mitmproxy-ca-cert.pem"):
            with self.subTest(name):
                self.fake.reset()
                shutil.rmtree(str(self.run_dir / "mobile"), ignore_errors=True)
                outside = make_project(self, {"keep.txt": "outside-sentinel"}) / "keep.txt"
                self.fake.on_req = lambda argv, n=name, o=outside: os.symlink(str(o), str(folder / n))
                code, _out, err = self.main("ca-install", "--run", self.run_id)
                self.assertEqual(code, 4, err)
                self.assertIn(name, err)
                self.assertEqual(outside.read_text(encoding="utf-8"), "outside-sentinel")
                self.assertEqual([n for n in os.listdir(str(folder)) if n.startswith(".make-")], [])        # the work folder is removed on this path too

    def test_openssl_writes_into_a_work_folder_of_its_own_that_never_outlives_the_call(self):
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        self.install()
        req = next(e[1] for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"])
        key, cert = Path(req[req.index("-keyout") + 1]), Path(req[req.index("-out") + 1])
        self.assertEqual(key.parent, cert.parent)
        self.assertEqual(key.parent.parent, folder)                                      # a fresh folder inside the CA's folder, never the folder itself
        self.assertTrue(key.parent.name.startswith(".make-"))
        self.assertNotIn(key.name, os.listdir(str(folder)))
        self.assertEqual(sorted(os.listdir(str(folder))), ["mitmproxy-ca-cert.pem", "mitmproxy-ca.pem"])
        self.assertEqual(stat.S_IMODE((folder / "mitmproxy-ca-cert.pem").stat().st_mode), 0o600)
        shutil.rmtree(str(self.run_dir / "mobile" / "traffic"))
        self.fake.openssl_req = (1, "", "openssl: error")                                # and on the failure path
        self.install(expect=4)
        self.assertEqual(os.listdir(str(folder)), [])

    def test_an_expired_ca_is_replaced_without_following_anything(self):
        self.install()
        folder = self.run_dir / "mobile" / "traffic" / "ca"
        self.fake.checkend = (1, "Certificate will expire\n", "")
        self.fake.listening.clear()
        self.install()
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]]), 2)
        self.assertEqual(sorted(os.listdir(str(folder))), ["mitmproxy-ca-cert.pem", "mitmproxy-ca.pem"])

    def test_the_ca_is_made_once_per_run(self):
        self.install()
        self.fake.listening.clear()
        self.install()
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][:2] == ["openssl", "req"]]), 1)      # the device and the proxy keep trusting one certificate

    def test_ca_install_failure_is_a_failed_note_not_an_empty_capture(self):    # "system CA not installable on this image" -> hint to use the API 34 image
        cases = (("adb root is refused", {"root": (1, "adbd cannot run as root in production builds\n", "")}),
                 ("the shell is not root", {"id": (0, "2000\n", "")}),
                 ("the script fails", {"install": (1, "deep-qa-ca: failed: chcon\n", "")}),
                 ("the script ends early", {"install": (0, "copying\n", "")}),
                 ("the proxy rejects the certificate", {"curl": (60, "", "curl: (60) SSL certificate problem")}))
        for name, answers in cases:
            with self.subTest(name):
                self.fake.timeline.clear()
                self.fake.listening.clear()
                self.fake.adb_answers = dict(DEFAULT_ADB, **answers)
                code, out, err = self.main("ca-install", "--run", self.run_id)
                self.assertEqual(code, 4, out + err)
                self.assertIn("API 34", err)
                self.assertIn("device.py up --api 34", err)
                note = self.notes()[-1]
                self.assertEqual((note["status"], note["exit"], note["results"]), ("failed", 4, 0))
                self.assertIn("device.py up --api 34", note["error"])
                self.assertEqual(note["hint"], "system-ca")
                self.assertFalse((self.run_dir / "api" / "device.har").exists())
                if "install" in answers:
                    self.assertIn("rm", self.fake.steps())                           # the pushed files are removed on the failure path too
                if "curl" in answers:
                    self.assertEqual(self.fake.steps()[-2:], ["proxy-clear", "reverse-remove"])
                self.assertEqual(self.sessions(), [])
                self.assertEqual(json.loads(out)["status"], "failed")

    def test_a_device_without_curl_or_an_app_without_an_https_backend_is_installed_but_unverified(self):
        self.fake.adb_answers["curl"] = (127, "", "curl: inaccessible or not found")
        out, err = self.install()
        summary = json.loads(out)
        self.assertEqual((summary["verified"], summary["status"]), (False, "ran"))
        self.assertIn("no curl", summary["unverified"])
        note = self.notes()[-1]
        self.assertEqual((note["hint"], note["verified"]), ("ca-unverified", False))
        self.assertEqual(self.fake.steps()[-2:], ["proxy-clear", "reverse-remove"])
        http_only = SCOPE.replace("      - https://api.shop.example.test\n      - https://auth.shop.example.test:8443\n      - https://old.legacy.example.test\n", "")
        (self.root / ".deep-qa" / "scope.yml").write_text(http_only, encoding="utf-8")
        self.fake.timeline.clear()
        out, _err = self.install()
        self.assertIn("no https backend", json.loads(out)["unverified"])
        self.assertEqual([c for c in self.fake.steps() if c in ("curl", "proxy-set")], [])

    def test_a_request_the_guard_refuses_leaves_the_ca_unverified_not_failed(self):           # Task 14, round 1: through an https third_party origin the guard says third-party-observe-only
        recorded = (FIXTURES / "mitm/live/ca-install-third-party-refused.txt").read_text(encoding="utf-8")
        self.assertIn("third-party-observe-only", recorded)
        refusal = '{"verdict": "deny", "reason": "argv-out-of-scope", "argument": "https://cdn.example.test/", "argument_index": 14, "argument_reason": "third-party-observe-only"}'
        self.fake.adb_answers["curl"] = (125, "", refusal)
        out, err = self.install()
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["verified"]), ("ran", False))
        self.assertIn("the guard refused the check request", summary["unverified"])
        self.assertEqual(self.notes()[-1]["hint"], "ca-unverified")
        self.assertEqual(self.fake.steps()[-2:], ["proxy-clear", "reverse-remove"])

    def test_an_image_that_gives_no_root_never_gets_a_push(self):
        self.fake.adb_answers["root"] = (1, "adbd cannot run as root in production builds\n", "")
        self.install(expect=4)
        self.assertEqual(self.fake.steps(), ["root"])

    def test_openssl_that_fails_is_a_failed_note(self):
        self.fake.openssl_req = (1, "", "openssl: error")
        code, out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("openssl", err)
        self.assertEqual(self.notes()[-1]["status"], "failed")
        self.assertEqual(self.fake.steps(), [])
        self.fake.openssl_req = (0, "", "")
        self.fake.openssl_hash = (0, "not a hash\n", "")
        shutil.rmtree(str(self.run_dir / "mobile" / "traffic"))
        code, _out, err = self.main("ca-install", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("could not name", err)
        self.assertEqual(self.fake.steps(), [])


# ---------------------------------------------------------------- the API model

class Openapi(Base):
    def setUp(self):
        super().setUp()
        self.plant_ca()
        self.seen = []

        def fake(argv, **kw):
            argv = [str(w) for w in argv]
            self.seen.append(argv)
            out = Path(argv[argv.index("-o") + 1])
            if len(self.seen) % 2 == 1:                                         # the first pass of a command lists the paths it saw, the second writes the draft
                out.write_text("x-path-templates:\n- ignore:/v1/orders\n- ignore:/v1/orders/{id}\n", encoding="utf-8")
            else:
                out.write_text(DRAFT, encoding="utf-8")
            return 0, "", ""
        patcher = mock.patch.object(api_cmd, "RUNNER", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.capture(30)

    def openapi(self, *extra, expect=0):
        code, out, err = self.main("openapi", "--run", self.run_id, *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def test_openapi_from_traffic_reads_the_stripped_har(self):             # har2openapi argv; the prefix is the backend origin
        out, _err = self.openapi()
        har = self.run_dir / "api" / "device.har"
        self.assertEqual(len(self.seen), 2)                                          # mitmproxy2swagger runs in two passes
        for argv in self.seen:
            self.assertEqual(argv[argv.index("-i") + 1], str(har))                   # the stripped file, never a raw one
            self.assertEqual(argv[argv.index("-p") + 1], "https://api.shop.example.test")      # the backend the capture saw most
            self.assertEqual(argv[argv.index("-f") + 1], "har")
            self.assertFalse({"-e", "--examples", "--headers", "-hd"} & set(argv))
        self.assertEqual((self.run_dir / "api" / "openapi-from-har.yml").read_text(encoding="utf-8"), DRAFT)
        summary = json.loads(out)
        self.assertEqual((summary["prefix"], summary["entries"]), ("https://api.shop.example.test", 3))
        self.assertEqual(summary["draft"]["tool"], "mitmproxy2swagger")
        model = app_model.load(self.root)
        text = json.dumps(model)
        self.assertIn("/v1/orders", text)
        self.assertIn("dynamic", text)
        self.assertIn("api", text)

    def test_the_backend_can_be_named_and_has_to_be_one_of_the_apps(self):
        self.openapi("--backend", "https://auth.shop.example.test:8443/")
        self.assertEqual(self.seen[-1][self.seen[-1].index("-p") + 1], "https://auth.shop.example.test:8443")
        self.openapi("--backend", "https://cdn.example.test", expect=2)               # a third party is not a backend of the app
        self.openapi("--backend", "https://evil.example.test", expect=2)

    def test_keep_decides_which_paths_become_templates(self):
        out, _err = self.openapi("--keep", r"^/v1/orders$")
        self.assertEqual((json.loads(out)["draft"]["kept"], json.loads(out)["draft"]["ignored"]), (1, 1))      # the second path of the first pass stays ignored
        out, _err = self.openapi()
        self.assertEqual((json.loads(out)["draft"]["kept"], json.loads(out)["draft"]["ignored"]), (2, 0))      # the default keeps every path
        self.assertEqual(self.main("openapi", "--run", self.run_id, "--keep", "(")[0], 2)

    def test_no_capture_no_draft(self):
        (self.run_dir / "api" / "device.har").unlink()
        seen = len(self.seen)
        self.openapi(expect=4)
        self.assertEqual(len(self.seen), seen)                                          # nothing ran

    def test_a_capture_without_a_backend_request_draws_nothing(self):
        only_cdn = {"log": {"entries": [e for e in self.har()["log"]["entries"] if "cdn.example.test" in e["request"]["url"]]}}
        common.write_json_atomic(self.run_dir / "api" / "device.har", only_cdn)
        code, _out, err = self.main("openapi", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("no request to a backend", err)


# ---------------------------------------------------------------- the script that runs on the device

class ManualWayOut(unittest.TestCase):
    """The way out by hand in `traffic.md` names what the code really makes and undoes, in an order that reads the marker first and deletes it last."""

    def test_the_doc_names_the_real_folders_the_reverse_the_ca_and_the_order(self):
        text = (PLUGIN / "skills/mobile-qa/references/traffic.md").read_text(encoding="utf-8")
        start = text.index("The way out by hand")
        section = text[start:text.index("\n", start)]
        self.assertIn("runs/<run>/mobile/traffic/session-<token>", section)                          # the session folder `Site.session_dir` makes
        self.assertIn("reverse --remove tcp:<port>", section)
        self.assertIn("runs/<run>/mobile/traffic/ca", section)
        self.assertIn("~/.cache/deep-qa/traffic-<token>", section)
        order = [section.index(word) for word in ("(1) read", "http_proxy :0", "reverse --remove", "(3) Delete the private folders", "(4) Delete the CA folder", "(5) Delete the marker")]
        self.assertEqual(order, sorted(order))
        self.assertIn("last", section[order[-1]:])
        self.assertIn('"session-%s"', Path(traffic_cmd.__file__).read_text(encoding="utf-8"))           # the doc's pattern is the code's folder name


class SessionFolderIsNeverWalked(unittest.TestCase):
    """The session folder of a capture (`runs/<run>/mobile/traffic/session-<token>/`) holds the CA key and the raw HAR, bodies and cookies included. No code that walks a run folder may reach it: every walker
    of the plugin's scripts is listed here with the folder it walks, and a new one fails this test until someone reads it."""
    # (script, the line of the walker as written, white space folded) -> (how many times, where it starts). Never the run folder, `mobile/` or `mobile/traffic/`.
    WALKERS = {
        ('api-qa/scripts/api_results.py', 'with os.scandir(str(folder)) as entries:'): (1, 'one tool folder `api/<tool>/<n>`'),
        ('deep-qa/scripts/app_model.py', 'for child in sorted(folder.iterdir()):'): (1, 'the folder a user passed to `import-pages` (one level, only to name sub-folders that hold `app/` or `pages/` in a warning)'),
        ('deep-qa/scripts/importkit.py', 'names = sorted(entry.name for entry in os.scandir(str(folder)) if entry.name.endswith(".json"))'): (1, "the run's own `candidates/` folder (file names only; it holds candidate files, never a traffic folder)"),
        ('api-qa/scripts/api_results.py', 'names.update("store/" + e.name for e in os.scandir(str(store)))'): (1, "the `store/` folder of one login run (`api/login/<n>/store`, made by Hurl itself; flat file names only, removed one by one without following a link)"),
        ('cli-qa/scripts/cli_cmd.py', 'taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(r"\\d{1,9}\\.json", p.name)]'): (1, 'the run files `<run>/cli/runs`'),
        ('cli-qa/scripts/cli_cmd.py', 'for name in sorted(os.listdir(source_fd)):'): (1, 'the project folder, open by descriptor with no link followed (the copy a regression run works in), never the run'),
        ('cli-qa/scripts/cli_cmd.py', 'for name in sorted(os.listdir(fd)):'): (1, 'the folder of `.bats` files: a folder of the project or `<run>/cli/bats/candidates`, opened part by part with O_NOFOLLOW'),
        ('cli-qa/scripts/cli_fuzz.py', 'return sorted(os.listdir(fd))'): (1, 'a package folder of the project, opened part by part with O_NOFOLLOW'),
        ('cli-qa/scripts/cli_fuzz.py', 'for name in (os.listdir(str(base)) if base.is_dir() and not base.is_symlink() else [])[:2000]:'): (1, "the Go corpus folder inside the scratch copy, after the container is gone"),
        ('cli-qa/scripts/cli_results.py', 'return sorted(folder.iterdir())[:LIMITS["runs"] + 1]'): (1, 'a folder of the cli surface (`runs`, `tui/snapshots`), never the run'),
        ('cli-qa/scripts/tui_cmd.py', 'taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(pattern, p.name)]'): (1, 'the step files `<run>/cli/tui/steps`'),
        ('cli-qa/scripts/cli_discover.py', 'entries = sorted(os.scandir(folder), key=lambda e: e.name)'): (1, "the project's source tree (the completion scripts, man pages and docs it ships), never a run folder: `.deep-qa` is skipped"),
        ('cli-qa/scripts/cli_discover.py', 'for visited, (folder, dirs, files) in enumerate(os.walk(str(source))):'): (1, "the project's source folder, three levels, for the manifest that names the framework's dependency; `.deep-qa` (the runs), `vendor`, `node_modules` and links are skipped, at most 2000 folders"),
        ('cli-qa/scripts/cli_discover.py', 'names = os.listdir(fd)'): (1, "the scratch folder of the CLI surface, `<run>/cli/scratch`, and the folders below it, by descriptor (`_empty_dir`): the one folder a probe may write"),
        ('cli-qa/scripts/cli_discover.py', 'return None if not os.listdir(fd) else "the scratch folder is not empty"'): (1, "the scratch folder of the CLI surface, `<run>/cli/scratch`, by descriptor"),
        ('deep-qa/scripts/app_model.py', 'for folder, dirs, files in os.walk(str(base), followlinks=False):'): (1, "a source tree to import / the plugin's own rule folder"),
        ('deep-qa/scripts/app_model.py', 'for rule in sorted(RULES_DIR.glob("*.yml")):'): (1, "a source tree to import / the plugin's own rule folder"),
        ('mcp-qa/scripts/mcp_cmd.py', 'taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(r"\\d{1,9}\\.json", p.name)]'): (1, 'the call files `<run>/mcp/calls`'),
        ('mcp-qa/scripts/mcp_cmd.py', 'for entry in sorted(results.iterdir())[:2000]:'): (1, 'the result folders of one conformance run `<run>/mcp/conformance/<n>/results`'),
        ('mcp-qa/scripts/mcp_codify.py', 'for folder, dirs, names in os.walk(str(root)):'): (1, "the project's own source tree (a Python or TypeScript file that builds the server object), never a run folder: `.deep-qa`, hidden and test folders are skipped"),
        ('mcp-qa/scripts/mcp_lint.py', 'names = sorted((p for p in base.iterdir() if re.fullmatch(r"\\d{1,9}\\.json", p.name)), key=lambda p: int(p.stem)) if base.is_dir() and not base.is_symlink() else []'): (1, 'the call files `<run>/mcp/calls`'),
        ('mcp-qa/scripts/mcp_results.py', 'return sorted(folder.iterdir())[:LIMITS["checks"]]'): (1, 'a folder of the mcp surface (`calls`, `conformance`, `results`), never the run'),
        ('mcp-qa/scripts/mcp_results.py', 'for other in sorted((run_dir / "candidates").glob("mcp-*.json")):'): (1, "the run's own `candidates/` folder"),
        ('telegram-qa/scripts/tg_purge.py', 'with os.scandir(fd) as entries:'): (1, 'an open descriptor of a folder of the Telegram surface (`telegram/user/ops`, `telegram/user/io/files`, `evidence/telegram`), opened part by part with O_NOFOLLOW from the run folder; never the run or the traffic folder'),
        ('telegram-qa/scripts/tg_results.py', 'return sorted(folder.iterdir())[:LIMITS["folder"] + 1]'): (1, 'a folder of the telegram surface (`seams`, `http`, `rules`, `miniapp`), never the run'),
        ('deep-qa/scripts/cmdkit.py', 'taken = [int(p.name) for p in base.iterdir() if p.name.isdigit()] if base.is_dir() else []'): (1, 'the numbered folders of one tool below `<run>/<surface>/<tool>`'),
        ('deep-qa/scripts/cmdkit.py', 'entries = [(entry.name, entry.is_symlink(), entry.is_dir(follow_symlinks=False)) for entry in os.scandir(str(folder))]'): (1, "the numbered folder that this wrapper made itself, when a refused run removes it (`drop_wrapper_folder`: names only, no link followed, nothing removed unless every entry is one of the wrapper's own files; never a run or the traffic folder)"),
        ('deep-qa/scripts/cmdkit.py', 'inner = [(e.name, e.is_symlink() or not e.is_file(follow_symlinks=False)) for e in os.scandir(str(folder / name))]'): (1, "the numbered folder that this wrapper made itself, when a refused run removes it (`drop_wrapper_folder`: names only, no link followed, nothing removed unless every entry is one of the wrapper's own files; never a run or the traffic folder)"),
        ('deep-qa/scripts/codify.py', 'return sorted(os.listdir(str(folder)))'): (1, 'one flow folder'),
        ('deep-qa/scripts/detect.py', 'with os.scandir(base) as it:'): (1, "the project's source tree"),
        ('api-qa/scripts/api_cmd.py', 'if run.reports and code not in run.result_codes and not any(list(run.folder.glob(pattern)) for pattern in run.reports):'): (1, 'the output folder of one CATS or Schemathesis run (`api/<tool>/<n>`): whether a report file is there, names only'),
        ('deep-qa/scripts/doctor.py', 'found = any((Path(own) / "build-tools" / name / "aapt2").is_file() for name in os.listdir(str(Path(own) / "build-tools")))'): (1, 'the Android SDK folders / the lease key folder of the state home'),
        ('deep-qa/scripts/doctor.py', 'found.extend(path for path in sorted(directory.glob(pattern)) if path.is_file())'): (1, 'the browser install folder (`browser_libs`: the paths of the browser binaries, handed to `ldd`, never read)'),
        ('deep-qa/scripts/doctor.py', 'for entry in os.scandir(str(folder)):'): (1, 'the Android SDK folders / the lease key folder of the state home'),
        ('deep-qa/scripts/doctor.py', 'entries = sorted((entry.name, entry.is_dir(follow_symlinks=False)) for entry in os.scandir(str(folder)))'): (1, 'the names of `runs/` (run ids; each run folder is then read for its one `env.json`, never walked)'),
        ('deep-qa/scripts/doctor.py', 'for entry in os.scandir(str(folder.parent)):'): (1, 'the Android SDK folders / the lease key folder of the state home'),
        ('deep-qa/scripts/doctor.py', 'with os.scandir(entry.path) as inner:'): (1, 'the Android SDK folders / the lease key folder of the state home'),
        ('deep-qa/scripts/findings.py', 'with os.scandir(str(folder)) as entries:'): (1, '`<run>/candidates`'),
        ('deep-qa/scripts/lease.py', 'entries = list(os.scandir(str(folder)))'): (1, 'the lease key folder of the state home'),
        ('deep-qa/scripts/lease.py', 'entries = [e.name for e in os.scandir(str(secret_folder(root, environ))) if e.name.endswith(".env") and paths.ID_RE.fullmatch(e.name[:-4])]'): (1, 'the lease key folder of the state home'),
        ('deep-qa/scripts/lease.py', 'return sorted(e.name[:-5] for e in os.scandir(str(secret_folder(root, environ)))'): (1, 'the lease key folder of the state home'),
        ('deep-qa/scripts/pilot.py', 'with os.scandir(str(path)) as scan:'): (1, "the owner's own folder of Markdown notes (`compare --baseline`), read down to four levels without a link, never a run or the traffic folder"),
        ('deep-qa/scripts/provision.py', 'if not directory.is_dir() or not any(directory.glob("chromium*")):'): (1, 'the browser install folder / its own staging folder'),
        ('deep-qa/scripts/provision.py', 'if not any(directory.glob("%s*" % entry["browser"])):'): (1, 'the browser install folder / its own staging folder'),
        ('deep-qa/scripts/provision.py', 'children = list(stage.iterdir())'): (1, 'the browser install folder / its own staging folder'),
        ('deep-qa/scripts/provision.py', 'for found in list(os.scandir(fd)):'): (1, "the install folder being removed, held by its descriptor (`_rmtree_at`, for a Python whose rmtree has no dir_fd)"),
        ('deep-qa/scripts/provision.py', 'for current, folders, files in os.walk(str(source)):'): (1, "the package folder of a pure-Python source archive that the installer unpacked into its own `.download` staging folder"),
        ('deep-qa/scripts/provision.py', 'for current, folders, files in os.walk(str(directory)):'): (1, "the install folder of one git tool, which the installer made itself (the link check)"),
        ('deep-qa/scripts/provision.py', 'for current, folders, files in os.walk(str(directory), followlinks=False):'): (1, "the install folder of one tool, which the installer made itself (the mode pass)"),
        ('deep-qa/scripts/remote.py', 'with os.scandir(str(folder)) as scan:'): (1, "the project's own `.deep-qa/env/` folder, names only (`push --state`): each file is then read as a plain file without a link, never a run or the traffic folder"),
        ('deep-qa/scripts/remote.py', 'names = [entry.name for entry in os.scandir(str(parent))]'): (1, "the folder of the pulled runs of one lease, names only (`pull --numbered`): each name is matched against the run id, and no copy is opened or walked"),
        ('deep-qa/scripts/pilot.py', 'siblings = [entry.name for entry in os.scandir(str(folder.parent))]'): (1, "the folder of the pulled runs of one lease, names only (`_refuse_incomplete`): it looks for the newest copy of the same run that holds no `incomplete.json`, and opens no copy"),
        ('deep-qa/scripts/remote.py', 'for here, dirs, files in os.walk(str(folder), followlinks=False):'): (1, "the plugin's own folder, when it was installed without git (`_plugin_files`: regular files only, a link is refused)"),
        ('deep-qa/scripts/report.py', 'for path in sorted(folder.glob("web-*.json"))[:MAX_CANDIDATE_FILES]:'): (1, '`<run>/candidates`'),
        ('deep-qa/scripts/secrets_scrub.py', 'for here, dirs, files in os.walk(str(base), followlinks=False):'): (1, "the folder a caller names to `scrub_tree` (a tool's own output folder)"),
        ('deep-qa/scripts/secrets_scrub.py', 'names = sorted(entry.name for entry in os.scandir(str(folder)) if entry.is_dir(follow_symlinks=False))'): (1, "the names of `runs/` (run ids); then only `<run>/secrets/role-tokens.env` is opened, as a plain file without a link (`_run_store_tokens`), never the traffic folder"),
        ('deep-qa/scripts/state.py', 'ids = sorted((p.name for p in runs.iterdir() if p.is_dir() and paths.RUN_ID_RE.fullmatch(p.name)), reverse=True)'): (1, 'the names of `runs/` (run ids)'),
        ('mobile-qa/scripts/build_app.py', 'names = os.listdir(str(android_home / "build-tools"))'): (1, "the Android SDK / the app's source folders"),
        ('mobile-qa/scripts/build_app.py', 'platforms = {int(m.group(1)) for m in (_PLATFORM_RE.fullmatch(n) for n in os.listdir(str(home / "platforms"))) if m}'): (1, "the Android SDK / the app's source folders"),
        ('mobile-qa/scripts/build_app.py', 'found_apks = sorted(glob.glob(os.path.join(glob.escape(str(src / folder)), pattern)))'): (1, "the Android SDK / the app's source folders"),
        ('mobile-qa/scripts/build_app.py', 'with os.scandir(str(source)) as listing:'): (1, "the project copy that `remote.py push` made, from its root (`copy_pushed`): `.deep-qa` is skipped at the top, no link is followed, never a run or the traffic folder"),
        ('mobile-qa/scripts/maestro_cmd.py', 'for here, dirs, files in os.walk(str(self.dst), followlinks=False):'): (1, 'its own copy of a flow folder / the output folder of one Maestro run'),
        ('mobile-qa/scripts/maestro_cmd.py', 'names = sorted(n for n in os.listdir(str(target)) if n.lower().endswith(_FLOW_SUFFIXES))'): (1, 'its own copy of a flow folder / the output folder of one Maestro run'),
        ('mobile-qa/scripts/maestro_cmd.py', 'for path in sorted(out.glob(pattern))[:LOG_FILES]:'): (1, 'its own copy of a flow folder / the output folder of one Maestro run'),
        ('mobile-qa/scripts/maestro_cmd.py', 'names = sorted(os.listdir(str(side)))'): (1, 'its own copy of a flow folder / the output folder of one Maestro run'),
        ('mobile-qa/scripts/mobile_results.py', 'names = sorted(os.listdir(str(here)))'): (1, '`mobile/maestro/<n>`, `mobile/monkey`, `evidence/<surface>` and `candidates`'),
        ('mobile-qa/scripts/mobile_results.py', 'names = ["screenshots/" + n for n in sorted(os.listdir(str(flow_dir / "screenshots")))]'): (1, '`mobile/maestro/<n>`, `mobile/monkey`, `evidence/<surface>` and `candidates`'),
        ('mobile-qa/scripts/mobile_results.py', 'for here, _dirs, files in os.walk(str(folder), followlinks=False):'): (1, '`mobile/maestro/<n>`, `mobile/monkey`, `evidence/<surface>` and `candidates`'),
        ('mobile-qa/scripts/mobile_results.py', 'for here, _dirs, files in os.walk(str(base), followlinks=False):'): (1, '`mobile/maestro/<n>`, `mobile/monkey`, `evidence/<surface>` and `candidates`'),
        ('mobile-qa/scripts/mobile_results.py', 'for other in sorted((run_dir / "candidates").glob("mobile-*.json")):'): (1, '`mobile/maestro/<n>`, `mobile/monkey`, `evidence/<surface>` and `candidates`'),
        ('mobile-qa/scripts/mobsec_cmd.py', 'for here, dirs, files in os.walk(str(base), followlinks=False):'): (2, 'the output folder of one tool (`mobile/jadx/<n>/out`)'),
        ('qa-guard/scripts/approvals.py', 'names = sorted(os.listdir(str(approvals_dir)))'): (1, 'the approvals folder'),
        ('qa-guard/scripts/qa_guard.py', 'names = sorted(os.listdir(str(paths.runs_dir(root))))'): (1, 'the names of `runs/` (run ids)'),
        ('qa-guard/scripts/tools.py', 'names = sorted(os.listdir(folder))[:_MITM_ALLOW_MAX_ENTRIES + 1]'): (1, 'the one session folder it judges (`_mitm_session_ok`: names, and the one `allow.json` it reads)'),
        ('qa-guard/scripts/tools.py', 'inside = os.listdir(conf)'): (1, 'the one session folder it judges (`_mitm_session_ok`: names, and the one `allow.json` it reads)'),
        ('security-qa/scripts/static_import.py', 'folders = sorted(base.iterdir()) if base.is_dir() else []'): (1, '`static/<tool>`'),
        ('security-qa/scripts/static_import.py', 'names = sorted(folder.iterdir()) if folder.is_dir() and not folder.is_symlink() else []'): (1, '`static/<tool>`'),
        ('security-qa/scripts/dast_cmd.py', 'taken = [int(m.group(1)) for m in (pattern.fullmatch(p.name) for p in folder.iterdir()) if m]'): (1, "the run's own `verify/` folder, which holds only the attempt files of the replays: it is a folder of the run, never the run or the traffic folder"),
        ('security-qa/scripts/static_scan.py', 'return sorted(RULES_DIR.glob("*.json"))'): (1, "the project's source tree, the plugin's rule folder and `static/raw`"),
        ('security-qa/scripts/static_scan.py', 'for path in sorted(raw_dir.iterdir()):'): (1, "the project's source tree, the plugin's rule folder and `static/raw`"),
        ('security-qa/scripts/static_scan.py', 'for folder, dirs, files in os.walk(str(root)):'): (2, "the project's source tree, the plugin's rule folder and `static/raw`"),
        ('security-qa/scripts/static_scan.py', 'for here, dirs, files in os.walk(str(folder)):'): (1, "the folder a scanner was given (the project, or a folder of the run for mobsfscan): `scope_files` only counts regular files"),
        ('security-qa/scripts/static_scan.py', 'return folder.is_dir() and any(p.suffix in (".yml", ".yaml") for p in folder.iterdir())'): (1, "the project's source tree, the plugin's rule folder and `static/raw`"),
        ('security-qa/scripts/static_scan.py', 'return base.is_dir() and any(p.is_file() for p in base.rglob("*"))'): (1, "the project's source tree, the plugin's rule folder and `static/raw`"),
        ('web-qa/scripts/origins.py', 'found = sorted(p for p in directory.glob(CHROMIUM_GLOB) if p.is_file())'): (1, 'the browser install folder'),
        ('web-qa/scripts/pw_project.py', 'for path in sorted((project / "specs").rglob("*")):'): (1, "the web project's `specs`"),
        ('web-qa/scripts/pw_project.py', 'names = os.listdir(str(folder))'): (1, "the web project's `results` and `test-results` (only the names of one flow's attempts are read)"),
        ('web-qa/scripts/pw_project.py', 'for name in sorted(os.listdir(str(project))):'): (1, "the web project's top level (only the names are read, to refuse a file `init` did not make)"),
        ('web-qa/scripts/pw_project.py', 'for here, dirs, files in os.walk(str(project / "specs"), followlinks=False):'): (1, "the web project's `specs` (names only, to refuse a link)"),
        ('web-qa/scripts/pw_project.py', 'for here, dirs, files in os.walk(str(folder), followlinks=False):'): (1, "the folder of one attempt under the web project's `test-results` (its `*.har` files)"),
        ('web-qa/scripts/pw_results.py', 'for here, dirs, files in os.walk(str(folder), followlinks=False):'): (1, 'the folder of one flow'),
        ('web-qa/scripts/pw_results.py', 'names = os.listdir(str(results))'): (1, "the web project's `results` (only the names of one flow's attempt logs are read)"),
    }
    SCRUBBED = {"api-qa/scripts/api_cmd.py", "deep-qa/scripts/scanrun.py", "mobile-qa/scripts/mobsec_cmd.py", "mobile-qa/scripts/traffic_cmd.py", "web-qa/scripts/pw_project.py"}
    TRAFFIC_READERS = {"mobile-qa/scripts/traffic_cmd.py", "mobile-qa/scripts/devstate.py", "deep-qa/scripts/report.py", "qa-guard/scripts/tools.py"}

    def scripts(self):
        for path in sorted((PLUGIN / "skills").glob("*/scripts/*.py")):
            yield path.relative_to(PLUGIN / "skills").as_posix(), path.read_text(encoding="utf-8")

    WALK = re.compile(r"os\.walk\(|os\.scandir\(|\.rglob\(|\.glob\(|\.iterdir\(|os\.listdir\(|copytree\(|make_archive\(")

    def test_every_walker_of_the_plugin_is_audited_and_none_starts_at_a_run_or_the_traffic_folder(self):
        found = {}
        for name, text in self.scripts():
            for line in text.splitlines():
                if self.WALK.search(line) and not line.lstrip().startswith("#"):
                    key = (name, " ".join(line.split()))
                    found[key] = found.get(key, 0) + 1
                    self.assertNotRegex(line, r"run_dir\s*[,)]|traffic_dir|FOLDER\b|\"traffic\"", key)
        self.assertEqual(found, {key: count for key, (count, _start) in self.WALKERS.items()}, "a new or changed walker of folders: read where it starts, and list it with its start")
        self.assertTrue(all(start for _count, start in self.WALKERS.values()))

    def test_the_inventory_sees_every_spelling_and_a_second_walker_in_a_listed_file(self):         # the check can fail
        samples = ["for a, b, c in os.walk(x):", "with os.scandir(x) as it:", "list(p.rglob('*'))", "p.glob('**/*')", "p.iterdir()", "os.listdir(x)", "shutil.copytree(a, b)", "shutil.make_archive(a, 'zip', b)"]
        self.assertTrue(all(self.WALK.search(sample) for sample in samples), samples)
        listed = {key for key in self.WALKERS if key[0] == "deep-qa/scripts/state.py"}
        self.assertEqual(len(listed), 1)
        self.assertNotIn(("deep-qa/scripts/state.py", "for p in os.walk(run_dir):"), self.WALKERS)

    def test_the_scrubbing_calls_name_a_folder_of_one_tool_and_the_scripts_that_read_traffic_are_known(self):
        calling = {name for name, text in self.scripts() if "scrub_tree(" in text and "def scrub_tree" not in text}
        self.assertEqual(calling, self.SCRUBBED)
        mention = re.compile(r"\"traffic\"|mobile/traffic")
        self.assertEqual({name for name, text in self.scripts() if mention.search(text)}, self.TRAFFIC_READERS)

    def test_a_planted_session_folder_is_not_opened_by_the_readers_of_a_run(self):
        """Behavioural: the readers that start at a run's `mobile/` or at the whole run read nothing below `traffic/session-*`."""
        import subprocess
        import sys
        root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        run_id = state.new_run(root, "standard")
        session = common.paths.run_dir(root, run_id) / "mobile" / "traffic" / "session-0123456789ab"
        (session / "conf").mkdir(parents=True)
        (session / "conf" / "mitmproxy-ca.pem").write_text("DEMO-CA-KEY\n", encoding="utf-8")
        (session / "raw.har").write_text("DEMO-HAR-BODY\n", encoding="utf-8")
        code = r"""
import json, os, sys
sys.path[:0] = json.loads(sys.argv[1])
opened = []
sys.addaudithook(lambda event, args: opened.append(str(args[0])) if event == "open" and "session-0123456789ab" in str(args[0]) else None)
import report, mobile_results
from pathlib import Path
root = Path(sys.argv[2]); run_id = sys.argv[3]
run_dir = root / ".deep-qa" / "runs" / run_id
(run_dir / "mobile" / "maestro" / "1").mkdir(parents=True)
codes = []
for call in (lambda: report.main(["--root", str(root), "build", "--run", run_id]),
             lambda: mobile_results.main(["--root", str(root), "candidates", "--run", run_id, "--dir", str(run_dir / "mobile" / "maestro" / "1")])):
    try:
        codes.append(call())
    except BaseException as exc:
        codes.append(type(exc).__name__)
print(json.dumps(opened + [codes]))
"""
        done = subprocess.run([sys.executable, "-B", "-c", code, json.dumps([str(p) for p in sys.path if p]), str(root), run_id], capture_output=True, text=True, timeout=120)
        *opened, codes = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(opened, [], done.stderr[-500:])
        self.assertEqual(codes[0], 0, codes)                                                    # the report was really built over the run that holds the session folder
        self.assertTrue((common.paths.run_dir(root, run_id) / "report.md").is_file())


class Script(unittest.TestCase):
    PATH = PLUGIN / "skills/mobile-qa/assets/android/install-system-ca.sh"

    def test_the_install_script_follows_the_documented_method(self):                # TOOLS 5.6; the method itself is run live in Task 14
        text = self.PATH.read_text(encoding="utf-8")
        steps = ["STORE=/system/etc/security/cacerts", "APEX=/apex/com.android.conscrypt/cacerts", "WORK=$(mktemp -d)", "trap 'rm -rf \"$WORK\"' EXIT",
                 "cp \"$APEX\"/* \"$WORK\"/", "mount -t tmpfs tmpfs \"$STORE\"",
                 "cp \"$CERT\" \"$STORE/$NAME\"", "chmod 644", "chcon u:object_r:system_file:s0", "pidof zygote", "pidof zygote64",
                 "nsenter --mount=/proc/\"$1\"/ns/mnt -- /bin/mount --bind \"$STORE\" \"$APEX\""]
        position = -1
        for step in steps:
            found = text.find(step)
            self.assertGreater(found, -1, step)
            self.assertGreater(found + 1, position, step)                               # in the order of the method
            position = found
        self.assertTrue(text.startswith("#!/system/bin/sh\n"))
        self.assertIn("set -e", text)
        self.assertIn('[ "$(id -u)" = "0" ] || fail "not root"', text)                 # nothing is changed unless the shell is root
        self.assertIn('echo "%s"' % traffic_cmd.CA_DONE, text)
        self.assertTrue(text.rstrip().endswith('echo "deep-qa-ca: installed"'))        # the last line is the only proof of success the wrapper accepts
        self.assertIsNone(re.search(r"\bread\b[^;]*\bPPID\b", text))                  # PPID is a read-only variable of the device's shell: a `read` into it fails
        self.assertIsNone(re.search(r"\b(?:curl|wget|nc)\b|https?://|10\.0\.2\.2|\beval\b", text))               # nothing in it reaches a network

    def test_a_process_that_ends_before_its_bind_is_skipped_and_one_that_refuses_is_a_failure(self):        # Task 14, live: "bind mount into 2088", a process of the list that was gone
        import subprocess
        import tempfile
        recorded = (FIXTURES / "mitm/live/ca-install-bind-race.txt").read_text()
        self.assertIn("bind mount into 2088", recorded)
        self.assertIn("installs", recorded)                                                 # alone, on the same image, the method worked: API 35 is not the cause
        text = self.PATH.read_text(encoding="utf-8")
        function = text[text.index("bind() {"):text.index("\n}\n", text.index("bind() {")) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            for pid in ("10", "30"):
                (proc / pid / "ns").mkdir(parents=True)
                (proc / pid / "ns" / "mnt").write_text("")
            fake = Path(tmp) / "bin"
            fake.mkdir()
            nsenter = fake / "nsenter"
            nsenter.write_text('#!/bin/sh\ncase "$1" in *proc/20/*) rm -rf "%s/20"; exit 1;; *proc/30/*) exit 1;; esac\nexit 0\n' % proc)       # 20 ends while nsenter looks at it; 30 refuses and stays
            os.chmod(str(nsenter), 0o755)
            (proc / "20" / "ns").mkdir(parents=True)
            (proc / "20" / "ns" / "mnt").write_text("")

            def run(*pids):
                program = 'PROC=%s; STORE=s; APEX=a; fail() { echo "deep-qa-ca: failed: $1"; exit 1; }\n%s\n%s\necho done' % (
                    proc, function, "\n".join("bind %s" % pid for pid in pids))
                return subprocess.run(["sh", "-c", program], capture_output=True, text=True, env={"PATH": "%s:%s" % (fake, os.environ["PATH"])}, timeout=30)
            self.assertEqual(run("10", "99").stdout.strip(), "done")                           # one that works, one that never existed
            self.assertEqual(run("20").stdout.strip(), "done")                                 # gone while nsenter looked: skipped
            (proc / "40").mkdir()                                                               # a live process whose namespace file is missing cannot be bound: not "installed"
            (nsenter).write_text('#!/bin/sh\ncase "$1" in *proc/20/*) rm -rf "%s/20"; exit 1;; *proc/30/*|*proc/40/*) exit 1;; esac\nexit 0\n' % proc)
            self.assertEqual(run("40").stdout.strip(), "deep-qa-ca: failed: bind mount into 40")
            refused = run("30", "10")
            self.assertEqual(refused.stdout.strip(), "deep-qa-ca: failed: bind mount into 30")  # still there and refusing: the script stops

    def test_the_install_script_is_valid_shell_and_stops_at_once_without_arguments(self):
        import subprocess
        self.assertEqual(subprocess.run(["sh", "-n", str(self.PATH)], capture_output=True).returncode, 0)
        done = subprocess.run(["sh", str(self.PATH)], capture_output=True, text=True, stdin=subprocess.DEVNULL)               # the usage check comes before anything is touched
        self.assertEqual((done.returncode, done.stdout.strip()), (1, "deep-qa-ca: failed: usage"))


# ---------------------------------------------------------------- the pins

class Pins(unittest.TestCase):
    def test_mitmproxy_needs_python_3_12_and_the_doctor_says_so(self):
        entry = LOCK["tools"]["mitmproxy"]
        self.assertEqual((entry["source"], entry["python"], entry["version"]), ("pypi", "3.12", "12.3.1"))
        self.assertEqual(entry["bins"]["mitmdump"], ".venv/bin/mitmdump")
        self.assertIn("android", entry["surfaces"])                                  # `lease.py prepare --surface android` installs it on the host
        import lease
        self.assertIn("mitmproxy", lease.prepare_tools(LOCK, "android"))
        # without uv, an interpreter that is not 3.12 cannot make the environment, and the installer says which one it needs
        said = []
        with mock.patch.object(provision, "running_python", lambda: "3.11"), mock.patch.object(provision, "_warn", said.append), \
                mock.patch.object(provision.shutil, "which", lambda *a, **k: None):
            steps = provision._venv_steps("mitmproxy", entry, {"PATH": ""}, Path("/nonexistent/venv"), Path("/nonexistent/req.txt"), lambda *a, **k: (0, "", ""), {})
        self.assertIsNone(steps)
        self.assertIn("3.12", " ".join(said))
        self.assertIn("mitmproxy", " ".join(said))
        # and the doctor's row for uv names the tool and the interpreter it needs
        detail = doctor._uv_check(lambda name: None)["detail"]
        self.assertIn("mitmproxy", detail)
        self.assertIn("Python 3.12", detail)
        self.assertEqual(doctor._uv_check(lambda name: "/usr/bin/uv")["status"], "ok")


if __name__ == "__main__":
    unittest.main()
