"""The live fixtures read as files (no Docker needed): what pins them, and what the build of the Go fixture is allowed to do."""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402,F401  (puts the test helpers on the path)
import mcp_cli_live as L  # noqa: E402
import provision  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GO = FIXTURES / "cli_go"


class GoFixture(unittest.TestCase):
    def test_go_sum_pins_cobra_pflag_and_mousetrap_by_hash(self):
        lines = (GO / "go.sum").read_text().splitlines()
        for module, version in (("github.com/spf13/cobra", "v1.10.2"), ("github.com/spf13/pflag", "v1.0.9"), ("github.com/inconshreveable/mousetrap", "v1.1.0")):
            source = [l for l in lines if l.startswith("%s %s h1:" % (module, version))]              # the hash of the module's files, not only of its go.mod
            self.assertEqual(len(source), 1, module)
            self.assertRegex(source[0], r" h1:[A-Za-z0-9+/]{43}=$", module)
        self.assertTrue(all(re.fullmatch(r"\S+ v\S+(?:/go\.mod)? h1:[A-Za-z0-9+/]{43}=", line) for line in lines if line.strip()))

    def test_the_build_checks_what_it_reads_against_go_sum_and_the_checksum_database(self):
        docker = (GO / "Dockerfile").read_text()
        instructions = [l for l in docker.splitlines() if not l.lstrip().startswith("#")]
        code = "\n".join(instructions)
        self.assertIn("ENV GOFLAGS=-mod=mod", code)
        self.assertLess(code.index("ENV GOFLAGS=-mod=mod"), code.index("go mod vendor"))                  # go.sum is read, never rewritten around
        for forbidden in ("GONOSUMDB", "GONOSUMCHECK", "GOSUMDB=off", "GOFLAGS=-insecure", "-insecure", "GOINSECURE", "GOPRIVATE", "GOFLAGS=-mod=mod -", "go mod tidy", "go get"):
            self.assertNotIn(forbidden, code, forbidden)
        self.assertIn("COPY go.mod go.sum main.go", code)
        self.assertRegex(docker, r"(?m)^# THE BUILD USES THE NETWORK, ONCE")                              # said plainly where the build is written

    def test_the_golang_base_is_the_digest_of_the_lock_and_the_network_use_is_said_in_every_place(self):
        entry = provision.load_lock()["tools"]["golang"]
        self.assertIn("FROM golang@%s" % entry["digest"], (GO / "Dockerfile").read_text())
        self.assertIn("Go module proxy", entry["note"])
        self.assertNotIn("builds it with no network", entry["note"])
        readme = (Path(__file__).resolve().parent / "README.md").read_text()
        row = next(l for l in readme.splitlines() if l.startswith("| `fixtures/cli_go`"))
        self.assertIn("Go module proxy", row)
        self.assertNotIn("build needs no network", row)


class BaseImages(unittest.TestCase):
    def test_every_python_fixture_builds_on_the_pinned_python_slim(self):
        pinned = provision.load_lock()["tools"]["python-slim"]["digest"]
        for folder in sorted(FIXTURES.iterdir()):
            docker = (folder / "Dockerfile")
            if folder.name.startswith(("mcp_", "cli_clean", "cli_buggy", "tui_")):
                self.assertIn("FROM python:3.12-slim@%s" % pinned, docker.read_text(), folder.name)

    def test_the_tui_fixtures_say_that_the_tmux_package_is_not_pinned(self):
        for name in ("tui_clean", "tui_buggy"):
            text = (FIXTURES / name / "Dockerfile").read_text()
            self.assertRegex(text, r"(?i)moving part", name)
            self.assertIn("apt-get install -y --no-install-recommends tmux", text)


