"""The live test harness: real containers, real tools, one demo target, on the machine that runs the suite.

Every live test starts with `require_live(test)`: it skips unless `DEEP_QA_LIVE=1` and a Docker engine answers, so the
unit suite and CI (which never set the variable) skip all of it. `session(test)` builds a temporary project folder, writes
and confirms the scope for it (this harness plays the human, and the scope names the sandbox's loopback address only),
starts a run, and brings the demo Compose file up through `sandbox.py up`. The cleanup stops everything of the run, tool
containers included, even when the test fails, and removes the folder.

Limits: only images pinned by digest (the lock's entries and the two demo images of `targets.json`), no external target,
every tool container capped by `provision.docker_argv`, everything created carries the run label.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
PLUGIN = TESTS.parent
for _folder in (str(TESTS), str(HERE)):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from helpers import DEEPQA, GUARD, APIQA, SECQA, WEBQA, FIXTURES  # noqa: E402  (puts every script folder on sys.path)

import confirmations  # noqa: E402
import egress  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import state  # noqa: E402

LIVE_ENV = "DEEP_QA_LIVE"
LOCAL_ONLY_ENV = "DEEP_QA_LIVE_LOCAL_ONLY"
TARGETS = HERE / "targets.json"
REPO = FIXTURES / "live" / "repo"
LOOPBACK = sandbox.LOOPBACK
ROLE_TOKEN_ENV = "DQ_LIVE_TOKEN"
PEER_TOKEN_ENV = "DQ_LIVE_TOKEN_PEER"


def record(tool: str, name: str, text: str) -> None:
    """Keep `text` as the fixture `fixtures/<tool>/live/<name>` (rewritten for commit) when `DEEP_QA_LIVE_RECORD=1`."""
    if os.environ.get("DEEP_QA_LIVE_RECORD") == "1":
        import record as recorder
        recorder.record_text(tool, name, text)


def targets() -> dict:
    return json.loads(TARGETS.read_text(encoding="utf-8"))


def docker(*args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
    """A plain `docker` command with the caller's environment."""
    return provision.run_command(["docker", *args], timeout=timeout)


