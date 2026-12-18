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
        self.write_env({})
        self.planted = (self.token, self.hook_secret)

    def write_env(self, extra: Dict[str, str], *, token: Optional[str] = None) -> None:
        """`bot.env`, the bot's environment file: mode 0600 (Compose reads it as the user who runs it; the container never sees the file, only the variables). `token` replaces the random demo token
        (a live run puts the test bot's token there: a test-environment token, in this temporary project only)."""
        if token is not None:
            self.token = token
        env = self.root / "bot.env"
        if env.exists():
            env.unlink()
        fd = os.open(str(env), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        lines = ["BOT_TOKEN=%s" % self.token, "WEBHOOK_SECRET=%s" % self.hook_secret] + ["%s=%s" % (k, v) for k, v in sorted(extra.items())]
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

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

    def __init__(self, test: unittest.TestCase, fixture: str, *, mode: str = "record", env: Optional[Dict[str, str]] = None) -> None:
        self.test, self.mode = test, mode
        self.project = TgProject(test, fixture, scope_extra=url_target())
        if env:
            self.project.write_env(env)
        self.run_id = self.project.run_id
        self.relay_down = False

    def relay(self, *args: str, timeout: float = 300.0) -> "subprocess.CompletedProcess[str]":
        return self.project.script(TGQA / "tg_relay.py", *args, "--run", self.run_id, timeout=timeout)

    def start(self) -> "Session":
        done = self.relay("up", "--mode", self.mode, "--service", "bot", "--env-name", API_ROOT_VAR)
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
        if self.mode == "record":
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
                "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp", "--pids-limit", "256", "--memory", "1g", "--cpus", "2", "-e", "TG_TEST_BOT_TOKEN", "-e", "TG_TEST_HOOK_PHRASE",
                "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", "-v", "%s:/plugin:ro" % PLUGIN, "-v", "%s:/project" % project.root, "-w", "/project", PROBE_IMAGE,
                "python3", "-B", "/plugin/skills/telegram-qa/scripts/%s" % script, "--root", "/project", *args]
        env = dict(os.environ, TG_TEST_BOT_TOKEN=project.token, TG_TEST_HOOK_PHRASE=project.hook_secret)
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


# ---------------------------------------------------------------- the test-DC class

PRIVATE_RE = r"^[0-9]{6,12}:[A-Za-z0-9_-]{30,}$"


def send_args(chat: str, text: str) -> Dict[str, object]:
    return {"chat": chat, "text": text}


def wait_args(chat: str, after: int, seconds: int = 30) -> Dict[str, object]:
    return {"chat": chat, "after_message_id": after, "timeout_s": seconds, "count": 1}


def press_args(chat: str, message_id: int, value: str) -> Dict[str, object]:
    """A raw callback press: `by` is `data`, so the value is sent as the bytes of the button's data whether or not the message has such a button."""
    return {"chat": chat, "message_id": message_id, "by": "data", "value": value}


def check_delivered_and_paced(answers: Sequence[dict], marks: Sequence[float], interval: float = 1.0, slack: float = 0.05) -> List[float]:
    """What the pacing test of the test-DC class asserts, as a function the always-run suite can try on made-up answers. `answers` are the results of the sends, `marks` the plugin's own pace-file
    time after each send that was delivered. A send is delivered or it is a flood wait with an int `wait_seconds`; anything else (an error, no message id) fails. At least two sends must have been
    delivered, and every gap between two of them must be the interval (less a little slack). The gaps, rounded."""
    for answer in answers:
        if answer.get("error") == "flood_wait":
            if not isinstance(answer.get("wait_seconds"), int):
                raise AssertionError("a flood wait without its seconds: %r" % (answer,))
            continue
        if answer.get("error") is not None or not isinstance(answer.get("message_id"), int):
            raise AssertionError("a send that is neither delivered nor a flood wait: %r" % (answer,))
    if len(marks) < 2:
        raise AssertionError("fewer than two sends were delivered, so no gap was measured: %r" % ([a.get("error") for a in answers],))
    gaps = [round(b - a, 3) for a, b in zip(marks, marks[1:])]
    if min(gaps) < interval - slack:
        raise AssertionError("two sends to one chat were %.3f seconds apart, under the %.1f of the pace: %r" % (min(gaps), interval, gaps))
    return gaps