class TelegramFixtures(unittest.TestCase):
    """The Telegram fixtures and the module that runs them, read as files: nothing may open a port on this machine (the owner's rule for plan 5, task 20)."""

    BOTS = ("tg_bot_clean", "tg_bot_buggy")
    LIVE = Path(__file__).resolve().parent

    def test_the_bots_build_on_the_pinned_python_slim_with_hash_locked_wheels_and_the_two_requirement_files_are_equal(self):
        pinned = provision.load_lock()["tools"]["python-slim"]["digest"]
        texts = []
        for name in self.BOTS:
            self.assertIn("FROM python:3.12-slim@%s" % pinned, (FIXTURES / name / "Dockerfile").read_text(), name)
            required = (FIXTURES / name / "requirements.txt").read_text()
            texts.append(required)
            entries = [e for e in re.split(r"\n(?=\S)", required.strip()) if e]
            self.assertGreater(len(entries), 15)
            for entry in entries:
                self.assertRegex(entry, r"^[A-Za-z0-9_.-]+==[0-9][^ ]* \\\n    --hash=sha256:[0-9a-f]{64}$", name)
            self.assertIn("aiogram==3.34.0", required)
        self.assertEqual(texts[0], texts[1])

    def test_no_telegram_compose_file_publishes_a_port_or_joins_the_host(self):
        for name in self.BOTS + ("tg_miniapp",):
            text = (FIXTURES / name / "compose.yml").read_text()
            code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
            for forbidden in ("ports:", "network_mode", "privileged", "pid: host", "cap_add", "expose:"):
                self.assertNotIn(forbidden, code, (name, forbidden))

    def test_the_live_telegram_module_opens_no_port_and_never_uses_the_publisher(self):
        import ast
        for name in ("test_live_telegram.py", "tg_live.py"):
            tree = ast.parse((self.LIVE / name).read_text())
            docstrings = {id(node.body[0].value) for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body and isinstance(node.body[0], ast.Expr)
                          and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str)}
            words = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings]
            imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            self.assertNotIn("publish", imports, name)                                                  # the plugin's publisher is not used
            for forbidden in ("--publish", "0.0.0.0", "network_mode", "--mode forward"):
                self.assertNotIn(forbidden, words, (name, forbidden))
            for sequence in (n for n in ast.walk(tree) if isinstance(n, (ast.List, ast.Tuple))):
                values = [e.value for e in sequence.elts if isinstance(e, ast.Constant)]
                self.assertFalse("run" in values and "-p" in values, name)                              # `docker run -p` publishes; `docker compose -p` only names a project
                for index, value in enumerate(values[:-1]):
                    self.assertFalse(value == "--network" and values[index + 1] == "host", name)
                    self.assertFalse(value == "--mode" and values[index + 1] == "forward", name)           # the offline class runs the relay in record mode only
            self.assertFalse({"socketserver", "http.server"} & imports, name)                           # and starts no listener of its own

    def test_the_bot_pair_differs_only_where_a_flaw_is_seeded(self):
        clean = (FIXTURES / "tg_bot_clean" / "app" / "server.py").read_text()
        buggy = (FIXTURES / "tg_bot_buggy" / "app" / "server.py").read_text()
        self.assertIn('secret_token=os.environ["WEBHOOK_SECRET"]', clean)
        self.assertNotIn("secret_token", "\n".join(l for l in buggy.splitlines() if not l.lstrip().startswith(('"""', "#"))).replace("secret token", ""))
        self.assertIn("hmac.compare_digest", (FIXTURES / "tg_bot_clean" / "app" / "checks.py").read_text())
        self.assertNotIn("auth_date", (FIXTURES / "tg_bot_buggy" / "app" / "checks.py").read_text().split('"""', 2)[2])


