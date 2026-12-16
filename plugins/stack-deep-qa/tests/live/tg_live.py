"""Helpers of the live Telegram checks (plan 5, task 20): the seeded aiogram bot pair, its images, and a project that holds one bot behind the plugin's relay in record mode.

Every image is built from the plugin's pinned `python-slim` by `mcp_cli_live.build_image` and tagged `dq-live-tg-bot-<clean|buggy>:aiogram-3.34.0`. Nothing here publishes a port, joins a host network,
binds a host address or uses the plugin's publisher: the bot listens on 8080 inside the project's internal network, and whatever has to talk to it (the harness's probes, the plugin's own HTTP cases) runs
in a labelled container on that network. The relay runs in `record` mode only (no outbound traffic, no SOCKS); the forward mode belongs to the test-DC class. The bot token is a random demo value made at
run time (it has the shape a bot token has, because aiogram and the relay both check it) and goes to the bot through a mode-0600 file of the temporary project.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402  (also puts every script folder on sys.path)
import mcp_cli_live as L  # noqa: E402
from helpers import TGQA  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402

FIXTURES = HERE / "fixtures"
TAG = "aiogram-3.34.0"
BOT_NAME = "@acme_orders_bot"
PORT = 8080
ALIAS = "bot.example.test"
MINIAPP_HOST = "app.example.test"
API_ROOT_VAR = "TG_API_ROOT"          # the one variable the fixture reads for its Bot API root (settled here: PF-16)
HOOK_PATH = "/webhook"

ALPHABET = string.ascii_letters + string.digits + "_-"


def new_token() -> str:
    """A bot-token-shaped demo value (id, colon, 35 characters), made at run time and never written to a committed file."""
    return "%d:%s" % (900000 + secrets.randbelow(99999), "".join(secrets.choice(ALPHABET) for _ in range(35)))


def bot_target(classes: Sequence[str] = ("observe", "mutate", "active-scan")) -> str:
    return ("  - id: acme-bot\n    kind: bot\n    match: \"%s\"\n    env: local\n    classes: [%s]\n    rate: {rps: 50, burst: 100}\n" % (BOT_NAME, ", ".join(classes)))


def url_target(classes: Sequence[str] = ("observe", "mutate", "active-scan")) -> str:
    return ("  - id: acme-app\n    kind: url\n    match: http://%s:%d/\n    env: local\n    classes: [%s]\n    rate: {rps: 50, burst: 100}\n" % (ALIAS, PORT, ", ".join(classes)))


class TgProject(L.Project):
    """A temporary project with one aiogram bot of the pair: the fixture's `app/` folder (the code the plugin's seam tests and rule scan read), its Compose file and a private `bot.env`."""

    def __init__(self, test: unittest.TestCase, fixture: str, *, scope_extra: str = "") -> None:
        super().__init__(test, fixture, bot_target() + scope_extra)
        shutil.copytree(str(L.FIXTURES / fixture / "app"), str(self.root / "app"), ignore=shutil.ignore_patterns("__pycache__"))
        self.token, self.hook_secret = new_token(), secrets.token_hex(12)
        env = self.root / "bot.env"
        fd = os.open(str(env), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("BOT_TOKEN=%s\nWEBHOOK_SECRET=%s\n" % (self.token, self.hook_secret))
        os.chmod(str(env), 0o644)                       # the container's user (65534) reads it only through Compose, but a later mount may not be the owner: the values are random and local
        self.planted = (self.token, self.hook_secret)

    def telegram(self) -> Path:
        return self.run_dir / "telegram"


def container_of(run_id: str, service: str) -> Optional[str]:
    code, out, _err = harness.docker("ps", "-q", "--filter", "label=%s=%s" % (provision.RUN_LABEL, run_id), "--filter", "label=com.docker.compose.service=%s" % service)
    names = out.split()
    return names[0] if code == 0 and names else None


def exec_python(container: str, code: str, *, timeout: float = 60.0) -> Tuple[int, str, str]:
    """Run a Python snippet inside a container of the run (`docker exec`: nothing is published, the probe starts from the bot's own network namespace)."""
    return harness.docker("exec", container, "python3", "-c", code, timeout=timeout)


PROBE_IMAGE = "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"      # the plugin's pinned python-slim (tools.lock.json)
PLUGIN = HERE.parents[1]


class Session:
    """One bot behind the relay in record mode, up: `tg_relay.py up --mode record`, `sandbox.py up` with the relay's override, `tg_relay.py attach`, and the bot's first `getMe` seen in the log."""

    def __init__(self, test: unittest.TestCase, fixture: str) -> None:
        self.test = test
        self.project = TgProject(test, fixture, scope_extra=url_target())
        self.run_id = self.project.run_id
        self.relay_down = False

    def relay(self, *args: str, timeout: float = 300.0) -> "subprocess.CompletedProcess[str]":
        return self.project.script(TGQA / "tg_relay.py", *args, "--run", self.run_id, timeout=timeout)

    def start(self) -> "Session":
        done = self.relay("up", "--mode", "record", "--service", "bot", "--env-name", API_ROOT_VAR)
        if done.returncode != 0:
            raise AssertionError("relay up failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-600:]))
        override = ".deep-qa/runs/%s/telegram/relay.override.yml" % self.run_id
        done = self.project.live.sandbox("up", "--run", self.run_id, "--compose", "compose.yml", "--compose", override, timeout=900.0)
        if done.returncode != 0:
            raise AssertionError("sandbox up failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-800:]))
        done = self.relay("attach")
        if done.returncode != 0:
            raise AssertionError("relay attach failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-600:]))
        self.attached = json.loads(done.stdout.strip().splitlines()[-1])
        self.test.addCleanup(self.stop)
        self.wait_for_call("getMe", seconds=90.0)
        return self

    @property
    def log(self) -> Path:
        return self.project.telegram() / "recorded.jsonl"

    def records(self) -> List[dict]:
        if not self.log.exists():
            return []
        rows = []
        for line in self.log.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows

    def calls(self, method: str) -> List[dict]:
        return [row for row in self.records() if row.get("method") == method]

    def wait_for_call(self, method: str, *, seconds: float = 30.0, count: int = 1) -> List[dict]:
        import time
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = self.calls(method)
            if len(found) >= count:
                return found
            time.sleep(1.0)
        raise AssertionError("the relay recorded no %s within %d seconds" % (method, seconds))

    def container(self) -> str:
        found = container_of(self.run_id, "bot")
        if not found:
            raise AssertionError("the bot's container is not running")
        return found

    def bot_log(self) -> str:
        code, out, err = harness.docker("logs", self.container(), timeout=60.0)
        return out + err

    def post_update(self, chat: int, secret: Optional[str]) -> Tuple[int, str]:
        """POST a /start update to the bot's webhook from inside its own container (127.0.0.1 there is the container's own loopback), with the secret header when `secret` is given; (status, body start)."""
        header = "" if secret is None else "headers['X-Telegram-Bot-Api-Secret-Token'] = %r\n" % secret
        code = ("import json, urllib.request, urllib.error\n"
                "update = {'update_id': %d, 'message': {'message_id': 5, 'date': 1700000000, 'chat': {'id': %d, 'type': 'private'}, 'from': {'id': %d, 'is_bot': False, 'first_name': 'Alice'},"
                " 'text': '/start', 'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}]}}\n"
                "headers = {'Content-Type': 'application/json'}\n%s"
                "request = urllib.request.Request('http://127.0.0.1:%d%s', data=json.dumps(update).encode(), headers=headers)\n"
                "try:\n    response = urllib.request.urlopen(request, timeout=10); print(response.status)\nexcept urllib.error.HTTPError as error:\n    print(error.code)\n"
                % (chat, chat, chat, header, PORT, HOOK_PATH))
        done, out, err = exec_python(self.container(), code)
        if done != 0:
            raise AssertionError("the probe failed: %s" % err.strip()[-300:])
        return int(out.strip().splitlines()[-1]), out

    def plugin_in_container(self, script: str, *args: str, timeout: float = 600.0) -> Tuple[int, str, str]:
        """One of the plugin's own scripts, started in a labelled container on the run's internal network: the project is mounted read-write, the plugin read-only, the bot's token and the webhook phrase
        reach it by NAME only. This stands in for the host process (the bot's port is not published, and the plugin's publisher is not used): the guard, the scope and the ledger are the real ones."""
        project = self.project
        name = "qa-%s-tgprobe" % self.run_id
        argv = ["docker", "run", "--rm", "--name", name, "--network", "qa-%s_default" % self.run_id, "--label", "%s=%s" % (provision.RUN_LABEL, self.run_id), "--user", "0:0", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp", "--pids-limit", "256", "--memory", "1g", "--cpus", "2", "-e", "TG_TEST_BOT_TOKEN", "-e", "TG_HOOK_PHRASE",
                "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", "-v", "%s:/plugin:ro" % PLUGIN, "-v", "%s:/project" % project.root, "-w", "/project", PROBE_IMAGE,
                "python3", "-B", "/plugin/skills/telegram-qa/scripts/%s" % script, "--root", "/project", *args]
        env = dict(os.environ, TG_TEST_BOT_TOKEN=project.token, TG_HOOK_PHRASE=project.hook_secret)
        done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=timeout)
        return done.returncode, done.stdout, done.stderr

    def stop(self) -> None:
        if not self.relay_down:
            self.relay("down")
            self.relay_down = True

    def down(self) -> "subprocess.CompletedProcess[str]":
        done = self.relay("down")
        self.relay_down = done.returncode == 0
        return done