class DcSession(Session):
    """The relay in forward mode, the plugin's own driver and a bot that polls: everything the test-DC class needs, in one object. The class is PARKED (the test DCs no longer make accounts for 99966 numbers):
    its callers skip with `PARKED_REASON` first, so nothing here runs, and it needs the owner's `TG_TEST_API_ID` and `TG_TEST_API_HASH` once it is resumed. The bot is made by the scripted BotFather dialogue; its token goes from the plugin's private file into the temporary project's `bot.env` (mode 0600) and
    nowhere else. The bot polls (`TG_POLL=1`): `setWebhook` needs a public HTTPS address, and this machine publishes no port."""

    def __init__(self, test: unittest.TestCase, fixture: str) -> None:
        super().__init__(test, fixture, mode="forward")
        import tg_accounts
        import tg_user
        self.accounts_module, self.user_module = tg_accounts, tg_user

    def up_relay(self) -> None:
        done = self.relay("up", "--mode", "forward", "--service", "bot", "--env-name", API_ROOT_VAR)
        if done.returncode != 0:
            raise AssertionError("relay up (forward) failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-600:]))
        self.test.addCleanup(self.cleanup_dc)

    def accounts(self, *args: str, timeout: float = 900.0) -> "subprocess.CompletedProcess[str]":
        return self.project.script(TGQA / "tg_accounts.py", *args, "--run", self.run_id, timeout=timeout)

    def state(self) -> dict:
        return self.accounts_module.read_state(self.project.root, self.run_id) or {}

    def session_dir(self) -> Path:
        return Path(self.state()["session_dir"])

    def whoami(self, role: str) -> int:
        caller = self.accounts_module.Caller(self.project.root, self.run_id, role, self.session_dir(), os.environ, [self.accounts_module.BOTFATHER])
        answer = caller("whoami", {})
        if not isinstance(answer, dict) or not isinstance(answer.get("user_id"), int):
            raise AssertionError("whoami answered %r" % (answer if not isinstance(answer, dict) else sorted(answer),))
        return answer["user_id"]

    def bot_username(self) -> str:
        return self.accounts_module.bot_username(self.run_id)

    def retarget(self) -> None:
        """The scope names the bot BotFather made (its name comes from the run's nonce, so it is known before the dialogue): rewrite the scope and let the harness confirm it again."""
        import confirmations
        import qa_guard
        scope = self.project.root / paths.STATE_DIR / "scope.yml"
        scope.write_text(scope.read_text(encoding="utf-8").replace(BOT_NAME, "@" + self.bot_username()), encoding="utf-8")
        confirmations.confirm(paths.approvals_dir(self.project.root), run_id=self.run_id, scope_sha256=qa_guard.need_scope(self.project.root).sha256,
                              answer="yes, this scope is right (live harness plays the human)")

    def start_bot(self, owners: Dict[str, int]) -> None:
        """Bring the polling bot up behind the relay: its token is the BotFather bot's, its order owners are the two accounts."""
        token = (self.session_dir() / self.accounts_module.TOKEN_FILE).read_text(encoding="ascii").strip()
        self.project.write_env({"TG_POLL": "1", "ORDER_OWNER_A": str(owners["a"]), "ORDER_OWNER_B": str(owners["b"])}, token=token)
        override = ".deep-qa/runs/%s/telegram/relay.override.yml" % self.run_id
        done = self.project.live.sandbox("up", "--run", self.run_id, "--compose", "compose.yml", "--compose", override, timeout=900.0)
        if done.returncode != 0:
            raise AssertionError("sandbox up failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-800:]))
        done = self.relay("attach")
        if done.returncode != 0:
            raise AssertionError("relay attach failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-600:]))

    def op(self, role: str, op: str, args: Dict[str, object], *, ctx: Optional[Dict[str, object]] = None, timeout: float = 600.0) -> dict:
        """One operation of the driver through `tg_user.py op` (the guard, the pace and the ledger are the plugin's); the arguments go on standard input, never on a command line."""
        body = dict(args)
        if ctx:
            body["ctx"] = ctx
        done = self.project.script(TGQA / "tg_user.py", "op", "--run", self.run_id, "--target", "bot:@" + self.bot_username(), "--role", role, "--op", op, "--json", "-",
                                   timeout=timeout, stdin=json.dumps(body))
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        if done.returncode != 0 or not lines:
            raise AssertionError("op %s as %s failed (exit %d): %s" % (op, role, done.returncode, done.stderr.strip()[-400:]))
        return json.loads(lines[-1])["result"]

    def send_and_wait(self, role: str, text: str, *, timeout_s: int = 30) -> dict:
        """Send `text` to the bot as `role`; the bot's first reply (a message dict with `message_id`, `text`, `buttons`)."""
        sent = self.op(role, "send_text", send_args(self.bot_username(), text))
        got = self.op(role, "wait_reply", wait_args(self.bot_username(), sent["message_id"], timeout_s))
        if got.get("timed_out") or not got.get("messages"):
            raise AssertionError("the bot did not answer %r within %d seconds" % (text, timeout_s))
        return got["messages"][0]

    def run_values(self) -> List[str]:
        """Every secret value of this run, as the plugin's own scrub knows them (the session string, the bot token, the test numbers, `TG_TEST_API_HASH`), plus `TG_TEST_API_ID`."""
        import secrets_scrub
        found = set(secrets_scrub.tg_values(self.project.root, os.environ))
        if os.environ.get("TG_TEST_API_ID"):
            found.add(os.environ["TG_TEST_API_ID"])
        return sorted(v for v in found if len(v) >= 6)

    def cleanup_dc(self) -> None:
        """`tg_accounts.py down` (it removes the driver's container and every session) and then the relay; both are also in the by-label cleanup of the harness."""
        try:
            self.accounts("down", timeout=300.0)
        finally:
            self.stop()