class DcBodies(unittest.TestCase):
    """The test-DC bodies cannot run here (no credentials): what they send is held to the driver's own argument check, so a wrong key fails now and not in a credentialed run."""

    def test_the_arguments_the_bodies_build_pass_the_driver_argument_check_with_their_ctx(self):
        import tg_live as T
        import tg_user
        run = "20261216-130000-abcd"
        chat = "qa_0123456789ab_bot"
        tg_user.check_args("send_text", T.send_args(chat, "ping 1"), run)
        tg_user.check_args("wait_reply", T.wait_args(chat, 7), run)
        args, ctx = tg_user.check_args("press_button", dict(T.press_args(chat, 9, "order:1"), ctx={"case": "idor", "step": "probe", "owner": "a", "marker": "Acme anvil"}), run)
        self.assertEqual((args["by"], args["value"], ctx["owner"], ctx["step"]), ("data", "order:1", "a", "probe"))
        tg_user.check_args("press_button", dict(T.press_args(chat, 9, "order:2"), ctx={"case": "idor", "step": "control", "owner": "b"}), run)
        with self.assertRaises(ValueError):                                                                     # the check does refuse a wrong key
            tg_user.check_args("press_button", {"chat": chat, "message_id": 9, "by": "data", "val": "x"}, run)

    def test_the_bot_username_of_a_run_is_known_before_the_bot_exists_and_is_a_valid_name(self):
        import tg_accounts
        name = tg_accounts.bot_username("20261216-130000-abcd")
        self.assertRegex(name, r"^qa_[0-9a-f]{12}_bot$")
        import tg_user
        self.assertIsNotNone(tg_user._NAME_RE.fullmatch(name))

    def test_a_send_that_failed_or_a_missing_gap_cannot_pass_the_pacing_check(self):
        import tg_live as T
        ok = {"message_id": 5}
        self.assertEqual(T.check_delivered_and_paced([ok, ok, ok], [10.0, 11.2, 12.5]), [1.2, 1.3])
        self.assertEqual(T.check_delivered_and_paced([ok, {"error": "flood_wait", "wait_seconds": 30}, ok], [10.0, 12.0]), [2.0])
        for answers, marks in (([{"error": "rpc_error"}] * 4, []),                                       # four sends that all failed
                               ([ok, {"error": "timeout"}, ok], [10.0, 12.0]),                             # one that failed among delivered ones
                               ([ok, {"message_id": None}], [10.0, 12.0]),                                 # no message id
                               ([ok, {"error": "flood_wait"}], [10.0, 12.0]),                              # a flood wait with no seconds
                               ([ok], [10.0]),                                                             # no gap to measure
                               ([ok, ok, ok], [10.0, 10.4, 12.0])):                                        # a gap under the pace
            with self.assertRaises(AssertionError, msg=repr(answers)):
                T.check_delivered_and_paced(answers, marks)

    def test_a_supplied_bot_token_skips_the_bot_bodies_only_on_purpose_and_never_passes_the_first(self):
        import test_live_telegram as M

        class Fake:
            def __init__(self, source):
                self.source = source

            def state(self):
                return {"bot": {"source": self.source, "username": None}}
        case = M.TestDc("test_test_dc_login_signup_and_botfather_dialogue")
        case.need_botfather_bot(Fake("botfather"))                                                            # a BotFather bot: nothing happens
        with mock.patch.dict(os.environ, {"TG_TEST_BOT_TOKEN": "x"}):
            with self.assertRaises(unittest.SkipTest) as caught:
                case.need_botfather_bot(Fake("supplied"))
        self.assertIn("supplied on purpose", str(caught.exception))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TG_TEST_BOT_TOKEN", None)
            with self.assertRaises(AssertionError):                                                           # no token was supplied and the bot is not BotFather's: that is a failure, not a skip
                case.need_botfather_bot(Fake("supplied"))
        self.assertIn('state["bot"]["source"], "botfather"', (Path(__file__).resolve().parent / "test_live_telegram.py").read_text())

    def test_the_test_dc_class_is_parked_with_its_reason_and_sources(self):
        """Telegram's test DCs no longer make accounts for the 99966 numbers (2026-12-17): the class skips, with the credential check first and the parked reason always, and never tries to sign in."""
        import test_live_telegram as M
        parked = "Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026; live checks go through a driver bound to `~~tg-user`"

        def boom(*args, **kwargs):
            raise AssertionError("a parked class must not build a session, so it cannot sign in")

        def skip_reason(env, absent=()):
            with mock.patch.dict(os.environ, env), mock.patch.object(M.harness, "require_live", lambda cls: None), mock.patch.object(M.T, "DcSession", boom):
                for name in absent:
                    os.environ.pop(name, None)
                with self.assertRaises(unittest.SkipTest) as caught:
                    M.TestDc.setUpClass()
            return str(caught.exception)

        ready = skip_reason({"DEEP_QA_LIVE_TELEGRAM": "1", "TG_TEST_API_ID": "1", "TG_TEST_API_HASH": "demo"})                  # every credential is set and the class still does not run
        self.assertIn(parked, ready)
        for source in ("gotd", "dcs/test.go", "mctl-telegram #854", "#987", "TDLib issue of 2026-10-26"):
            self.assertIn(source, ready, source)
        self.assertNotIn("recorded pending", ready)                                                                              # the credential reason is not the one that is given when they are set
        missing = skip_reason({"DEEP_QA_LIVE_TELEGRAM": "1"}, absent=("TG_TEST_API_ID", "TG_TEST_API_HASH"))
        self.assertIn("TG_TEST_API_ID and TG_TEST_API_HASH not supplied", missing)                                              # the credential check stays in front of the parked reason
        self.assertLess(missing.index("not supplied"), missing.index(parked))
        optout = skip_reason({}, absent=("DEEP_QA_LIVE_TELEGRAM",))
        self.assertIn("DEEP_QA_LIVE_TELEGRAM=1 is not set", optout)
        self.assertIn(parked, optout)
        self.assertTrue(M.PARKED_REASON.startswith(parked))
        source = (Path(__file__).resolve().parent / "test_live_telegram.py").read_text()
        self.assertIn("def test_test_dc_login_signup_and_botfather_dialogue", source)                                           # the bodies stay

    def test_the_bodies_have_no_placeholder_that_can_only_fail(self):
        text = (Path(__file__).resolve().parent / "test_live_telegram.py").read_text()
        self.assertNotIn("not written yet", text)
        self.assertNotIn('self.fail("not', text)


class Skips(unittest.TestCase):
    def test_a_fixture_image_that_cannot_be_built_skips_the_class_with_the_reason(self):
        with mock.patch.object(harness, "docker", lambda *args, **kw: (1, "", "pull access denied")):
            with self.assertRaises(unittest.SkipTest) as caught:
                L.build_image("mcp_clean", "no-such-tag")
        self.assertIn("pull access denied", str(caught.exception))
        self.assertIn("dq-live-mcp-clean:no-such-tag", str(caught.exception))

    def test_the_cli_class_needs_the_pinned_golang_image_before_it_builds_anything(self):
        source = (Path(__file__).resolve().parent / "test_live_mcp_cli.py").read_text()
        body = source[source.index("class CliLive"):source.index("def open(self, fixture: str, *, mode")]
        self.assertIn('"golang"', body)
        self.assertLess(body.index("need_tool(tool)"), body.index("L.build_image"))

    def test_a_missing_pinned_tool_skips_with_its_name(self):
        with mock.patch.object(provision, "_docker_state", lambda *a, **k: (False, "image not pulled")):
            with self.assertRaises(unittest.SkipTest) as caught:
                harness.need_tool("golang")
        self.assertIn("golang", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