def ports_allowed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when a live test may bring up a sandbox, and so its loopback publisher: `DEEP_QA_LIVE=1` and not `DEEP_QA_LIVE_LOCAL_ONLY=1`. Local-only mode promises that no container opens a port on this
    machine, so every live test that can start a sandbox goes through this one function (`require_ports`, `require_live`, and so `project` and `session`)."""
    env = os.environ if environ is None else environ
    return env.get(LIVE_ENV) == "1" and env.get(LOCAL_ONLY_ENV) != "1"


def require_ports(test: object) -> None:
    """Skip `test` (an instance or a class in `setUpClass`) unless `ports_allowed()`; the engine is not asked."""
    if os.environ.get(LOCAL_ONLY_ENV) == "1":
        raise unittest.SkipTest("%s=1 (local-only) promises that no port opens on this machine: a test that starts a sandbox does not run" % LOCAL_ONLY_ENV)
    if os.environ.get(LIVE_ENV) != "1":
        raise unittest.SkipTest("set %s=1 to run the live tests (real containers, on this machine)" % LIVE_ENV)


def require_live(test: unittest.TestCase) -> None:
    """Skip `test` unless `ports_allowed()` and a Docker engine answers."""
    require_ports(test)
    code, _out, _err = docker("info", "--format", "{{.ServerVersion}}", timeout=60.0)
    if code != 0:
        raise unittest.SkipTest("no Docker engine answers")


def tools_not_installed(detail: str) -> List[str]:
    """The tool names in the doctor's `tools` row ("N of M provisioned tools not installed: a, b (provision.py install; ...)"); an empty list when
    the row has no "not installed:" part, which is what every tool installed looks like."""
    if "not installed:" not in detail:
        return []
    return re.findall(r"[a-z0-9-]+", detail.split("not installed:", 1)[1].split("(provision.py")[0])


def need_tool(name: str) -> None:
    """Skip unless the pinned tool `name` is installed (`provision.py install --tool NAME --yes`, with the human's yes)."""
    lock = provision.load_lock()
    entry = lock["tools"][name]
    if entry["source"] == "docker":
        ok, detail = provision._docker_state(name, entry, provision.RUNNER)
    else:
        ok, detail = provision._file_state(name, entry, lock, os.environ)
    if not ok:
        raise unittest.SkipTest("%s is not installed: %s" % (name, detail))


def image_ref(key: str) -> str:
    """`image@digest` of a demo image, always by digest."""
    entry = targets()["images"][key]
    return "%s@%s" % (entry["image"], entry["digest"])


def ensure_demo_images() -> None:
    """Pull the two demo images by digest when they are not on this machine; nothing else is ever pulled here."""
    for key in targets()["images"]:
        ref = image_ref(key)
        code, _out, _err = docker("image", "inspect", ref, timeout=60.0)
        if code != 0:
            code, _out, err = docker("pull", ref, timeout=1800.0)
            if code != 0:
                raise unittest.SkipTest("cannot pull %s: %s" % (ref, err.strip()[-200:]))


# a tiny server inside the Compose file: `/go?to=URL` answers with a redirect to URL, anything else with `ok`
REDIRECTOR = (
    "import http.server as h, urllib.parse as u\n"
    "class R(h.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        q = u.parse_qs(u.urlparse(self.path).query)\n"
    "        if 'to' in q:\n"
    "            self.send_response(302); self.send_header('Location', q['to'][0]); self.end_headers()\n"
    "        else:\n"
    "            self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
    "h.HTTPServer(('', 8080), R).serve_forever()\n")


# a tiny server inside the Compose file: it answers every request with a page and prints one line per request that says whether an
# `Authorization` header came, its scheme and its length, and never the header itself (a log line must not hold a credential)
HEADER_SERVER = (
    "import http.server as h\n"
    "class R(h.BaseHTTPRequestHandler):\n"
    "    def reply(self):\n"
    "        a = self.headers.get('Authorization')\n"
    "        seen = 'absent' if a is None else 'present scheme=%s len=%d' % (a.split(' ')[0], len(a))\n"
    "        print('REQ %s auth=%s' % (self.command, seen), flush=True)\n"
    "        self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers()\n"
    "        self.wfile.write(b'<html><body><a href=\"/a\">a</a> <a href=\"/b\">b</a></body></html>')\n"
    "    do_GET = do_POST = do_PUT = do_HEAD = do_OPTIONS = do_DELETE = reply\n"
    "    def log_message(self, *args):\n"
    "        pass\n"
    "h.HTTPServer(('', 8080), R).serve_forever()\n")


# a deliberately vulnerable demo service (task 8): `/raw?q=` writes the query parameter into the page as it came, `/safe?q=` writes the
# same text HTML-escaped. It exists to show that dalfox confirms a reflected XSS on the first and finds nothing on the second; the
# plugin's own files hold no payload, the tool brings its own. It prints one line per request (method, path), never a header.
XSS_SERVER = (
    "import html, http.server as h, urllib.parse as u\n"
    "class R(h.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        parts = u.urlsplit(self.path)\n"
    "        q = u.parse_qs(parts.query).get('q', [''])[0]\n"
    "        if parts.path == '/raw':\n"
    "            body = '<html><body><h1>Results</h1><p>You searched for: ' + q + '</p></body></html>'\n"
    "        elif parts.path == '/safe':\n"
    "            body = '<html><body><h1>Results</h1><p>You searched for: ' + html.escape(q) + '</p></body></html>'\n"
    "        else:\n"
    "            body = '<html><body><a href=\"/raw?q=a\">raw</a> <a href=\"/safe?q=a\">safe</a></body></html>'\n"
    "        print('REQ GET ' + parts.path, flush=True)\n"
    "        self.send_response(200); self.send_header('Content-Type', 'text/html; charset=utf-8'); self.end_headers()\n"
    "        self.wfile.write(body.encode())\n"
    "    def log_message(self, *args):\n"
    "        pass\n"
    "h.HTTPServer(('', 8080), R).serve_forever()\n")


def compose_text(back_name: str = "") -> str:
    """The demo Compose file: Juice Shop, Mailpit, a header-logging server and a redirector, all by digest, never pulled by Compose itself.

    The project says nothing about being internal: `sandbox.py up` makes every network of it (the implicit `default` and the `back` network
    that the redirector also joins) internal, drops the `ports` and lets the run's publisher open them (plan 4 task 3, B1). The `ports` lines
    only tell the sandbox which container ports to open. `back_name` gives the `back` network an explicit `name:` (a project may; Compose keeps it as
    given, and a second run of the same project is handed the first run's network under it)."""
    images = targets()["images"]
    shop, mail = images["juice-shop"], images["mailpit"]
    lock = provision.load_lock()
    return (
        "services:\n"
        "  shop:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    ports:\n"
        "      - \"%d\"\n"
        "  mail:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    ports:\n"
        "      - \"%d\"\n"
        "      - \"%d\"\n"
        "  headers:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    command: [\"python3\", \"-c\", %s]\n"
        "    ports:\n"
        "      - \"8080\"\n"
        "  redirect:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    command: [\"python3\", \"-c\", %s]\n"
        "    networks: [default, back]\n"
        "    ports:\n"
        "      - \"8080\"\n"
        "  xss:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    command: [\"python3\", \"-c\", %s]\n"
        "    ports:\n"
        "      - \"8080\"\n"
        "networks:\n"
        "  back:\n%s" % (image_ref("juice-shop"), shop["port"], image_ref("mailpit"), mail["http_port"],
                                 mail["smtp_port"], provision.image_ref("python-slim", lock), json.dumps(HEADER_SERVER),
                                 provision.image_ref("python-slim", lock), json.dumps(REDIRECTOR),
                                 provision.image_ref("python-slim", lock), json.dumps(XSS_SERVER),
                                 ("    name: %s\n" % back_name) if back_name else "    {}\n"))


SCOPE_TEXT = (
    "version: 1\n"
    "project: live-demo\n"
    "capability_level: L0\n"
    "targets:\n"
    "  - id: sandbox\n"
    "    kind: host\n"
    "    match: %s\n"
    "    env: local\n"
    "    classes: [observe, mutate, active-scan]\n"
    "    rate: {rps: 50, burst: 100}\n"
    "roles:\n"
    "  - name: shopper\n"
    "    token: ${%s}\n"
    "  - name: neighbour\n"
    "    token: ${%s}\n" % (LOOPBACK, ROLE_TOKEN_ENV, PEER_TOKEN_ENV))


def with_rate(live: "LiveSession", rps: object, burst: int = 5) -> None:
    """The harness scope with another rate for the sandbox target, confirmed again (the confirmation is bound to the text)."""
    text = SCOPE_TEXT.replace("rate: {rps: 50, burst: 100}", "rate: {rps: %s, burst: %d}" % (rps, burst))
    assert text != SCOPE_TEXT
    (live.root / paths.STATE_DIR / "scope.yml").write_text(text, encoding="utf-8")
    scope = qa_guard.need_scope(live.root)
    confirmations.confirm(paths.approvals_dir(live.root), run_id=live.run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")


def with_exploit(live: "LiveSession", rps: object = 50, burst: int = 100) -> None:
    """The harness scope with the `exploit` class and capability level L2 for the sandbox target (dalfox is `exploit`), confirmed
    again. The human's step, played by the harness, like `with_rate`."""
    text = SCOPE_TEXT.replace("rate: {rps: 50, burst: 100}", "rate: {rps: %s, burst: %d}" % (rps, burst))
    text = text.replace("capability_level: L0", "capability_level: L2").replace("classes: [observe, mutate, active-scan]",
                                                                           "classes: [observe, mutate, active-scan, exploit]")
    assert text != SCOPE_TEXT
    (live.root / paths.STATE_DIR / "scope.yml").write_text(text, encoding="utf-8")
    scope = qa_guard.need_scope(live.root)
    confirmations.confirm(paths.approvals_dir(live.root), run_id=live.run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")


STAGING_COMPOSE = HERE / "fake_staging" / "compose.yml"
STAGING_HOST = "staging.example.test"          # the fake staging host: Juice Shop, port 3000
XSS_HOST = "xss.example.test"                  # a tiny reflecting page, port 8080
OTHER_HOST = "other.example.test"              # a host that no scope lists: it redirects on `/go?to=`, port 8080
STAGING_BASE = "http://%s:3000" % STAGING_HOST


def with_staging(live: "LiveSession", *, env: str = "local", classes: Sequence[str] = ("observe", "mutate", "active-scan"),
                 hosts: Sequence[str] = (STAGING_HOST,), rps: object = 50, burst: int = 100, exploit: bool = False) -> None:
    """The harness scope plus one target for the fake staging `hosts`, confirmed again (the human's step, played by the harness).

    `env: local` is what a `.test` name reads as when it is left to the guard; `env: staging` needs an ownership proof for every
    class that scans, which a fake host cannot give (the guard asks the host's own DNS), so it is used with `observe` and `mutate` only.
    The route does not depend on `env`: any host that is not one of the sandbox's own loopback ports goes through the egress proxy."""
    text = SCOPE_TEXT.replace("roles:\n", "".join(
        "  - id: %s\n    kind: host\n    match: %s\n    env: %s\n    classes: [%s]\n    rate: {rps: %s, burst: %d}\n"
        % ("fake-" + host.split(".")[0], host, env, ", ".join(classes), rps, burst) for host in hosts) + "roles:\n", 1)
    if exploit:
        text = text.replace("capability_level: L0", "capability_level: L2")
    assert text != SCOPE_TEXT
    (live.root / paths.STATE_DIR / "scope.yml").write_text(text, encoding="utf-8")
    scope = qa_guard.need_scope(live.root)
    confirmations.confirm(paths.approvals_dir(live.root), run_id=live.run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")


class Staging:
    """The fake staging hosts of `fake_staging/compose.yml`, on their own `--internal` network `qa-<run>_fake` (labelled with the run),
    so that no fake host, Juice Shop included, has a route out of Docker.

    A real staging host is somewhere the proxy's outbound network leads to. Here the proxy has to be given a way to the fake hosts:
    `attach` connects the run's proxy container to the fake network, and a small watcher thread (started by `up`, stopped by `down`)
    does it for every proxy a wrapper starts, within a fraction of a second of its creation and before Squid answers. The proxy's own
    outbound network is the ordinary one that `egress.start` creates and `egress.stop` removes, as in a real run. (A pre-existing internal
    outbound network is refused by `egress.start`: the proxy needs one with a route out, so the fake hosts cannot live there.)"""

    def __init__(self, live: "LiveSession") -> None:
        self.live = live
        self.project = "qa-%s-staging" % live.run_id
        self.network = "qa-%s_fake" % live.run_id
        self._stop = None
        self._watcher = None

    def env(self) -> Dict[str, str]:
        lock = provision.load_lock()
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DQ_RUN": self.live.run_id, "DQ_NET": self.network,
                "DQ_JUICE_IMAGE": image_ref("juice-shop"), "DQ_PY_IMAGE": provision.image_ref("python-slim", lock),
                "DQ_XSS_CODE": XSS_SERVER, "DQ_REDIRECT_CODE": REDIRECTOR}

    def compose(self, *args: str, timeout: float = 600.0) -> Tuple[int, str, str]:
        return provision.run_command(["docker", "compose", "-p", self.project, "-f", str(STAGING_COMPOSE), *args], env=self.env(),
                                     cwd=str(self.live.root), timeout=timeout)

    def attach(self) -> bool:
        """Connect the run's proxy container to the fake network when it is not yet; True when it is connected after the call."""
        name = egress.proxy_name(self.live.run_id)
        code, out, _err = docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", name, timeout=20.0)
        if code != 0:
            return False
        if self.network in out:
            return True
        docker("network", "connect", self.network, name, timeout=30.0)          # the watcher may have won the race: look again
        code, out, _err = docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", name, timeout=20.0)
        return code == 0 and self.network in out

    def _watch(self) -> None:
        while not self._stop.is_set():
            self.attach()
            self._stop.wait(0.15)

    def up(self) -> None:
        import threading
        ensure_demo_images()
        code, _out, err = docker("network", "create", "--internal", "--label", "%s=%s" % (provision.RUN_LABEL, self.live.run_id), self.network)
        if code != 0:
            raise AssertionError("cannot create %s: %s" % (self.network, err.strip()[-300:]))
        self.live.test.addCleanup(self.down)
        code, _out, err = self.compose("up", "-d", "--quiet-pull")
        if code != 0:
            raise AssertionError("the fake staging hosts did not start: %s" % err.strip()[-600:])
        self._stop = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()
        info = json.loads(docker("network", "inspect", self.network)[1])[0]
        assert info["Internal"], "the fake network must be internal"
        _code, routes, _err = docker("exec", "%s-xss-1" % self.project, "python3", "-c",
                                     "print(sum(1 for l in open('/proc/net/route').read().splitlines()[1:] if l.split()[1] == '00000000'))")
        assert routes.strip() == "0", "a fake host has a default route: %r" % routes
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            if self.get(STAGING_BASE + "/rest/admin/application-version")[0] == 200:
                return
            time.sleep(2.0)
        raise AssertionError("the fake staging host did not answer within 180 seconds")

    def down(self) -> None:
        if self._stop is not None:
            self._stop.set()
            self._watcher.join(timeout=10.0)
            self._stop = None
        self.compose("down", "-v", "--remove-orphans", timeout=300.0)

    def get(self, url: str, *, network: Optional[str] = None) -> Tuple[int, str]:
        """GET `url` from a labelled, capped `python-slim` client on the fake network (or `network`): `(status, body)`, status 0 on
        no answer. It is the harness's own client, never a scanner."""
        lock = provision.load_lock()
        code = ("import sys, urllib.request, urllib.error\n"
                "try:\n"
                "    r = urllib.request.urlopen(sys.argv[1], timeout=8); print(r.status); print(r.read(2000).decode('latin-1'))\n"
                "except urllib.error.HTTPError as e:\n"
                "    print(e.code); print(e.read(2000).decode('latin-1'))\n"
                "except Exception as e:\n"
                "    print(0); print(type(e).__name__)\n")
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", network or self.network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m",
                "--pids-limit", "64", "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, self.live.run_id),
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", lock),
                "-c", code, url]
        status, out, _err = provision.run_command(argv, timeout=60.0)
        lines = out.splitlines()
        return (int(lines[0]) if status == 0 and lines and lines[0].isdigit() else 0), "\n".join(lines[1:])


class ProxyLog:
    """The access log of the run's egress proxy, followed while a wrapper runs: the wrapper removes the proxy when its scan ends, and
    a removed container has no log. Each proxy container (a second `start` replaces the first) is followed once, by its id."""

    def __init__(self, run_id: str) -> None:
        import threading
        self.name = egress.proxy_name(run_id)
        self.lines: List[str] = []
        self._stop = threading.Event()
        self._seen: set = set()
        self._procs: List["subprocess.Popen[str]"] = []
        self._threads: List[threading.Thread] = []
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def _follow(self, ident: str) -> None:
        proc = subprocess.Popen(["docker", "logs", "-f", ident], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                errors="replace")
        self._procs.append(proc)
        try:
            for line in proc.stdout:                              # type: ignore[union-attr]
                if "TCP_" in line:
                    self.lines.append(line.rstrip("\n"))
        finally:
            proc.stdout.close()                                   # type: ignore[union-attr]
            proc.wait()

    def _watch(self) -> None:
        import threading
        while not self._stop.is_set():
            code, out, _err = docker("inspect", "--format", "{{.Id}}", self.name, timeout=20.0)
            ident = out.strip()
            if code == 0 and ident and ident not in self._seen:
                self._seen.add(ident)
                thread = threading.Thread(target=self._follow, args=(ident,), daemon=True)
                thread.start()
                self._threads.append(thread)
            self._stop.wait(0.3)

    def __enter__(self) -> "ProxyLog":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10.0)
        for thread in self._threads:
            thread.join(timeout=5.0)            # a removed proxy ends its own stream
        for proc in self._procs:
            if proc.poll() is None:
                proc.terminate()
        for thread in self._threads:
            thread.join(timeout=10.0)

    def matching(self, *needles: str) -> List[str]:
        return [line for line in self.lines if all(n in line for n in needles)]


def labelled_objects(run_id: str, ask=None) -> Dict[str, List[str]]:
    """The containers, networks and volumes (names) that carry the label of run `run_id`. `ask(*docker_args)` is the seam a unit test replaces
    (default `docker`): the target runner's clean-up is checked against this reader without an engine (plan 5, task 4)."""
    found: Dict[str, List[str]] = {}
    run = ask if ask is not None else docker
    for kind, args in (("containers", ["ps", "-a", "--format", "{{.Names}}"]),
                       ("networks", ["network", "ls", "--format", "{{.Name}}"]),
                       ("volumes", ["volume", "ls", "--format", "{{.Name}}"])):
        _code, out, _err = run(*args, "--filter", "label=%s=%s" % (provision.RUN_LABEL, run_id))
        found[kind] = [line for line in out.split() if line]
    return found


class LiveSession:
    """A temporary project, one run, and (when asked) the demo sandbox of that run."""

    def __init__(self, test: unittest.TestCase, root: Path, run_id: str) -> None:
        self.test, self.root, self.run_id = test, root, run_id
        self.env = dict(os.environ)
        self.env[ROLE_TOKEN_ENV] = "live-demo-token-" + os.urandom(8).hex()
        self.env[PEER_TOKEN_ENV] = "live-demo-token-" + os.urandom(8).hex()

    # ---- running the plugin's own scripts, as the agent would
    def script(self, path: Path, *args: str, timeout: float = 900.0, stdin: Optional[str] = None
               ) -> "subprocess.CompletedProcess[str]":
        return subprocess.run([sys.executable, "-B", str(path), "--root", str(self.root), *args], cwd=str(self.root),
                              env=self.env, capture_output=True, text=True, timeout=timeout, input=stdin)

    def sandbox(self, *args: str, timeout: float = 900.0) -> "subprocess.CompletedProcess[str]":
        if os.environ.get(LOCAL_ONLY_ENV) == "1":                       # the last line of defence: whatever reached here, local-only starts no sandbox
            raise unittest.SkipTest("a sandbox opens a loopback port: not in local-only mode")
        return self.script(DEEPQA / "sandbox.py", *args, timeout=timeout)

    def runs_dir(self) -> Path:
        return paths.run_dir(self.root, self.run_id)

    def env_json(self) -> dict:
        return json.loads((self.runs_dir() / "env.json").read_text(encoding="utf-8"))

    def host_port(self, service: str, target: int) -> int:
        return int(self.env_json()["services"][service][str(target)])

    def url(self, service: str, target: int) -> str:
        return "http://%s:%d" % (LOOPBACK, self.host_port(service, target))

    def fetch(self, url: str, *, data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None,
              timeout: float = 30.0) -> Tuple[int, bytes]:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with opener.open(request, timeout=timeout) as response:
                return response.status, response.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(1024 * 1024)

    def wait_http(self, url: str, seconds: float = 180.0) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                status, _body = self.fetch(url, timeout=5.0)
                if status < 500:
                    return
            except OSError:
                pass
            time.sleep(2.0)
        raise AssertionError("%s did not answer within %d seconds" % (url, seconds))

    def labelled(self) -> Dict[str, List[str]]:
        """What still carries this run's label: containers, networks, volumes (names)."""
        return labelled_objects(self.run_id)

    def cleanup(self) -> None:
        for argv in (["down", "--run", self.run_id],):
            try:
                self.sandbox(*argv, timeout=300.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        sandbox.remove_tool_containers(self.root, self.run_id)
        # whatever the label still names goes, by name or id: only objects of this run are touched
        left = self.labelled()
        for name in left["containers"]:
            docker("rm", "-f", name)
        for name in left["networks"]:
            docker("network", "rm", name)
        for name in left["volumes"]:
            docker("volume", "rm", "-f", name)
        shutil.rmtree(str(self.root), ignore_errors=True)


FIXTURE_SUFFIX = ".fixture"


def copy_repo(root: Path) -> None:
    """Copy the demo repo into `root`. Its manifests are stored as `<name>.fixture` so that GitHub's dependency graph does not
    read the old Flask and lodash pins as the plugin's own; the copy gets the real names back, which the scanners need."""
    shutil.copytree(str(REPO), str(root), dirs_exist_ok=True)
    for stored in sorted(root.rglob("*" + FIXTURE_SUFFIX)):
        stored.rename(stored.with_name(stored.name[:-len(FIXTURE_SUFFIX)]))


def project(test: unittest.TestCase, *, repo: bool = False, with_compose: bool = False) -> LiveSession:
    """A temporary project with a confirmed scope and one run; `repo` copies the demo repo (plus the secrets that the
    secret scanners must find, generated now, never stored in the plugin) into its top folder, which the scanners then read; `with_compose` writes the demo
    Compose file. Nothing is started."""
    require_live(test)
    root = Path(tempfile.mkdtemp(prefix="deep-qa-live-"))
    test.addCleanup(shutil.rmtree, str(root), True)          # first of all: a failure below must not leave the folder behind
    os.chmod(str(root), 0o755)
    if repo:
        copy_repo(root)
        write_secrets(root)
    back_network = ""
    if with_compose:
        back_network = "livedemo-back-" + os.urandom(4).hex()          # an explicit network name, unique to this session (a plain name, not `qa-...`)
        (root / "compose.yml").write_text(compose_text(back_network), encoding="utf-8")
    state.init_state(root)
    (root / paths.STATE_DIR / "scope.yml").write_text(SCOPE_TEXT, encoding="utf-8")
    run_id = state.new_run(root, "standard")
    scope = qa_guard.need_scope(root)
    confirmations.confirm(paths.approvals_dir(root), run_id=run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")
    live = LiveSession(test, root, run_id)
    live.back_network = back_network
    test.addCleanup(live.cleanup)
    return live


def session(test: unittest.TestCase) -> LiveSession:
    """`project` plus the demo sandbox brought up with `sandbox.py up`; Juice Shop answers when this returns."""
    require_live(test)                  # first: a run that may not use ports, or has no engine, skips before any image is looked up or pulled
    ensure_demo_images()
    live = project(test, with_compose=True)
    done = live.sandbox("up", "--run", live.run_id, "--compose", "compose.yml", timeout=900.0)
    if done.returncode != 0:
        raise AssertionError("sandbox up failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-600:]))
    live.wait_http(live.url("shop", targets()["images"]["juice-shop"]["port"]))
    return live


# ---------------------------------------------------------------- secrets for the secret scanners, made at run time

def write_secrets(folder: Path) -> List[str]:
    """Write two files of fresh, random, secret-shaped strings into `folder` (the temporary copy of the demo repo).
    The plugin never stores them; the values are not returned or printed, only the file names."""
    import secrets as pysecrets
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    token = "gh" + "p_" + "".join(pysecrets.choice(alphabet) for _ in range(36))
    stripe = "sk_" + "live_" + "".join(pysecrets.choice(alphabet) for _ in range(24))
    (folder / "deploy.env").write_text("GITHUB_TOKEN=%s\nSTRIPE_API_KEY=%s\n" % (token, stripe), encoding="utf-8")
    (folder / "config.py").write_text("CLIENT = {'github_token': '%s'}\n" % token, encoding="utf-8")
    return ["deploy.env", "config.py"]
