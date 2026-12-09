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
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
PLUGIN = TESTS.parent
for _folder in (str(TESTS), str(HERE)):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

from helpers import DEEPQA, GUARD, APIQA, SECQA, WEBQA, FIXTURES  # noqa: E402  (puts every script folder on sys.path)

import confirmations  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import state  # noqa: E402

LIVE_ENV = "DEEP_QA_LIVE"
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


def require_live(test: unittest.TestCase) -> None:
    """Skip `test` unless `DEEP_QA_LIVE=1` and a Docker engine answers."""
    if os.environ.get(LIVE_ENV) != "1":
        raise unittest.SkipTest("set %s=1 to run the live tests (real containers, on this machine)" % LIVE_ENV)
    code, _out, _err = docker("info", "--format", "{{.ServerVersion}}", timeout=60.0)
    if code != 0:
        raise unittest.SkipTest("no Docker engine answers")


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


def compose_text() -> str:
    """The demo Compose file: Juice Shop, Mailpit, a header-logging server and a redirector, all by digest, never pulled by Compose itself."""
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
        "    ports:\n"
        "      - \"8080\"\n"
        "  xss:\n"
        "    image: %s\n"
        "    pull_policy: never\n"
        "    command: [\"python3\", \"-c\", %s]\n"
        "    ports:\n"
        "      - \"8080\"\n" % (image_ref("juice-shop"), shop["port"], image_ref("mailpit"), mail["http_port"],
                                 mail["smtp_port"], provision.image_ref("python-slim", lock), json.dumps(HEADER_SERVER),
                                 provision.image_ref("python-slim", lock), json.dumps(REDIRECTOR),
                                 provision.image_ref("python-slim", lock), json.dumps(XSS_SERVER)))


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
        found: Dict[str, List[str]] = {}
        for kind, args in (("containers", ["ps", "-a", "--format", "{{.Names}}"]),
                           ("networks", ["network", "ls", "--format", "{{.Name}}"]),
                           ("volumes", ["volume", "ls", "--format", "{{.Name}}"])):
            _code, out, _err = docker(*args, "--filter", "label=%s=%s" % (provision.RUN_LABEL, self.run_id))
            found[kind] = [line for line in out.split() if line]
        return found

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


def project(test: unittest.TestCase, *, repo: bool = False, with_compose: bool = False) -> LiveSession:
    """A temporary project with a confirmed scope and one run; `repo` copies the demo repo (plus the secrets that the
    secret scanners must find, generated now, never stored in the plugin) into its top folder, which the scanners then read; `with_compose` writes the demo
    Compose file. Nothing is started."""
    require_live(test)
    root = Path(tempfile.mkdtemp(prefix="deep-qa-live-"))
    test.addCleanup(shutil.rmtree, str(root), True)          # first of all: a failure below must not leave the folder behind
    os.chmod(str(root), 0o755)
    if repo:
        shutil.copytree(str(REPO), str(root), dirs_exist_ok=True)
        write_secrets(root)
    if with_compose:
        (root / "compose.yml").write_text(compose_text(), encoding="utf-8")
    state.init_state(root)
    (root / paths.STATE_DIR / "scope.yml").write_text(SCOPE_TEXT, encoding="utf-8")
    run_id = state.new_run(root, "standard")
    scope = qa_guard.need_scope(root)
    confirmations.confirm(paths.approvals_dir(root), run_id=run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")
    live = LiveSession(test, root, run_id)
    test.addCleanup(live.cleanup)
    return live


def session(test: unittest.TestCase) -> LiveSession:
    """`project` plus the demo sandbox brought up with `sandbox.py up`; Juice Shop answers when this returns."""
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
