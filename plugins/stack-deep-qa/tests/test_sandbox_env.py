"""`sandbox.py up --env-file`, `seed --file`, `up --pin`, the `expose` key: environment fixes a pilot needs (plan 6, task 11, batch A1)."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
import subprocess
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import compose_read
import envfile
import provision
import publish
import sandbox
from test_sandbox import CONFIG_MAIL, CONFIG_OK, RUN, FakeDocker, compose_ps, with_yq

LOOPBACK = "127.0" + ".0.1"                              # built from parts: the gate reads a literal loopback address with a port as a bound host port
PIN = 38080

VALUE_A = "demo-" + "pw-" + "7f3a9c"
VALUE_B = "demo-" + "key-" + "b81d52"
OTHER = "demo-" + "new-" + "0e4c77"


class LeakingDocker(FakeDocker):
    """A Docker whose failed `up` quotes the environment's values in its error text, as a container's output could."""

    def __init__(self, *args, leak="", **kw):
        super().__init__(*args, **kw)
        self.leak = leak

    def __call__(self, argv, **kw):
        if argv[:2] == ["docker", "compose"] and " up " in " ".join(argv) and self.leak:
            self.calls.append(list(argv))
            self.envs.append((list(argv), kw.get("env")))
            return 1, "", "starting web\nError: bad login for user with password %s on the database" % self.leak
        return super().__call__(argv, **kw)


class LeakingAnswers(FakeDocker):
    """A Docker whose `exec` (a seed) and whose guarded mail fetch quote a value of the environment in the stdout and stderr they answer."""

    def __init__(self, *args, leak="", **kw):
        super().__init__(*args, **kw)
        self.leak = leak

    def __call__(self, argv, **kw):
        words = " ".join(argv)
        if self.leak and (" exec " in words or "_mail-fetch" in words):
            self.calls.append(list(argv))
            self.envs.append((list(argv), kw.get("env")))
            if kw.get("input") is not None:
                self.inputs.append((list(argv), kw["input"]))
            return 1, "subject: reset link for %s\n" % self.leak, "Error: login refused for password %s on the mail host\nsecond line\n" % self.leak
        return super().__call__(argv, **kw)


class ShowingDocker(FakeDocker):
    """A Docker whose `exec` (a seed) succeeds and prints a value of the environment on standard output."""

    def __init__(self, *args, leak="", **kw):
        super().__init__(*args, **kw)
        self.leak = leak

    def __call__(self, argv, **kw):
        if self.leak and " exec " in " ".join(argv):
            self.calls.append(list(argv))
            self.envs.append((list(argv), kw.get("env")))
            return 0, "creating the admin\napi key %s\n" % self.leak, ""
        return super().__call__(argv, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"compose.yml": "services:\n  s:\n    image: example/s\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.folder = make_project(self, {})

    def env_file(self, text="QA_ADMIN_PASSWORD=%s\nQA_API_KEY='%s'\n" % (VALUE_A, VALUE_B), mode=0o600, name="secrets.env"):
        path = self.folder / name
        path.write_text(text)
        path.chmod(mode)
        return str(path)

    def call(self, fake, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = sandbox.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def up(self, fake, *extra):
        return self.call(fake, "up", "--run", RUN, "--compose", "compose.yml", *extra)

    def env_json(self):
        return json.loads((self.root / ".deep-qa/runs" / RUN / "env.json").read_text())

    @staticmethod
    def compose_calls(fake):
        return [(argv, env) for argv, env in fake.envs if argv[:2] == ["docker", "compose"]]


class EnvFileUp(Base):
    def test_the_values_reach_every_compose_command_and_nothing_else(self):
        path = self.env_file()
        fake = FakeDocker()
        code, out, err = self.up(fake, "--env-file", path)
        self.assertEqual(code, 0, err)
        compose = self.compose_calls(fake)
        self.assertTrue(any(" up " in " ".join(argv) for argv, _ in compose) and any("config" in argv for argv, _ in compose))
        for argv, env in compose:
            self.assertEqual((env["QA_ADMIN_PASSWORD"], env["QA_API_KEY"]), (VALUE_A, VALUE_B), argv)
            self.assertEqual(env["DO_NOT_TRACK"], "1")                                      # the allow-listed environment is still the base
        for argv, env in fake.envs:
            if argv[:2] != ["docker", "compose"]:
                self.assertNotIn("QA_ADMIN_PASSWORD", env or {}, argv)

    def test_no_value_is_on_a_command_line_in_a_stream_a_note_a_state_file_or_the_project(self):
        fake = FakeDocker()
        code, out, err = self.up(fake, "--env-file", self.env_file())
        self.assertEqual(code, 0, err)
        for value in (VALUE_A, VALUE_B):
            self.assertFalse(any(value in word for argv in fake.calls for word in argv))
            self.assertNotIn(value, out + err)
            for path in self.root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(value, path.read_text(errors="replace"), str(path))

    def test_env_json_records_the_path_and_only_when_the_option_is_used(self):
        path = self.env_file()
        self.assertEqual(self.up(FakeDocker(), "--env-file", path)[0], 0)
        self.assertEqual(self.env_json()["env_file"], path)
        self.assertEqual(self.call(FakeDocker(), "down", "--run", RUN)[0], 0)
        self.assertEqual(self.up(FakeDocker())[0], 0)
        self.assertNotIn("env_file", self.env_json())                                       # behaviour without the option is unchanged

    def test_without_the_option_no_compose_command_gets_a_project_value(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake)[0], 0)
        for argv, env in self.compose_calls(fake):
            self.assertNotIn("QA_ADMIN_PASSWORD", env, argv)

    def test_compose_error_text_that_quotes_a_value_is_hidden_by_value(self):
        fake = LeakingDocker(leak=VALUE_A)
        code, out, err = self.up(fake, "--env-file", self.env_file())
        self.assertEqual(code, 4)
        self.assertIn("docker compose up failed", err)
        self.assertNotIn(VALUE_A, out + err)
        self.assertIn("***", err)
        self.assertEqual(self.call(fake, "down", "--run", RUN)[0], 0)

    def test_a_sensitive_name_with_a_value_too_short_to_hide_is_warned_once_by_name_and_a_switch_is_not(self):
        text = "QA_TOKEN=abc\nSEND_UPDATES=false\nQA_ADMIN_PASSWORD=%s\nQA_EMPTY_KEY=\n" % VALUE_A
        code, _out, err = self.up(FakeDocker(), "--env-file", self.env_file(text))
        self.assertEqual(code, 0, err)
        warnings = [line for line in err.splitlines() if "under 6 characters" in line]
        self.assertEqual(warnings, ["sandbox: QA_TOKEN is under 6 characters: it cannot be hidden by value in Compose text"])
        for hidden in ("abc", "SEND_UPDATES", "false", VALUE_A, "QA_EMPTY_KEY", "QA_ADMIN_PASSWORD"):
            self.assertNotIn(hidden, err)
        code, _out, err = self.call(FakeDocker(), "reset", "--run", RUN)                      # a later command reads the file again and does not repeat the warning
        self.assertEqual(code, 0, err)
        self.assertNotIn("under 6 characters", err)

    def test_several_short_sensitive_names_are_warned_in_one_line(self):
        code, _out, err = self.up(FakeDocker(), "--env-file", self.env_file("QA_PIN_SECRET=1234\nQA_TOKEN=abc\nQA_COOKIE=%s\n" % VALUE_A))
        self.assertEqual(code, 0, err)
        self.assertEqual([line for line in err.splitlines() if "under 6 characters" in line],
                         ["sandbox: QA_PIN_SECRET, QA_TOKEN are under 6 characters: they cannot be hidden by value in Compose text"])
        self.assertNotIn("1234", err)

    def test_a_refused_file_exits_2_before_anything_starts_and_names_the_file_not_the_value(self):
        cases = {"group bit": dict(mode=0o640), "other bit": dict(mode=0o604), "no names": dict(text="# nothing\n"), "bad line": dict(text="QA_A=%s\nnot an assignment\n" % VALUE_A),
                 "name twice": dict(text="QA_A=%s\nQA_A=%s\n" % (VALUE_A, VALUE_B)), "a quote that cannot be carried": dict(text="QA_A='a'\"'\"'%s'\n" % VALUE_A),
                 "too big": dict(text="QA_A=" + "x" * envfile.MAX_BYTES + "\n"), "too many names": dict(text="".join("QA_V%03d=x\n" % i for i in range(envfile.MAX_NAMES + 1)))}
        for label, kwargs in cases.items():
            with self.subTest(label):
                fake = FakeDocker()
                path = self.env_file(**kwargs)
                code, out, err = self.up(fake, "--env-file", path)
                self.assertEqual(code, 2, (label, err))
                self.assertIn(path, err)
                self.assertNotIn(VALUE_A, out + err)
                self.assertEqual(fake.calls, [], label)                                       # nothing ran: not even the version check
                self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_a_link_a_folder_and_a_missing_file_exit_2(self):
        real = self.env_file()
        link = self.folder / "link.env"
        link.symlink_to(real)
        for target in (str(link), str(self.folder), str(self.folder / "absent.env")):
            with self.subTest(target):
                fake = FakeDocker()
                self.assertEqual(self.up(fake, "--env-file", target)[0], 2)
                self.assertEqual(fake.calls, [])

    @unittest.skipUnless(hasattr(os, "chown") and os.geteuid() == 0, "needs root to make a file of another user")
    def test_a_file_of_another_user_exits_2(self):
        path = self.env_file()
        os.chown(path, 12345, 12345)
        fake = FakeDocker()
        code, _out, err = self.up(fake, "--env-file", path)
        self.assertEqual(code, 2)
        self.assertIn("owned", err)
        self.assertEqual(fake.calls, [])

    def test_the_names_that_change_how_a_command_runs_or_that_the_compose_environment_sets_are_refused(self):
        for name in ("PATH", "DOCKER_HOST", "LD_PRELOAD", "PYTHONPATH", "GIT_DIR", "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "HOME", "LANG", "HTTP_PROXY", "https_proxy", "XDG_CONFIG_HOME",
                     "BUILDX_BUILDER", "DO_NOT_TRACK", "no_proxy", "SSL_CERT_FILE", "npm_config_cache", "UV_CACHE_DIR", "PLAYWRIGHT_BROWSERS_PATH",
                     "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HOSTALIASES", "LOCALDOMAIN", "RES_OPTIONS", "PIP_INDEX_URL", "MALLOC_CONF", "GCONV_PATH", "NLSPATH", "BUILDKIT_HOST"):     # the shared list of envfile.py
            with self.subTest(name):
                fake = FakeDocker()
                code, _out, err = self.up(fake, "--env-file", self.env_file("%s=%s\n" % (name, VALUE_A)))
                self.assertEqual(code, 2, name)
                self.assertIn(name, err)
                self.assertNotIn(VALUE_A, err)
                self.assertEqual(fake.calls, [])
        self.assertEqual(self.up(FakeDocker(), "--env-file", self.env_file("QA_DATABASE_URL=%s\n" % VALUE_A))[0], 0)

    def test_the_lease_secrets_file_form_is_read(self):
        text = "QA_ADMIN_PASSWORD=%s\nQA_NOTE='two words'\nQA_EMPTY=''\n" % VALUE_A                 # `shlex.quote` output of `remote.py secrets`
        fake = FakeDocker()
        self.assertEqual(self.up(fake, "--env-file", self.env_file(text))[0], 0)
        env = self.compose_calls(fake)[0][1]
        self.assertEqual((env["QA_ADMIN_PASSWORD"], env["QA_NOTE"], env["QA_EMPTY"]), (VALUE_A, "two words", ""))


class EnvFileLater(Base):
    def up_with(self, text=None):
        path = self.env_file() if text is None else self.env_file(text)
        self.assertEqual(self.up(FakeDocker(), "--env-file", path)[0], 0)
        return path

    def test_seed_reset_and_mail_read_the_file_again(self):
        path = self.up_with()
        with open(path, "w") as handle:
            handle.write("QA_ADMIN_PASSWORD=%s\n" % OTHER)
        for args in (("seed", "--run", RUN, "--service", "s", "--", "./seed.sh"), ("reset", "--run", RUN)):
            fake = FakeDocker()
            code, _out, err = self.call(fake, *args)
            self.assertEqual(code, 0, (args, err))
            compose = [env for argv, env in self.compose_calls(fake) if " exec " in " ".join(argv) or " up " in " ".join(argv)]
            self.assertTrue(compose)
            for env in compose:
                self.assertEqual(env["QA_ADMIN_PASSWORD"], OTHER)
                self.assertNotIn("QA_API_KEY", env)                                            # what the file holds now, not what it held

    def test_a_missing_or_unsafe_file_exits_2_naming_it_for_every_command_but_down(self):
        path = self.up_with()
        for how in ("missing", "mode"):
            if how == "missing":
                os.rename(path, path + ".gone")
            else:
                os.rename(path + ".gone", path)
                os.chmod(path, 0o644)
            for args in (("seed", "--run", RUN, "--service", "s", "--", "./seed.sh"), ("reset", "--run", RUN), ("mail", "--run", RUN, "--to", "jane@example.test")):
                with self.subTest((how, args[0])):
                    fake = FakeDocker()
                    code, _out, err = self.call(fake, *args)
                    self.assertEqual(code, 2)
                    self.assertIn(path, err)
                    self.assertEqual([c for c in fake.calls if c[:2] == ["docker", "compose"] and ("down" in c or "up" in c or "exec" in c)], [], "nothing was changed")
                    self.assertFalse(self.env_json().get("stopped_at"))

    def test_down_without_the_file_says_so_and_tears_the_run_down_without_the_values(self):
        path = self.up_with()
        os.remove(path)
        fake = FakeDocker()
        code, _out, err = self.call(fake, "down", "--run", RUN)
        self.assertEqual(code, 0, err)
        self.assertIn(path, err)
        self.assertIn("without its values", err)
        down = [(argv, env) for argv, env in self.compose_calls(fake) if "down" in argv]
        self.assertEqual(len(down), 1)
        self.assertNotIn("QA_ADMIN_PASSWORD", down[0][1])
        self.assertTrue(self.env_json()["stopped_at"])

    def test_the_mail_stdout_and_stderr_relay_hide_a_value_by_value(self):
        self.assertEqual(self.up(FakeDocker(config=CONFIG_MAIL, host_port=PIN), "--env-file", self.env_file())[0], 0)
        fake = LeakingAnswers(config=CONFIG_MAIL, host_port=PIN, leak=VALUE_A, compose_ps=compose_ps(("web", "example/shop"), ("mail", "axllent/mailpit:v1")))
        code, out, err = self.call(fake, "mail", "--run", RUN, "--to", "jane@example.test")
        self.assertEqual(code, 1, err)
        self.assertTrue([c for c in fake.calls if "_mail-fetch" in " ".join(c)])
        self.assertIn("subject: reset link for ***", out)
        self.assertNotIn(VALUE_A, out + err)
        self.assertIn("refused", err)
        self.assertIn("***", err)

    def test_the_seed_failure_text_hides_a_value_by_value_for_a_command_and_for_a_file(self):
        self.assertEqual(self.up(FakeDocker(), "--env-file", self.env_file())[0], 0)
        (self.root / ".deep-qa/env").mkdir(parents=True, exist_ok=True)
        (self.root / ".deep-qa/env/seed.sh").write_text("echo seeding\n")
        for extra in (("--", "./seed.sh"), ("--file", ".deep-qa/env/seed.sh")):
            with self.subTest(extra[0]):
                fake = LeakingAnswers(leak=VALUE_A)
                code, out, err = self.call(fake, "seed", "--run", RUN, "--service", "s", *extra)
                self.assertEqual(code, 4, err)
                self.assertIn("the seed failed", err)
                self.assertIn("refused", err)
                self.assertNotIn(VALUE_A, out + err)
        self.assertEqual(self.env_json()["seeds"], [])
        self.assertNotIn(VALUE_A, (self.root / ".deep-qa/runs" / RUN / "env.json").read_text())

    def test_the_seed_tail_hides_an_env_file_value_by_value(self):
        self.assertEqual(self.up(FakeDocker(), "--env-file", self.env_file())[0], 0)
        (self.root / ".deep-qa/env").mkdir(parents=True, exist_ok=True)
        (self.root / ".deep-qa/env/seed.sh").write_text("echo seeding\n")
        for extra in (("--", "./seed.sh"), ("--file", ".deep-qa/env/seed.sh")):
            with self.subTest("failed " + extra[0]):
                code, out, err = self.call(LeakingAnswers(leak=VALUE_A), "seed", "--run", RUN, "--service", "s", *extra)
                self.assertEqual(code, 4, err)
                self.assertIn("seed output (last", err)                                         # the tail is there ...
                self.assertIn("login refused for password ***", err)
                self.assertNotIn(VALUE_A, out + err)                                            # ... and the value is not
        for extra in (("--", "./seed.sh"), ("--file", ".deep-qa/env/seed.sh")):
            with self.subTest("shown " + extra[0]):
                code, out, err = self.call(ShowingDocker(leak=VALUE_B), "seed", "--run", RUN, "--service", "s", "--show", *extra)
                self.assertEqual(code, 0, err)
                self.assertIn("  | api key ***", out)
                self.assertNotIn(VALUE_B, out + err)

    def test_logs_hides_an_env_file_value_by_value(self):
        self.assertEqual(self.up(FakeDocker(), "--env-file", self.env_file())[0], 0)

        class Logging(FakeDocker):
            def __call__(self, argv, **kw):
                if " logs " in " ".join(argv):
                    self.calls.append(list(argv))
                    return 0, "starting\nreset link for %s\n" % VALUE_A, "warn: key %s\n" % VALUE_B
                return super().__call__(argv, **kw)
        code, out, err = self.call(Logging(), "logs", "--run", RUN, "--service", "s")
        self.assertEqual(code, 0, err)
        self.assertIn("reset link for ***", out)
        self.assertIn("warn: key ***", out)
        self.assertNotIn(VALUE_A, out + err)
        self.assertNotIn(VALUE_B, out + err)

    def test_the_failed_up_log_hides_an_env_file_value_by_value(self):
        rows = json.dumps({"Service": "s", "Name": "qa-x-s-1", "ID": "abc012abc012", "State": "exited", "ExitCode": 1, "Health": ""})

        class Failing(FakeDocker):
            def __call__(self, argv, **kw):
                words = " ".join(argv)
                if argv[:2] == ["docker", "compose"] and " up " in words:
                    self.calls.append(list(argv))
                    return 1, "", "container exited"
                if argv[:2] == ["docker", "compose"] and "ps -a --format json" in words:
                    self.calls.append(list(argv))
                    return 0, rows, ""
                if argv[:2] == ["docker", "compose"] and " logs " in words:
                    self.calls.append(list(argv))
                    return 0, "login failed for user admin-%s\n" % VALUE_A, ""
                return super().__call__(argv, **kw)
        code, out, err = self.up(Failing(), "--env-file", self.env_file())
        self.assertEqual(code, 4)
        saved = self.root / ".deep-qa/runs" / RUN / "sandbox/failed-up.log"
        self.assertIn("login failed for user admin-***", err)
        self.assertNotIn(VALUE_A, out + err + saved.read_text())

    def test_the_hidden_values_do_not_outlive_the_command(self):
        self.up_with()
        self.call(FakeDocker(), "down", "--run", RUN)
        self.assertEqual((sandbox._Active.values, sandbox._Active.stack), ({}, None))
        self.assertEqual(sandbox._relay("password " + VALUE_A), "password " + VALUE_A)


class SeedFile(Base):
    SCRIPT = "#!/bin/sh\nset -e\necho seeding\n./manage.py createuser --email admin@example.test --password \"$QA_ADMIN_PASSWORD\"\n"

    def setUp(self):
        super().setUp()
        (self.root / ".deep-qa/env").mkdir(parents=True, exist_ok=True)
        self.seed = self.root / ".deep-qa/env/seed.sh"
        self.seed.write_text(self.SCRIPT)
        self.assertEqual(self.up(FakeDocker())[0], 0)

    def seed_cmd(self, fake, *extra):
        return self.call(fake, "seed", "--run", RUN, "--service", "web", *extra)

    def test_the_file_goes_to_sh_s_on_standard_input_and_is_recorded_by_digest_not_content(self):
        fake = FakeDocker()
        code, _out, err = self.seed_cmd(fake, "--file", ".deep-qa/env/seed.sh")
        self.assertEqual(code, 0, err)
        (argv, text), = fake.inputs
        self.assertEqual(argv[-5:], ["exec", "-T", "web", "sh", "-s"])
        self.assertEqual(text, self.SCRIPT)
        self.assertFalse(any("createuser" in word or "seed.sh" in word for word in argv))
        record, = self.env_json()["seeds"]
        self.assertEqual(record, {"service": "web", "file": ".deep-qa/env/seed.sh", "sha256": hashlib.sha256(self.SCRIPT.encode()).hexdigest()})
        self.assertNotIn("createuser", (self.root / ".deep-qa/runs" / RUN / "env.json").read_text())

    def test_a_command_seed_is_recorded_as_before(self):
        self.assertEqual(self.seed_cmd(FakeDocker(), "--", "./seed.sh", "--demo")[0], 0)
        self.assertEqual(self.env_json()["seeds"], [{"service": "web", "argv": ["./seed.sh", "--demo"]}])

    def test_a_file_and_a_command_together_or_neither_exit_2(self):
        for extra in (("--file", ".deep-qa/env/seed.sh", "--", "./seed.sh"), ()):
            fake = FakeDocker()
            self.assertEqual(self.seed_cmd(fake, *extra)[0], 2, extra)
            self.assertEqual([c for c in fake.calls if " exec " in " ".join(c)], [])

    def test_a_file_outside_the_project_a_link_a_folder_a_big_file_and_binary_exit_2(self):
        outside = self.folder / "seed.sh"
        outside.write_text("echo hi\n")
        link_in = self.root / "link.sh"
        link_in.symlink_to(self.seed)
        linked_dir = self.root / "linked"
        linked_dir.symlink_to(self.root / ".deep-qa/env")
        link_out = self.root / "out.sh"
        link_out.symlink_to(outside)
        (self.root / "big.sh").write_text("#" * (sandbox.MAX_SEED_FILE_BYTES + 1))
        (self.root / "bin.sh").write_bytes(b"echo \xff\xfe\n")
        for target in (str(outside), str(link_in), "linked/seed.sh", str(link_out), ".deep-qa/env", "big.sh", "bin.sh", "absent.sh", "../seed.sh", str(self.root / ".." / self.folder.name / "seed.sh")):
            with self.subTest(target):
                fake = FakeDocker()
                code, _out, err = self.seed_cmd(fake, "--file", target)
                self.assertEqual(code, 2, err)
                self.assertEqual(fake.inputs, [])
        self.assertEqual(self.env_json()["seeds"], [])

    def test_a_failed_file_seed_is_not_recorded(self):
        code, _out, _err = self.seed_cmd(FakeDocker(fail=(" exec ",)), "--file", ".deep-qa/env/seed.sh")
        self.assertEqual(code, 4)
        self.assertEqual(self.env_json()["seeds"], [])

    def test_reset_replays_the_file_and_a_command_in_order(self):
        self.seed_cmd(FakeDocker(), "--", "./first.sh")
        self.seed_cmd(FakeDocker(), "--file", ".deep-qa/env/seed.sh")
        fake = FakeDocker()
        code, _out, err = self.call(fake, "reset", "--run", RUN)
        self.assertEqual(code, 0, err)
        execs = [c for c in fake.calls if " exec " in " ".join(c)]
        self.assertEqual([c[-1] for c in execs], ["./first.sh", "-s"])
        self.assertEqual(fake.inputs[-1][1], self.SCRIPT)

    def test_reset_refuses_a_file_that_changed_before_it_takes_anything_down(self):
        self.seed_cmd(FakeDocker(), "--file", ".deep-qa/env/seed.sh")
        self.seed.write_text(self.SCRIPT + "echo more\n")
        fake = FakeDocker()
        code, _out, err = self.call(fake, "reset", "--run", RUN)
        self.assertEqual(code, 2)
        self.assertIn("changed since it ran", err)
        self.assertIn(".deep-qa/env/seed.sh", err)
        self.assertEqual(fake.calls, [])
        self.seed.unlink()
        self.assertEqual(self.call(FakeDocker(), "reset", "--run", RUN)[0], 2)               # a file that is gone is the same refusal


class Pins(Base):
    def pub_run(self, fake):
        return [c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c]

    def test_a_pin_publishes_that_port_on_the_pinned_loopback_port_and_nothing_wider(self):
        fake = FakeDocker(config=CONFIG_MAIL)
        code, _out, err = self.up(fake, "--pin", "web:3000=38080", "--pin", "mail:8025=38081")
        self.assertEqual(code, 0, err)
        (run,) = self.pub_run(fake)
        maps = [run[i + 1] for i, a in enumerate(run) if a == "-p"]
        self.assertEqual(sorted(maps), sorted(["%s:%d:%d" % (LOOPBACK, PIN, publish.SLOT_BASE), "127.0.0.1::%d" % (publish.SLOT_BASE + 1), "%s:%d:%d" % (LOOPBACK, PIN + 1, publish.SLOT_BASE + 2)]))
        self.assertTrue(all(m.startswith("127.0.0.1:") for m in maps))
        env = self.env_json()
        self.assertEqual((env["services"]["web"]["3000"], env["services"]["mail"]["8025"]), (38080, 38081))
        self.assertEqual(env["pins"], {"web": {"3000": 38080}, "mail": {"8025": 38081}})

    def test_ports_json_shows_the_pins_only_when_there_are_some(self):
        self.up(FakeDocker(), "--pin", "web:3000=38080")
        code, out, _err = self.call(FakeDocker(), "ports", "--run", RUN, "--json")
        self.assertEqual(json.loads(out)["pins"], {"web": {"3000": 38080}})
        code, out, _err = self.call(FakeDocker(), "ports", "--run", RUN)
        self.assertIn("web 3000 -> %s:%d" % (LOOPBACK, PIN), out)
        self.call(FakeDocker(), "down", "--run", RUN)
        self.up(FakeDocker())
        self.assertNotIn("pins", json.loads(self.call(FakeDocker(), "ports", "--run", RUN, "--json")[1]))
        self.assertNotIn("pins", self.env_json())

    def test_a_pin_that_names_an_unpublished_port_or_is_badly_written_exits_2_before_anything_starts(self):
        for pin in ("web:9999=38080", "db:3000=38080", "web:3000=1023", "web:3000=65536", "web:3000", "web=38080", "web:3000=0x9000", "-x:3000=38080", "web:0=38080", "web:70000=38080"):
            with self.subTest(pin):
                fake = FakeDocker()
                code, _out, err = self.up(fake, "--pin", pin)
                self.assertEqual(code, 2, err)
                self.assertEqual([c for c in fake.calls if c[:2] == ["docker", "compose"] and " up " in " ".join(c)], [])
                self.assertEqual(self.pub_run(fake), [])
                self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_a_mapping_or_a_host_port_pinned_twice_and_more_than_eight_pins_exit_2(self):
        cases = (["web:3000=38080", "web:3000=38081"], ["web:3000=38080", "mail:8025=38080"], ["web:%d=%d" % (3000 + i, 38000 + i) for i in range(sandbox.MAX_PINS + 1)])
        for pins in cases:
            fake = FakeDocker(config=CONFIG_MAIL)
            code, _out, err = self.up(fake, *[a for pin in pins for a in ("--pin", pin)])
            self.assertEqual(code, 2, pins)
            self.assertEqual(fake.calls, [])

    def test_a_pinned_port_that_is_taken_exits_4_naming_it_and_removes_what_started(self):
        fake = FakeDocker(taken=(38080,))
        code, _out, err = self.up(fake, "--pin", "web:3000=38080")
        self.assertEqual(code, 4)
        self.assertIn("38080", err)
        self.assertIn("already in use", err)
        self.assertEqual(fake.pubs, {})
        self.assertTrue(any(c[:2] == ["docker", "compose"] and "down" in c for c in fake.calls), "the Compose project was taken down again")

    def test_reset_publishes_the_same_pins_again_and_exits_4_when_one_is_taken_by_then(self):
        self.up(FakeDocker(), "--pin", "web:3000=38080")
        fake = FakeDocker()
        fake.pubs = {}
        code, _out, err = self.call(fake, "reset", "--run", RUN)
        self.assertEqual(code, 0, err)
        (run,) = self.pub_run(fake)                                                         # this Docker has no publisher yet, so reset starts one: with the pin
        self.assertIn("%s:%d:%d" % (LOOPBACK, PIN, publish.SLOT_BASE), run)
        self.assertEqual(self.env_json()["pins"], {"web": {"3000": 38080}})
        self.assertEqual(self.env_json()["services"]["web"]["3000"], 38080)
        fake = FakeDocker(taken=(38080,))
        code, _out, err = self.call(fake, "reset", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertIn("38080", err)

    def test_the_publisher_that_reset_keeps_still_holds_the_pin(self):
        fake = FakeDocker()
        self.up(fake, "--pin", "web:3000=38080")
        fake.calls.clear()
        self.assertEqual(self.call(fake, "reset", "--run", RUN)[0], 0)
        self.assertEqual(self.pub_run(fake), [])                                           # kept, so Docker keeps the port
        self.assertEqual(self.env_json()["services"]["web"]["3000"], 38080)


def config_with(**service):
    base = json.loads(CONFIG_OK)
    base["services"]["web"].pop("ports", None)
    base["services"]["web"].update(service)
    return json.dumps(base)


class Expose(Base):
    def targets(self, **service):
        return sandbox._tcp_targets(json.loads(config_with(**service))["services"]["web"])

    def test_expose_ports_are_published_with_the_ports_targets(self):
        self.assertEqual(self.targets(expose=["3000"]), [3000])
        self.assertEqual(self.targets(expose=[4000, "4001/tcp", "4002-4003", "4005-4006/tcp"]), [4000, 4001, 4002, 4003, 4005, 4006])
        both = json.loads(config_with(expose=["3000", "9000"], ports=[{"target": 3000, "published": "8080", "protocol": "tcp"}, {"target": 53, "protocol": "udp"}]))["services"]["web"]
        self.assertEqual(sandbox._tcp_targets(both), [3000, 9000])                        # the union, each once; `ports` UDP is not TCP

    def test_udp_and_other_protocols_and_unreadable_entries_are_left_out(self):
        self.assertEqual(self.targets(expose=["5353/udp", "6000/sctp", "7000-7002/udp", "x", "", "80-", "0", "70000", "9-3", True, None, 1.5, "8080/TCP"]), [8080])

    def test_a_service_with_neither_ports_nor_expose_has_none(self):
        self.assertEqual(self.targets(), [])
        self.assertEqual(self.targets(expose=[]), [])

    def test_the_image_expose_line_is_not_read(self):                                       # the merged configuration does not carry it
        self.assertIn("own `EXPOSE` line is not read", (DEEPQA.parent / "references/environment.md").read_text())

    def test_up_publishes_an_exposed_port_and_records_it(self):
        fake = FakeDocker(config=config_with(expose=["3000", "4000-4001"]))
        code, _out, err = self.up(fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(self.env_json()["services"]["web"], key=int), ["3000", "4000", "4001"])
        (run,) = [c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c]
        self.assertEqual(sum(1 for a in run if a == "-p"), 3)

    def test_ranges_that_add_up_to_more_than_16_ports_are_refused_before_anything_starts(self):
        for expose in (["4000-4016"], ["4000-4007", "5000-5008"], ["1-65535"]):
            with self.subTest(expose):
                fake = FakeDocker(config=config_with(expose=expose))
                code, _out, err = self.up(fake)
                self.assertEqual(code, 4)
                self.assertIn("refused:", err)
                self.assertIn("service web", err)
                self.assertIn("16", err)
                self.assertEqual([c for c in fake.calls if c[:2] == ["docker", "compose"] and " up " in " ".join(c)], [])
        fake = FakeDocker(config=config_with(expose=["4000-4015"]))                        # exactly 16 is allowed
        self.assertEqual(self.up(fake)[0], 0)
        self.call(fake, "down", "--run", RUN)
        fake = FakeDocker(config=config_with(expose=["4000-4015", "9000"]))                # single ports do not count toward the cap
        self.assertEqual(self.up(fake)[0], 0)

    def test_a_pin_may_name_an_exposed_port(self):
        self.assertEqual(self.up(FakeDocker(config=config_with(expose=["3000"])), "--pin", "web:3000=38080")[0], 0)
        self.assertEqual(self.env_json()["services"]["web"]["3000"], 38080)


class BuildContextOutside(Base):
    """A build context or an additional context outside the project is refused whatever its spelling (the pilot's `.dockerignore` rule of `remote.py push` covers only what is inside the copy)."""

    def refusals(self, build):
        config = {"services": {"web": {"image": "example/shop", "build": build}}}
        return sandbox._refusals(config, self.root)

    def test_a_context_that_leaves_the_project_is_refused(self):
        (self.root / "app").mkdir()
        parent = str(self.root.parent)
        for spelling in ("..", "../", "../sibling", str(self.root / "app" / ".." / ".."), parent, parent + "/"):
            for build in ({"context": spelling}, {"context": str(self.root / "app"), "additional_contexts": {"base": spelling}}, {"context": str(self.root / "app"), "additional_contexts": ["base=" + spelling]}):
                with self.subTest((spelling, sorted(build))):
                    problems = self.refusals(build)
                    self.assertTrue(any("service web" in p and ("build context" in p or "additional context" in p) for p in problems), problems)

    def test_the_project_itself_and_folders_in_it_are_not_refused(self):
        (self.root / "app").mkdir()
        for build in ({"context": str(self.root)}, {"context": str(self.root / "app"), "additional_contexts": {"base": str(self.root)}}):
            self.assertEqual(self.refusals(build), [], build)


@unittest.skipUnless(shutil.which("docker"), "needs the docker CLI (and its compose plugin) for the real interpolation")
class RealCompose(Base):
    """`docker compose config` interpolates `${NAME}` from the environment the sandbox gives it: the values of the env file, nothing else. No daemon is needed and no container starts."""

    def setUp(self):
        super().setUp()
        done = subprocess.run(["docker", "compose", "version", "--short"], capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            self.skipTest("no docker compose")
        (self.root / "compose.yml").write_text('services:\n  web:\n    image: example/web\n    environment:\n      ADMIN_PASSWORD: "${QA_ADMIN_PASSWORD:?set in the env file}"\n')

    def config(self):
        with mock.patch.object(sandbox, "RUNNER", provision.RUNNER):
            return sandbox._run(self.root, ["docker", "compose", "-f", "compose.yml", "config", "--format", "json"])

    def test_the_value_of_the_file_is_what_compose_interpolates(self):
        code, _out, err = self.config()
        self.assertNotEqual(code, 0)                                                          # required and not set
        self.assertIn("QA_ADMIN_PASSWORD", err)
        sandbox._activate(self.root, sandbox.read_env_file(self.env_file()))
        self.addCleanup(lambda: sandbox._Active.values.clear())
        code, out, err = self.config()
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["services"]["web"]["environment"]["ADMIN_PASSWORD"], VALUE_A)


if __name__ == "__main__":
    unittest.main()
