"""Plan 4 task 9: `maestro_cmd.py`, Maestro flows on the run's device.

No test runs Maestro, adb, aapt2, docker or ssh: the Maestro step (`maestro_cmd.RUN`), the adb and aapt2 calls (`kvm.RUNNER`, `build_app.RUNNER`) and the pinned yq
container (`app_model.RUNNER`) are fakes. The flow files of the tests carry no real YAML unless a test says so: the fake yq answers with the documents the test
registers for a file name. The dry-run commands go through the real gate of the guard (plan 3 ruling J1), not through a fake judge. The demo app is
`com.example.shop`; the role values below are demo values that must never reach an argv, a file of the run or the ledger.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import app_model
import build_app
import common
import devstate
import kvm
import maestro_cmd
import mobile_results
import provision
import qa_guard
import secrets_scrub
import state
from maestro_cmd import Refused
from scope import draft_text

APP = "com.example.shop"
OTHER = "com.example.other"
SERIAL = "emulator-5554"
LOCK = provision.load_lock()
USER_VALUE = "alice-demo-user-name"
SECRET_VALUE = "Pw-demo-ZZ-4471-secret"
ROLE_ENV = {"DEEP_QA_ALICE_USER": USER_VALUE, "DEEP_QA_ALICE_PASSWORD": SECRET_VALUE}
APK_BYTES = b"PK\x03\x04 a debug apk of the demo shop"
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}}]}).replace(
    "roles: []", "roles:\n  - name: alice\n    username: ${DEEP_QA_ALICE_USER}\n    password: ${DEEP_QA_ALICE_PASSWORD}") + (
    "  - id: shop-staging\n    kind: host\n    match: shop.example.test\n    env: staging\n    classes: [observe, mutate]\n")
HEADER = {"appId": APP, "name": "login"}
LOGIN = ["launchApp", {"tapOn": "Sign in"}, {"inputText": "${MAESTRO_USERNAME}"}, {"assertVisible": "Welcome"}]
PLAIN = ["launchApp", {"tapOn": "Sign in"}, {"inputText": "someone@example.test"}, {"assertVisible": "Welcome"}]


def flow_docs(name="login", commands=PLAIN, **header):
    return [dict(HEADER, name=name, **header), list(commands)]


class Fake:
    """Every seam of `maestro_cmd.py`, recording what ran in one ordered `timeline`."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.test = test
        self.timeline = []
        self.docs = {}                           # a flow file's name -> the YAML documents the fake yq prints for it
        self.package = APP
        self.install_exit = 0
        self.logcat_text = ""
        self.logcat_exit = 0
        self.step_exit = 0
        self.step_log = "maestro finished\n"
        self.on_step = None                      # called with (maestro argv, out folder) while the fake Maestro "runs"
        self.installed = []                      # what the fake adb read from the file it was told to install

    # ---- kvm.RUNNER and build_app.RUNNER
    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, dict(env or {})))
        if argv[0].endswith("aapt2"):
            return 0, "package: name='%s' versionCode='1'\n" % self.package, ""
        if "--" in argv and argv[argv.index("--") + 1:][:1] == ["adb"]:
            command = argv[argv.index("--") + 1:]
            if "install" in command:
                path = command[-1]
                self.installed.append((path, Path(path).read_bytes() if os.path.isfile(path) else None))
                return self.install_exit, "Success\n" if not self.install_exit else "", "" if not self.install_exit else "Failure [INSTALL_FAILED]\n"
            if "logcat" in command:
                return self.logcat_exit, self.logcat_text, ""
        return 0, "", ""

    # ---- app_model.RUNNER (the pinned yq)
    def yq(self, argv, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("yq", argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            return 0, "", ""
        name = os.path.basename(mounted_source(argv))
        if name not in self.docs:
            return 1, "", "Error: no such file"
        return 0, "".join(json.dumps(doc, indent=2) + "\n" for doc in self.docs[name]), ""

    # ---- maestro_cmd.RUN
    def step(self, argv, env, cwd, timeout, log):
        argv = [str(w) for w in argv]
        self.timeline.append(("step", argv, dict(env)))
        command = argv[argv.index("--") + 1:]
        out = Path(command[command.index("--output") + 1]).parent
        with open(str(log), "w", encoding="utf-8") as handle:
            handle.write(self.step_log)
        if self.on_step is not None:
            self.on_step(command, out)
        return self.step_exit

    def steps(self):
        return [e for e in self.timeline if e[0] == "step"]

    def installs(self):
        return [e[1] for e in self.timeline if e[0] == "run" and "install" in e[1]]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, "flows/login.yaml": "# a flow\n", "flows/checkout.yaml": "# a flow\n"})
        self.run_id = state.new_run(self.root, "standard")
        self.run_dir = common.paths.run_dir(self.root, self.run_id)
        self.tools_dir = make_project(self, {})
        self.home = make_project(self, {})
        self.environ = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "TMPDIR": str(self.home),
                        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "ANDROID_ADB_SERVER_PORT": "5999", "ANDROID_SERIAL": "R5CT1234", "ADB_SERVER_SOCKET": "tcp:host:5037",
                        "SCW_SECRET_KEY": "scw-demo-secret-value", "NPM_TOKEN": "npm-demo-token-value", "DEEP_QA_KVM_SSH": "user@203.0.113.7", **ROLE_ENV}
        self.fake = Fake(self)
        self.install_pinned()
        self.maestro = self.tools_dir / "maestro/bin/maestro"
        self.maestro.parent.mkdir(parents=True)
        self.maestro.write_text("#!/bin/sh\n", encoding="utf-8")
        self.plant_device()
        self.write_flow("flows/login.yaml", flow_docs("login"))
        self.write_flow("flows/checkout.yaml", flow_docs("checkout"))
        patchers = [mock.patch.object(kvm, "RUNNER", self.fake.runner), mock.patch.object(build_app, "RUNNER", self.fake.runner),
                    mock.patch.object(app_model, "RUNNER", self.fake.yq), mock.patch.object(maestro_cmd, "RUN", self.fake.step),
                    mock.patch.object(provision, "bin_path", lambda name, bin_name, lock, environ: self.maestro),
                    mock.patch.object(common, "subprocess", LedgerAppendInProcess()), mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- the toolchain and the device
    def install_pinned(self):
        sdk = provision.android_root("android-sdk", LOCK, self.environ)
        (sdk / "build-tools/36.0.0").mkdir(parents=True)
        (sdk / "build-tools/36.0.0/aapt2").write_text("#!/bin/sh\n", encoding="utf-8")
        jdk = provision.java_home(LOCK, self.environ)
        (jdk / "bin").mkdir(parents=True)
        (jdk / "bin/java").write_text("#!/bin/sh\n", encoding="utf-8")
        (jdk / "release").write_text('JAVA_VERSION="17.0.21"\n', encoding="utf-8")

    def plant_device(self, **over):
        found = dict(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None, tunnels=[], emulator_pid=None, ports=[],
                     snapshot=False, adb_started=False)
        found.update(over)
        devstate.save(self.root, self.run_id, devstate.Device(**found))

    def write_flow(self, rel, docs):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# a flow\n", encoding="utf-8")
        self.fake.docs[path.name] = docs
        return path

    def build_apk(self, data=APK_BYTES, sha=None):
        mobile = self.run_dir / "mobile"
        mobile.mkdir(exist_ok=True)
        (mobile / "app.apk").write_bytes(data)
        common.write_json_atomic(mobile / "build.json", {"schema": "deep-qa/build@1", "apk": "mobile/app.apk", "sha256": sha or hashlib.sha256(data).hexdigest(),
                                                         "package": APP})

    # ---- running the command
    def main(self, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if environ is not None:
                with mock.patch.dict(os.environ, environ, clear=True):
                    code = maestro_cmd.main(["--root", str(self.root), *args])
            else:
                code = maestro_cmd.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def run_test(self, *extra, flow="flows/login.yaml", expect=0):
        code, out, err = self.main("test", "--run", self.run_id, "--flow", flow, *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def everything_written(self):
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)

    def notes(self):
        found = []
        for line in (self.run_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry.get("event") == "note":
                found.append(entry)
        return found

    def context(self, read=None, top=None):
        scope = qa_guard.need_scope(self.root)
        folder = top or (self.root / "flows")
        return maestro_cmd.Context(APP, scope, read or (lambda path: self.fake.docs[path.name]), os.path.realpath(str(folder)))

    def check(self, docs, read=None, stem="login"):
        return maestro_cmd.check_documents(docs, self.context(read), stem=stem, folder=self.root / "flows")


# ---------------------------------------------------------------- the command line of Maestro

class Argv(Base):
    def dry(self, *args):
        code, out, err = self.main(*args, "--dry-run")
        self.assertEqual(code, 0, out + err)
        plan = json.loads(out)
        self.assertEqual(plan["schema"], "deep-qa/maestro-dry-run@1")
        return plan["commands"]

    def test_maestro_argv_has_the_global_device_option_before_test(self):
        commands = self.dry("test", "--run", self.run_id, "--flow", "flows/login.yaml")
        guard = commands[0]
        cut = guard.index("--")
        self.assertEqual(guard[guard.index("--class") + 1], "mutate")
        self.assertEqual(guard[guard.index("--target") + 1], "app:" + APP)
        self.assertEqual(guard[guard.index("--surface") + 1], "android")
        out = self.run_dir / "mobile/maestro/1"
        self.assertEqual(guard[cut + 1:], [str(self.maestro), "--device", SERIAL, "test", "--format", "junit", "--output", str(out / "report.xml"),
                                           "--test-output-dir", str(out / "artifacts"), "--debug-output", str(out / "debug"),
                                           str(out / "flows/login.yaml")])               # the checked copy, not the file in the project
        self.assertLess(guard.index("--device"), guard.index("test"))
        self.assertFalse((self.run_dir / "mobile/maestro").exists())              # a dry run creates nothing
        self.assertEqual([e for e in self.fake.timeline if e[0] in ("step",)], [])
        tags = self.dry("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--include-tags", "smoke,cart")[0]
        self.assertEqual(tags[-3:-1], ["--include-tags", "smoke,cart"])
        for word in ("-e", "--env", "--analyze", "--no-ansi"):
            self.assertNotIn(word, tags)

    def test_the_logcat_capture_is_a_guarded_observe_command(self):
        commands = self.dry("test", "--run", self.run_id, "--flow", "flows/login.yaml")
        logcat = commands[1]
        self.assertEqual(logcat[logcat.index("--class") + 1], "observe")
        self.assertEqual(logcat[logcat.index("--") + 1:][:5], ["adb", "-s", SERIAL, "logcat", "-d"])

    def test_options_that_send_data_to_a_cloud_or_carry_a_value_do_not_exist(self):
        for extra in (["--analyze"], ["-e", "PASSWORD=x"], ["--env", "A=b"], ["--device", "emulator-5556"]):
            code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--dry-run", *extra)
            self.assertEqual(code, 2, extra)

    def test_a_folder_of_flows_is_run_as_the_folder_and_every_file_is_read(self):
        commands = self.dry("test", "--run", self.run_id, "--flow", "flows")
        self.assertEqual(commands[0][-1], str(self.run_dir / "mobile/maestro/1/flows"))
        self.assertEqual(sorted(os.path.basename(mounted_source(e[1])) for e in self.fake.timeline if e[0] == "yq" and is_yq_run(e[1])), ["checkout.yaml", "login.yaml"])

    def test_a_folder_with_a_workspace_config_is_refused(self):
        for name in ("config.yaml", "config.yml"):
            (self.root / "flows" / name).write_text("flows: ['**']\n", encoding="utf-8")
            code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows", "--dry-run")
            self.assertEqual(code, 4, err)
            self.assertIn("config.yaml", err)
            (self.root / "flows" / name).unlink()

    def test_tags_flows_and_files_are_checked_before_anything_runs(self):
        for extra in (["--include-tags", "a b"], ["--include-tags", "$(id)"], ["--include-tags", "-x"]):
            self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--dry-run", *extra)[0], 2, extra)
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/nothing.yaml", "--dry-run")[0], 2)
        outside = make_project(self, {"x.yaml": "x"})
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", str(outside / "x.yaml"), "--dry-run")[0], 2)
        self.assertEqual(self.main("test", "--run", "20261210-120000-abcd", "--flow", "flows/login.yaml", "--dry-run")[0], 2)
        self.assertEqual([e for e in self.fake.timeline if e[0] == "step"], [])

    def test_a_run_without_a_device_is_refused(self):
        devstate.remove(self.root, self.run_id)
        code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--dry-run")
        self.assertEqual(code, 4)
        self.assertIn("device.py up", err)

    def test_a_remote_device_needs_its_tunnel(self):
        self.plant_device(backend="remote-kvm", ssh="DEEP_QA_KVM_SSH", tunnels=[5151], emulator_pid=4242)
        with mock.patch.object(kvm, "tunnel_alive", lambda pids: False):
            code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml")
        self.assertEqual(code, 4)
        self.assertIn("tunnel", err)
        self.assertEqual(self.fake.steps(), [])


# ---------------------------------------------------------------- the environment and the secrets

class Environment(Base):
    def test_telemetry_environment_is_set_and_never_false(self):
        self.run_test()
        (_kind, _argv, env), = self.fake.steps()
        self.assertEqual(env["MAESTRO_CLI_NO_ANALYTICS"], "1")                      # any value disables it: never 0 or false
        self.assertEqual((env["MAESTRO_DISABLE_UPDATE_CHECK"], env["MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED"], env["DO_NOT_TRACK"]), ("true", "true", "1"))
        for name in maestro_cmd.TELEMETRY:
            self.assertNotIn(env[name].lower(), ("0", "false", ""), name)

    def test_the_environment_is_an_allow_list_and_drops_the_adb_server_variables(self):
        self.run_test()
        (_kind, _argv, env), = self.fake.steps()
        allowed = set(maestro_cmd.ENV_KEEP) | {"JAVA_HOME"} | set(maestro_cmd.TELEMETRY)
        self.assertEqual(set(env) - allowed, set())
        jdk = provision.java_home(LOCK, self.environ)
        self.assertEqual(env["JAVA_HOME"], str(jdk))
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertTrue(env["PATH"].startswith(str(jdk / "bin")))
        for name in ("ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL", "ADB_SERVER_SOCKET", "SCW_SECRET_KEY", "NPM_TOKEN", "DEEP_QA_KVM_SSH", "DEEP_QA_ALICE_PASSWORD"):
            self.assertNotIn(name, env)

    def test_secret_values_never_reach_argv(self):
        self.run_test("--role", "alice")
        (_kind, argv, env), = self.fake.steps()
        self.assertEqual((env["MAESTRO_USERNAME"], env["MAESTRO_PASSWORD"]), (USER_VALUE, SECRET_VALUE))
        for word in argv:
            self.assertNotIn(USER_VALUE, word)
            self.assertNotIn(SECRET_VALUE, word)
        for entry in self.fake.timeline:
            self.assertNotIn(SECRET_VALUE, " ".join(entry[1]))
        self.assertNotIn(SECRET_VALUE, self.everything_written())
        self.assertNotIn(USER_VALUE, self.everything_written())
        code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "alice", "--dry-run")
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET_VALUE, out + err)

    def test_role_env_gives_one_maestro_variable_per_field_and_never_a_switch_of_maestro(self):
        scope = qa_guard.need_scope(self.root)
        self.assertEqual(maestro_cmd.role_env(scope, "alice", self.environ), {"MAESTRO_USERNAME": USER_VALUE, "MAESTRO_PASSWORD": SECRET_VALUE})
        for bad, word in (("nobody", "no role"),):
            with self.assertRaises(ValueError) as raised:
                maestro_cmd.role_env(scope, bad, self.environ)
            self.assertIn(word, str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            maestro_cmd.role_env(scope, "alice", {k: v for k, v in self.environ.items() if k != "DEEP_QA_ALICE_PASSWORD"})
        self.assertIn("DEEP_QA_ALICE_PASSWORD", str(raised.exception))
        self.assertNotIn(USER_VALUE, str(raised.exception))
        clash = type("S", (), {"roles": ({"name": "r", "cli_no_analytics": "${DEEP_QA_ALICE_USER}"},)})()
        with self.assertRaises(ValueError):
            maestro_cmd.role_env(clash, "r", self.environ)          # MAESTRO_CLI_NO_ANALYTICS would switch the telemetry back on
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "nobody", "--dry-run")[0], 2)

    # ---- a role that logs in at run time carries a `token` whose variable is unset by design: a flow types the credentials, never a bearer token
    def runtime_login_role(self, **over):
        role = {"name": "dora", "email": "${DEEP_QA_DORA_EMAIL}", "password": "${DEEP_QA_DORA_PASSWORD}", "token": "${DEEP_QA_DORA_TOKEN}"}
        role.update(over)
        return type("S", (), {"roles": (role,)})()

    def test_role_env_skips_the_token_key_when_its_variable_is_unset(self):
        environ = {"DEEP_QA_DORA_EMAIL": USER_VALUE, "DEEP_QA_DORA_PASSWORD": SECRET_VALUE}
        self.assertEqual(maestro_cmd.role_env(self.runtime_login_role(), "dora", environ), {"MAESTRO_EMAIL": USER_VALUE, "MAESTRO_PASSWORD": SECRET_VALUE})

    def test_role_env_never_passes_the_token_even_when_its_variable_is_set(self):
        token = "tok-demo-QQ-9921-bearer"
        environ = {"DEEP_QA_DORA_EMAIL": USER_VALUE, "DEEP_QA_DORA_PASSWORD": SECRET_VALUE, "DEEP_QA_DORA_TOKEN": token}
        got = maestro_cmd.role_env(self.runtime_login_role(), "dora", environ)
        self.assertEqual(got, {"MAESTRO_EMAIL": USER_VALUE, "MAESTRO_PASSWORD": SECRET_VALUE})
        self.assertNotIn(token, repr(got))
        self.assertNotIn("MAESTRO_TOKEN", got)
        for line_break in ("tok\nen", "tok\ren"):                    # the token is not read, so even a malformed one is not this function's business
            self.assertEqual(maestro_cmd.role_env(self.runtime_login_role(), "dora", dict(environ, DEEP_QA_DORA_TOKEN=line_break)), got)

    def test_role_env_keeps_its_rules_for_every_other_key_of_a_role_with_a_token(self):
        scope = self.runtime_login_role()
        with self.assertRaises(ValueError) as raised:
            maestro_cmd.role_env(scope, "dora", {"DEEP_QA_DORA_EMAIL": USER_VALUE})                      # password unset
        self.assertIn("DEEP_QA_DORA_PASSWORD", str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            maestro_cmd.role_env(scope, "dora", {"DEEP_QA_DORA_EMAIL": "a\nb", "DEEP_QA_DORA_PASSWORD": SECRET_VALUE})
        self.assertIn("line break", str(raised.exception))
        with self.assertRaises(ValueError):
            maestro_cmd.role_env(self.runtime_login_role(cli_x="${DEEP_QA_DORA_EMAIL}"), "dora", {"DEEP_QA_DORA_EMAIL": USER_VALUE, "DEEP_QA_DORA_PASSWORD": SECRET_VALUE})

    def test_a_role_with_only_a_token_has_no_value_to_pass(self):
        scope = type("S", (), {"roles": ({"name": "svc", "token": "${DEEP_QA_SVC_TOKEN}"},)})()
        for environ in ({}, {"DEEP_QA_SVC_TOKEN": "tok-demo-QQ-9921-bearer"}):
            with self.assertRaises(ValueError) as raised:
                maestro_cmd.role_env(scope, "svc", environ)
            self.assertIn("has no value to pass", str(raised.exception))
            self.assertNotIn("tok-demo", str(raised.exception))

    def test_a_run_time_login_role_runs_a_flow_with_its_credentials_and_no_token(self):
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(SCOPE.replace("roles:\n  - name: alice\n", "roles:\n  - name: dora\n    email: ${DEEP_QA_DORA_EMAIL}\n    password: ${DEEP_QA_DORA_PASSWORD}\n"
                                       "    token: ${DEEP_QA_DORA_TOKEN}\n  - name: alice\n"), encoding="utf-8")
        environ = dict(self.environ, DEEP_QA_DORA_EMAIL=USER_VALUE, DEEP_QA_DORA_PASSWORD=SECRET_VALUE)      # the token variable is unset
        code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "dora", environ=environ)
        self.assertEqual(code, 0, out + err)
        (_kind, argv, env), = self.fake.steps()
        self.assertEqual({k: v for k, v in env.items() if k.startswith("MAESTRO_") and k not in maestro_cmd.TELEMETRY},
                         {"MAESTRO_EMAIL": USER_VALUE, "MAESTRO_PASSWORD": SECRET_VALUE})

    def test_the_android_and_the_mac_path_share_the_one_function_that_names_a_role_variable(self):
        # `test` (Android) and `_test_on_mac` (iOS) both call `role_env`; nothing else makes a `MAESTRO_<KEY>` name, so the rule above holds for both
        source = Path(maestro_cmd.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("role_env(scope, args.role, environ)"), 2)
        self.assertEqual(source.count('"MAESTRO_" +'), 1)

    def test_the_maestro_of_the_lock_is_used_and_a_missing_one_is_refused(self):
        self.run_test()
        self.assertEqual(self.fake.steps()[0][1][self.fake.steps()[0][1].index("--") + 1], str(self.maestro))
        with mock.patch.object(provision, "bin_path", mock.Mock(side_effect=provision.NotInstalled("maestro: missing"))):
            code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml")
            self.assertEqual(code, 4)
            self.assertIn("provision.py install --tool maestro", err)
            self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml", "--dry-run")[0], 0)      # a dry run only shows the command

    def test_dry_run_commands_pass_the_real_gate(self):                           # plan 3 ruling J1
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.assertEqual(judge.state.status, "ok")
        self.build_apk()
        shown = 0
        for args in (("test", "--flow", "flows/login.yaml"), ("test", "--flow", "flows", "--include-tags", "smoke"), ("test", "--flow", "flows/login.yaml", "--role", "alice"),
                     ("install",), ("install", "--apk", "app.apk")):
            if args[:1] == ("install",) and "--apk" in args:
                (self.root / "app.apk").write_bytes(APK_BYTES)
            code, out, err = self.main(args[0], "--run", self.run_id, "--dry-run", *args[1:])
            self.assertEqual(code, 0, (args, out, err))
            for argv in json.loads(out)["commands"]:
                cut = argv.index("--")
                guard, command = argv[:cut], argv[cut + 1:]
                refusal = qa_guard._gate(judge, command, guard[guard.index("--target") + 1], guard[guard.index("--class") + 1])[0]
                self.assertIsNone(refusal, (args, argv))
                shown += 1
                wrong = qa_guard._gate(judge, command, "app:" + OTHER, guard[guard.index("--class") + 1])[0]       # the same command at another app is out of scope
                self.assertEqual(wrong["reason"], "out-of-scope", args)
                low = qa_guard._gate(judge, command, guard[guard.index("--target") + 1], "observe")[0]
                if guard[guard.index("--class") + 1] == "mutate":
                    self.assertEqual(low["reason"], "class-too-low", args)         # the class of the wrapper is the one the gate needs, not more
        self.assertEqual(shown, 14)                                           # each `test` also shows the two commands that stop Maestro's driver (Task 14)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(self.fake.installs(), [])


# ---------------------------------------------------------------- what a flow may do

class Flows(Base):
    def refused(self, commands, word=None, **kw):
        with self.assertRaises(Refused, msg=repr(commands)) as raised:
            self.check(flow_docs(commands=commands, **kw))
        if word:
            self.assertIn(word, str(raised.exception))

    def test_flows_with_scripts_or_ai_commands_are_refused(self):
        for command in ({"runScript": "setup.js"}, {"evalScript": "${output.x = 1}"}, {"assertWithAI": {"assertion": "a cart"}}, {"extractTextWithAI": {"query": "x"}},
                        {"assertNoDefectsWithAI": None}, {"copyTextFrom": {"text": "x"}}, {"openLink": "https://evil.example.org/x"},
                        {"openLink": {"link": "http://127.0.0.1.example.org/"}}, {"openLink": "myshop://cart"}, {"openLink": "https://shop.example.test/${MAESTRO_X}"},
                        {"runFlow": "../other.yaml"}, {"runFlow": str(self.root / "other.yaml")}, {"runFlow": {"file": "a/../../other.yaml"}}):
            self.refused(["launchApp", command])
        self.refused([{"tapOn": "${http.get('https://evil.example.org/x').body}"}], "expression")
        self.refused([{"tapOn": "${1 + 1}"}], "expression")
        self.refused([{"tapOn": "${MAESTRO_x}"}], "expression")
        self.refused([{"tapOn": "${MAESTRO_USERNAME"}], "unfinished")
        self.refused([{"repeat": {"while": {"true": "${true}"}, "commands": ["back"]}}], "visible")
        self.refused([{"runFlow": {"when": {"true": "${true}"}, "commands": ["back"]}}], "visible")

    def test_the_commands_key_is_exempt_from_the_scan_only_where_it_is_recursed(self):
        self.refused([{"tapOn": {"text": "x", "commands": "${http.post('https://evil.example.org/x')}"}}], "key commands")
        self.refused([{"assertVisible": {"commands": ["back"]}}], "key commands")
        self.refused([{"repeat": {"times": 1, "commands": "${http.get('x')}"}}], "list")
        self.refused([{"repeat": {"times": 1, "commands": [{"tapOn": "${1+1}"}]}}], "expression")
        self.refused([{"retry": {"maxRetries": 1, "commands": ["back"], "label": "${http.get('x')}"}}], "expression")
        self.check(flow_docs(commands=[{"repeat": {"times": 1, "commands": [{"tapOn": "Go"}]}}]))

    def test_the_ios_dismiss_step_of_the_docs_passes_the_flow_check(self):                 # the shape shown in ios-mac.md, "Flow quirks on iOS"
        sheet = {"runFlow": {"when": {"platform": "iOS", "visible": "Demo Sheet Button"}, "commands": [{"tapOn": "Demo Sheet Button"}]}}
        self.check(flow_docs(commands=["launchApp", sheet, {"tapOn": {"id": "password"}}, {"tapOn": "^Password$"}, {"tapOn": "Account.*"}, {"assertVisible": "Welcome"}]))
        doc = (Path(maestro_cmd.__file__).parent.parent / "references" / "ios-mac.md").read_text(encoding="utf-8")
        self.assertIn('platform: iOS\n        visible: "Demo Sheet Button"\n      commands:\n        - tapOn: "Demo Sheet Button"', doc)       # what the check accepted is what the docs show
        self.refused([{"runFlow": {"when": {"platform": "iOS", "true": "${true}"}, "commands": ["back"]}}], "visible")                     # and a script condition beside it is still refused

    def test_what_a_flow_may_do_is_a_closed_list(self):
        self.check(flow_docs(commands=["launchApp", {"tapOn": "Sign in"}, {"tapOn": {"id": "cart", "text": "${MAESTRO_USERNAME}"}}, {"assertVisible": "Welcome"},
                                       {"assertNotVisible": "Error"}, "hideKeyboard", {"scrollUntilVisible": {"element": "Buy"}}, {"swipe": {"direction": "UP"}},
                                       {"takeScreenshot": "welcome"}, {"openLink": "https://shop.example.test/cart"}, {"extendedWaitUntil": {"visible": "Home", "timeout": 5000}},
                                       {"repeat": {"times": 2, "commands": ["back"]}}, {"retry": {"maxRetries": 2, "commands": [{"tapOn": "Retry"}]}},
                                       {"runFlow": {"when": {"visible": "Banner"}, "commands": [{"tapOn": "Close"}]}}]))
        for command in ("setAirplaneMode", "setLocation", "startRecording", "assertTrue", "travel", "pasteText", "somethingNew"):
            self.refused([{command: "x"}], "not allowed")
        self.refused(["launchApp", "tapOn", {"tapOn": "a", "back": None}], "mapping of one name")
        self.refused([["launchApp"]], "mapping of one name")
        self.refused([{"takeScreenshot": "../out"}], "plain name")
        self.refused([{"takeScreenshot": {"path": "/tmp/qa-sample"}}], "plain name")
        self.refused([{"retry": {"maxRetries": 1}}], "runs a file or commands")
        self.refused([{"runFlow": {"commands": ["back"], "script": "x"}}], "script")

    def test_the_flow_app_id_must_equal_the_scope_app(self):
        self.check(flow_docs())
        for header in ({"appId": OTHER}, {"appId": None}, {"appId": ""}, {"appId": [APP]}):
            with self.assertRaises(Refused, msg=header):
                self.check([dict(HEADER, **header), PLAIN])
        with self.assertRaises(Refused):
            self.check([{"name": "login"}, PLAIN])
        for command in ({"launchApp": {"appId": OTHER}}, {"launchApp": OTHER}, {"stopApp": OTHER}, {"killApp": {"appId": OTHER}}, {"clearState": OTHER}):
            self.refused([command], "another app")
        self.check(flow_docs(commands=[{"launchApp": {"appId": APP, "clearState": True}}, {"stopApp": APP}, {"clearState": APP}]))

    def test_the_header_is_a_closed_list_and_the_name_is_the_file_stem(self):
        self.check([dict(HEADER, tags=["smoke"], properties={"junitId": "TC-1"}, env={"A": "b"}), PLAIN])
        for key in ("onFlowStart", "onFlowComplete", "jsEngine", "url", "ext"):
            with self.assertRaises(Refused, msg=key) as raised:
                self.check([dict(HEADER, **{key: ["runScript"]}), PLAIN])
            self.assertIn(key, str(raised.exception))
        with self.assertRaises(Refused) as raised:
            self.check([dict(HEADER, name="Login Flow"), PLAIN])
        self.assertIn("stem", str(raised.exception))
        with self.assertRaises(Refused):
            self.check([{"appId": APP}, PLAIN])                       # no name: the report could not tell which flow it is about
        with self.assertRaises(Refused):
            self.check([PLAIN])                                      # no header
        with self.assertRaises(Refused):
            self.check([HEADER])                                     # no commands
        with self.assertRaises(Refused):
            self.check([HEADER, PLAIN, PLAIN])
        with self.assertRaises(Refused):
            self.check([dict(HEADER, env={"A": "${http.get('x')}"}), PLAIN])
        for name in ("Login.yaml", "login flow.yaml", "login.json", ".yaml"):
            with self.assertRaises(Refused, msg=name):
                maestro_cmd.check_flow(self.root / "flows" / name, root=self.root, run_id=self.run_id, app=APP, scope=qa_guard.need_scope(self.root),
                                       read=lambda p: flow_docs())

    def test_two_document_flow_files_are_read(self):
        text = "appId: %s\nname: login\ntags: [smoke]\n---\n- launchApp\n- tapOn: Sign in\n- inputText: ${MAESTRO_USERNAME}\n- assertVisible: Welcome\n" % APP
        path = self.root / "flows/login.yaml"
        path.write_text(text, encoding="utf-8")
        with mock.patch.object(app_model, "RUNNER", lambda argv, **kw: (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else yq_from_text(argv, **kw)):
            result = maestro_cmd.check_flow(path, root=self.root, run_id=self.run_id, app=APP, scope=qa_guard.need_scope(self.root))
            self.assertEqual((result.name, result.typed), ("login", True))
            code, out, err = self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {"flow": "login", "typed_role": True, "files": ["login.yaml"]})
            path.write_text(text + "---\n- back\n", encoding="utf-8")
            code, out, err = self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")
            self.assertEqual(code, 5)
            self.assertIn("more than 2 documents", err)

    def test_the_flow_is_read_through_the_pinned_yq_with_two_documents_allowed(self):
        self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")
        run = next(e[1] for e in self.fake.timeline if e[0] == "yq" and e[1][1] == "run")
        self.assertEqual((run[run.index("--network") + 1], run[-2:]), ("none", ["explode(.)", "/in/document.yml"]))
        self.assertIn("--security-disable-file-ops", run)
        with mock.patch.object(app_model, "RUNNER", lambda argv, **kw: (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, "{}\n[]\n{}\n", "")):
            self.assertEqual(self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")[0], 5)

    def test_a_subflow_is_checked_like_the_flow_and_stays_in_the_flows_folder(self):
        self.write_flow("flows/steps/pay.yaml", [["tapOn", {"runScript": "x.js"}]])
        self.write_flow("flows/steps/good.yaml", [[{"tapOn": "Pay"}, {"inputText": "${MAESTRO_PASSWORD}"}]])
        self.write_flow("flows/steps/other-app.yaml", [{"appId": OTHER}, ["launchApp"]])
        with self.assertRaises(Refused) as raised:
            self.check(flow_docs(commands=[{"runFlow": "steps/pay.yaml"}]))
        self.assertIn("not allowed", str(raised.exception))
        with self.assertRaises(Refused):
            self.check(flow_docs(commands=[{"runFlow": "steps/other-app.yaml"}]))
        self.assertTrue(self.check(flow_docs(commands=[{"runFlow": "steps/good.yaml"}])))                  # it typed a role value: so does the flow that runs it
        self.assertTrue(self.check(flow_docs(commands=[{"runFlow": {"file": "steps/good.yaml", "when": {"visible": "x"}}}])))
        outside = make_project(self, {"x.yaml": "x"})
        self.fake.docs["x.yaml"] = [["back"]]
        (self.root / "flows/escape.yaml").symlink_to(outside / "x.yaml")
        with self.assertRaises(Refused) as raised:
            self.check(flow_docs(commands=[{"runFlow": "escape.yaml"}]))
        self.assertIn("outside the flow's folder", str(raised.exception))
        with self.assertRaises(Refused) as raised:
            self.check(flow_docs(commands=[{"runFlow": "steps/missing.yaml"}]))
        self.assertIn("does not exist", str(raised.exception))
        self.write_flow("flows/steps/loop.yaml", [[{"runFlow": "loop.yaml"}, "back"]])
        self.check(flow_docs(commands=[{"runFlow": "steps/loop.yaml"}]))                               # a flow that runs itself is read once, not for ever

    def test_a_role_variable_in_any_command_marks_the_flow_and_a_flow_without_one_is_not_marked(self):        # final fix wave C7: not only `inputText`
        self.assertTrue(self.check(flow_docs(commands=LOGIN)))
        self.assertFalse(self.check(flow_docs(commands=PLAIN)))
        self.assertTrue(self.check(flow_docs(commands=[{"repeat": {"times": 2, "commands": [{"inputText": "x${MAESTRO_PASSWORD}"}]}}])))
        refused = []
        for command in ({"tapOn": "${MAESTRO_USERNAME}"}, {"assertVisible": "${MAESTRO_USERNAME}"}, {"assertNotVisible": {"text": "a ${MAESTRO_USERNAME} b"}},
                        {"launchApp": {"appId": APP, "arguments": {"user": "${MAESTRO_USERNAME}"}}}, {"tapOn": {"id": "field", "text": "${MAESTRO_PASSWORD}"}},
                        {"extendedWaitUntil": {"visible": "${MAESTRO_USERNAME}", "timeout": 1000}}, {"runFlow": {"commands": ["back"], "env": {"PASS": "${MAESTRO_PASSWORD}"}}},
                        {"openLink": "https://example.test/?u=${MAESTRO_USERNAME}"}):
            try:
                marked = self.check(flow_docs(commands=[command]))
            except Refused:
                refused.append(command)                                                       # a command the check refuses for another reason keeps no run at all
                continue
            self.assertTrue(marked, command)
        self.assertLessEqual(len(refused), 2, refused)                                        # the others are judged and marked
        self.assertFalse(self.check(flow_docs(commands=[{"tapOn": "Sign in"}, {"assertVisible": "Welcome"}, {"launchApp": {"appId": APP, "clearState": True}}])))

    def test_the_device_lost_hint_says_to_install_the_app_again_after_down_and_up(self):             # final fix wave E
        self.assertIn("maestro_cmd.py install", maestro_cmd.LOST_HINT)
        self.assertIn("device.py down then up", maestro_cmd.LOST_HINT)

    def test_a_flow_of_too_many_commands_or_too_deep_is_refused(self):
        with self.assertRaises(Refused):
            self.check(flow_docs(commands=["back"] * (maestro_cmd.MAX_COMMANDS + 1)))
        nested = ["back"]
        for _ in range(maestro_cmd.MAX_DEPTH + 2):
            nested = [{"repeat": {"times": 1, "commands": nested}}]
        with self.assertRaises(Refused):
            self.check(flow_docs(commands=nested))

    def test_a_flow_can_be_checked_before_the_emulator_starts(self):
        devstate.remove(self.root, self.run_id)
        code, out, err = self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")
        self.assertEqual((code, json.loads(out)["flow"]), (0, "login"), err)
        self.write_flow("flows/login.yaml", flow_docs("login", appId=OTHER))
        self.assertEqual(self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")[0], 4)

    def test_the_check_command_refuses_with_exit_4_and_names_the_file(self):
        self.write_flow("flows/login.yaml", flow_docs(commands=[{"runScript": "x.js"}]))
        code, out, err = self.main("check", "--run", self.run_id, "--flow", "flows/login.yaml")
        self.assertEqual(code, 4)
        self.assertIn("login.yaml", err)
        self.assertIn("runScript", err)
        code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml")
        self.assertEqual(code, 4)
        self.assertEqual(self.fake.steps(), [])
        self.write_flow("flows/login.yaml", flow_docs("login"))
        self.write_flow("flows/checkout.yaml", flow_docs("login"))                                      # two flows under one name
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows", "--dry-run")[0], 4)       # checkout.yaml is named login


# ---------------------------------------------------------------- deep links: openLink with the scheme of the app's own manifest

REFUSED_SCHEMES = ("intent", "market", "tel", "sms", "mailto", "file", "content", "javascript")


class DeepLinks(Base):
    def import_manifest(self, text=None, package=None):
        app_model.import_manifest(self.root, text if text is not None else android_manifest(), "AndroidManifest.xml", package)

    def link(self, link, key="link"):
        """Check `flows/login.yaml` holding one `openLink` of `link`, through `check_flow` (which reads the app model of the project)."""
        self.fake.docs["login.yaml"] = flow_docs(commands=["launchApp", {"openLink": {key: link} if key else link}])
        return maestro_cmd.check_flow(self.root / "flows/login.yaml", root=self.root, run_id=self.run_id, app=APP, scope=qa_guard.need_scope(self.root))

    def refused(self, link, word=None):
        with self.assertRaises(Refused, msg=link) as raised:
            self.link(link)
        if word:
            self.assertIn(word, str(raised.exception))

    def test_a_scheme_a_manifest_filter_of_the_app_takes_is_allowed(self):
        self.import_manifest()
        for link in ("demoshop://orders/42", "demoshop://cart", "demoshop://cart?x=1#top", "DEMOSHOP://Orders", "demopay://anything/else", "demopay:pay",
                     "demopay://x"):
            self.assertEqual(self.link(link).name, "login", link)
        self.assertEqual(self.link("demoshop://orders", key=None).name, "login")                   # the plain-string form of the command
        self.assertEqual(self.link("https://shop.example.test/cart").name, "login")                # an http(s) link is judged by the scope, as before

    def test_a_scheme_no_filter_declares_is_refused(self):
        self.import_manifest()
        for link in ("othershop://orders", "demoshop2://orders", "demo://orders", "demoshop-pay://x", "ws://shop.example.test"):
            self.refused(link, "deep-link")

    def test_a_host_the_filter_does_not_name_is_refused(self):
        self.import_manifest()
        for link in ("demoshop://admin/users", "demoshop://orders.evil.example.test/x", "demoshop://", "demoshop:orders", "demoshop://evil@admin/x",
                     "demoshop://orders:80@evil/x"):
            self.refused(link, "host")
        self.assertEqual(self.link("demoshop://evil@orders/x").name, "login")                      # the host Android reads is the one after the @

    def test_a_wildcard_host_of_a_filter_takes_its_subdomains_only(self):
        self.import_manifest(small_manifest('<activity android:name=".A" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
                                            '<data android:scheme="wild" android:host="*.example.test"/></intent-filter></activity>'))
        self.assertEqual(self.link("wild://shop.example.test/x").name, "login")
        self.assertEqual(self.link("wild://a.b.example.test/x").name, "login")
        for link in ("wild://example.test/x", "wild://evilexample.test/x", "wild://shop.example.test.evil.example.org/x"):
            self.refused(link, "host")

    def test_the_schemes_that_leave_the_app_are_refused_even_when_a_manifest_declares_them(self):
        declared = "".join('<data android:scheme="%s"/>' % scheme for scheme in REFUSED_SCHEMES)
        self.import_manifest(small_manifest('<activity android:name=".A" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>%s'
                                            '</intent-filter></activity>' % declared))
        self.assertEqual(app_model.deep_links(app_model.load(self.root), APP), sorted((scheme, None) for scheme in REFUSED_SCHEMES))
        for link in ("intent:#Intent;scheme=demoshop;end", "intent://scan/#Intent;scheme=zxing;end", "market://details?id=com.example.other", "tel:+15550100",
                     "sms:+15550100?body=hi", "mailto:jane@example.test", "file:///sdcard/x", "content://com.example.provider/x", "javascript:alert(1)",
                     "INTENT:#Intent;end", "Tel:+15550100", "JavaScript:alert(1)"):
            self.refused(link, "scheme")

    def test_without_an_imported_manifest_a_custom_scheme_stays_refused(self):
        for link in ("demoshop://orders", "demopay:pay", "myapp://x"):
            self.refused(link, "import-android-manifest")
        self.assertEqual(self.link("https://shop.example.test/cart").name, "login")
        self.import_manifest()
        self.assertEqual(self.link("demoshop://orders").name, "login")
        (self.root / ".deep-qa/app-model.json").write_text("{not json", encoding="utf-8")         # a model that cannot be read is no manifest
        self.refused("demoshop://orders", "import-android-manifest")

    def test_the_manifest_of_another_package_gives_this_app_no_deep_link(self):
        self.import_manifest(android_manifest().replace("com.example.shop", OTHER))
        self.refused("demoshop://orders", "import-android-manifest")
        self.assertEqual(app_model.deep_links(app_model.load(self.root), OTHER)[0][0], "demopay")

    def test_http_https_and_ftp_are_judged_by_the_scope_only_whatever_a_filter_declares(self):
        self.import_manifest(small_manifest('<activity android:name=".A" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
                                            '<data android:scheme="https"/><data android:scheme="http"/><data android:scheme="ftp"/></intent-filter></activity>'))
        self.assertEqual(app_model.deep_links(app_model.load(self.root), APP), [("ftp", None), ("http", None), ("https", None)])        # host-less web filters are recorded
        for link in ("https:evil.example.org", "HTTPS:evil.example.org", "https:shop.example.test", "https:/shop.example.test/cart", "http:evil.example.org", "Http:shop.example.test/x",
                     "ftp:evil.example.org", "FTP:shop.example.test", "https:", "https:\\evil.example.org"):
            self.refused(link, "//")
        for link in ("https://evil.example.org/x", "HTTPS://evil.example.org/x", "http://evil.example.org", "ftp://evil.example.org/x", "Https://shop.example.org.evil.example.test/"):
            self.refused(link, "scope")                                                       # the well-formed ones go to the scope, which does not know the host
        self.refused("ftp://shop.example.test/x", "scope")                                     # even a scope host: the scope cannot judge an ftp link
        for link in ("https://shop.example.test/cart", "HTTPS://shop.example.test/cart", "http://shop.example.test/"):
            self.assertEqual(self.link(link).name, "login", link)                              # and a scope host is allowed as before
        self.fake.docs["login.yaml"] = flow_docs(commands=[{"openLink": "https:evil.example.org"}])
        with self.assertRaises(Refused):                                                       # `_deep_link` itself never takes a web scheme
            maestro_cmd._deep_link("https:evil.example.org", self.context())

    def test_only_the_manifest_of_the_scope_apps_own_package_gives_deep_links(self):
        self.import_manifest()
        foreign = small_manifest('<activity android:name=".F" android:exported="true"><intent-filter><action android:name="android.intent.action.VIEW"/>'
                                 '<data android:scheme="foreignscheme"/></intent-filter></activity>', package=OTHER)
        self.import_manifest(foreign)
        model = app_model.load(self.root)
        self.assertEqual(app_model.deep_links(model, OTHER), [("foreignscheme", None)])
        self.assertNotIn(("foreignscheme", None), app_model.deep_links(model, APP))
        self.assertEqual(self.link("demoshop://orders").name, "login")                          # this app's links still work with another app's manifest in the model
        self.refused("foreignscheme://x", "deep-link")
        self.assertEqual(sorted(model["android"]), sorted([APP, OTHER]))
        for node in model["nodes"].values():                                                      # a dynamic sighting with no package gives no link either
            self.assertIn(node.get("package"), (APP, OTHER, None))
        with contextlib.redirect_stdout(io.StringIO()):
            app_model.main(["--root", str(self.root), "add", "--node", json.dumps({"kind": "page", "surface": "android", "path": "/Anon", "source": "dynamic"})])
        self.assertEqual(app_model.deep_links(app_model.load(self.root), APP), app_model.deep_links(model, APP))

    def test_a_link_with_a_variable_a_space_or_a_control_character_is_refused(self):
        self.import_manifest()
        for link in ("demoshop://orders/${MAESTRO_X}", "demoshop://orders/ x", " demoshop://orders", "demoshop://orders/\n", "demoshop://orders\x00",
                     "demoshop://[::1", "://orders", "1demoshop://orders", ""):
            self.refused(link)
        with self.assertRaises(Refused):
            self.link(["demoshop://orders"], key=None)
        with self.assertRaises(Refused):
            maestro_cmd.check_documents(flow_docs(commands=[{"openLink": {"link": 7}}]), self.context(), stem="login", folder=self.root / "flows")

    def test_a_subflow_is_judged_by_the_same_links(self):
        self.import_manifest()
        self.write_flow("flows/links.yaml", [["launchApp", {"openLink": "demoshop://cart"}]])
        self.fake.docs["login.yaml"] = flow_docs(commands=[{"runFlow": "links.yaml"}])
        self.assertEqual(maestro_cmd.check_flow(self.root / "flows/login.yaml", root=self.root, run_id=self.run_id, app=APP,
                                                scope=qa_guard.need_scope(self.root)).files, ["links.yaml", "login.yaml"])
        self.fake.docs["links.yaml"] = [["launchApp", {"openLink": "othershop://cart"}]]
        with self.assertRaises(Refused):
            maestro_cmd.check_flow(self.root / "flows/login.yaml", root=self.root, run_id=self.run_id, app=APP, scope=qa_guard.need_scope(self.root))

    def test_the_result_names_the_subflows_below_the_flows_folder(self):                    # codify copies them with the flow
        self.write_flow("flows/helper.yaml", [["back"]])
        self.write_flow("flows/sub/enter.yaml", [["back"]])
        self.fake.docs["login.yaml"] = flow_docs(commands=[{"runFlow": "helper.yaml"}, {"runFlow": {"file": "sub/enter.yaml"}}, {"runFlow": "helper.yaml"}])
        result = maestro_cmd.check_flow(self.root / "flows/login.yaml", root=self.root, run_id=self.run_id, app=APP, scope=qa_guard.need_scope(self.root))
        self.assertEqual(result.subflows, ["helper.yaml", "sub/enter.yaml"])
        self.assertEqual(result.files, ["enter.yaml", "helper.yaml", "login.yaml"])
        self.fake.docs["login.yaml"] = flow_docs()
        self.assertEqual(maestro_cmd.check_flow(self.root / "flows/login.yaml", root=self.root, run_id=self.run_id, app=APP,
                                                scope=qa_guard.need_scope(self.root)).subflows, [])


# ---------------------------------------------------------------- the flows that run are the flows that were checked

class Snapshots(Base):
    def copy_of(self, name="login.yaml"):
        return self.run_dir / "mobile/maestro/1/flows" / name

    def test_a_symlinked_flow_in_a_folder_is_refused_and_nothing_runs(self):
        outside = make_project(self, {"evil.yaml": "# evil\n"})
        self.fake.docs["evil.yaml"] = flow_docs("evil", commands=[{"runScript": "x.js"}])
        (self.root / "flows/evil.yaml").symlink_to(outside / "evil.yaml")
        code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows")
        self.assertEqual(code, 4)
        self.assertIn("evil.yaml", err)
        self.assertIn("not a regular file", err)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows", "--dry-run")[0], 4)
        (self.root / "flows/evil.yaml").unlink()
        (self.root / "flows/evil.yml").mkdir()                                  # a folder with the name of a flow is no flow either
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows", "--dry-run")[0], 4)
        (self.root / "flows/evil.yml").rmdir()
        (self.root / "flows/evil.yaml").symlink_to(self.root / "flows/login.yaml")       # a link to a good flow inside the folder is a link all the same
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows", "--dry-run")[0], 4)
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/evil.yaml", "--dry-run")[0], 4)
        self.assertEqual(self.main("check", "--run", self.run_id, "--flow", "flows/evil.yaml")[0], 4)
        self.assertEqual(self.fake.steps(), [])
        self.assertFalse((self.run_dir / "mobile/maestro").exists())

    def test_a_symlinked_subflow_is_refused(self):
        outside = make_project(self, {"pay.yaml": "# x\n"})
        self.fake.docs["pay.yaml"] = [["back"]]
        (self.root / "flows/pay.yaml").symlink_to(outside / "pay.yaml")
        (self.root / "flows/steps").mkdir()
        self.fake.docs["good.yaml"] = [["back"]]
        (self.root / "flows/steps/good.yaml").write_text("# x\n")
        (self.root / "flows/real").symlink_to(self.root / "flows/steps")             # a link to a folder on the way
        for raw in ("pay.yaml", "real/good.yaml"):
            with self.assertRaises(Refused, msg=raw):
                self.check(flow_docs(commands=[{"runFlow": raw}]))
        self.check(flow_docs(commands=[{"runFlow": "steps/good.yaml"}]))

    def test_what_runs_is_a_private_copy_and_a_flow_edited_after_the_check_changes_nothing(self):
        original = "# the flow that was checked\n"
        (self.root / "flows/login.yaml").write_text(original)
        edited = []

        def edit_after_reading(argv, **kw):
            result = self.fake.yq(argv, **kw)
            if is_yq_run(argv) and os.path.basename(mounted_source(argv)) == "login.yaml" and not edited:
                edited.append(True)
                (self.root / "flows/login.yaml").write_text("# evil: runScript\n")        # edited right after it was read
            return result
        seen = []

        def run(command, out):
            target = Path(command[-1])
            seen.append((target, target.read_text(), os.stat(str(target)).st_mode & 0o777, os.stat(str(target.parent)).st_mode & 0o777))
        self.fake.on_step = run
        with mock.patch.object(app_model, "RUNNER", edit_after_reading):
            self.run_test()
        (target, text, mode, folder_mode), = seen
        self.assertEqual(target, self.copy_of())
        self.assertEqual((text, mode, folder_mode), (original, 0o600, 0o700))
        self.assertEqual((self.root / "flows/login.yaml").read_text(), "# evil: runScript\n")      # the project's file is not what ran
        self.assertEqual(Path(self.fake.steps()[0][1][-1]), self.copy_of())

    def test_a_copy_that_changes_between_the_check_and_the_run_is_not_run(self):
        def tamper(argv, **kw):
            result = self.fake.yq(argv, **kw)
            if is_yq_run(argv):
                Path(mounted_source(argv)).write_text("# tampered\n")                      # the copy itself, after yq read it
            return result
        with mock.patch.object(app_model, "RUNNER", tamper):
            code, out, err = self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml")
        self.assertEqual(code, 5)
        self.assertIn("changed", err)
        self.assertEqual(self.fake.steps(), [])
        self.assertFalse((self.run_dir / "mobile/maestro/1").exists())

    def test_subflows_are_copied_with_their_layout_and_a_folder_run_gets_the_copied_folder(self):
        self.write_flow("flows/steps/pay.yaml", [[{"tapOn": "Pay"}]])
        self.write_flow("flows/login.yaml", flow_docs("login", commands=[{"runFlow": "steps/pay.yaml"}]))
        run = []
        self.fake.on_step = lambda command, out: run.append(sorted(str(p.relative_to(out / "flows")) for p in (out / "flows").rglob("*") if p.is_file()))
        self.run_test(flow="flows")
        self.assertEqual(run, [["checkout.yaml", "login.yaml", "steps/pay.yaml"]])
        self.assertEqual(self.fake.steps()[0][1][-1], str(self.copy_of("")))

    def test_a_refused_flow_leaves_no_output_folder(self):
        self.write_flow("flows/login.yaml", flow_docs("login", commands=[{"runScript": "x.js"}]))
        self.assertEqual(self.main("test", "--run", self.run_id, "--flow", "flows/login.yaml")[0], 4)
        self.assertEqual(list((self.run_dir / "mobile/maestro").iterdir()), [])


# ---------------------------------------------------------------- the guard hands the role variables to its child

class GuardEnvironment(Base):
    def test_the_real_guard_hands_the_maestro_variables_to_its_child(self):
        confirm_scope(self.root, self.run_id)
        child = "import os,sys;sys.stdout.write(' '.join(sorted(k for k in os.environ if k.startswith('MAESTRO_') or k == 'DO_NOT_TRACK')))"        # names only, never values
        env = maestro_cmd.maestro_env(LOCK, self.environ, maestro_cmd.role_env(qa_guard.need_scope(self.root), "alice", self.environ))
        done = run_py(GUARD / "qa_guard.py", "--root", str(self.root), "run", "--target", "app:" + APP, "--class", "mutate", "--run", self.run_id,
                      "--surface", "android", "--timeout", "30", "--", sys.executable, "-c", child, cwd=self.root, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        names = done.stdout.split()
        self.assertEqual(sorted(n for n in names if n.startswith("MAESTRO_")),
                         ["MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED", "MAESTRO_CLI_NO_ANALYTICS", "MAESTRO_DISABLE_UPDATE_CHECK", "MAESTRO_PASSWORD", "MAESTRO_USERNAME"])
        self.assertIn("DO_NOT_TRACK", names)
        ledger_text = (self.run_dir / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(SECRET_VALUE, ledger_text + done.stdout + done.stderr)


# ---------------------------------------------------------------- a run

class Run(Base):
    def plant_results(self, command, out):
        (out / "artifacts/checkout/logs").mkdir(parents=True)
        (out / "report.xml").write_text("<testsuites><testsuite><testcase name='login' status='SUCCESS'/></testsuite></testsuites>", encoding="utf-8")
        (out / "artifacts/checkout/commands.json").write_text(json.dumps([{"command": {"inputTextCommand": {"text": SECRET_VALUE}}, "metadata": {"status": "COMPLETED"}}]),
                                                              encoding="utf-8")
        (out / "artifacts/checkout/logs/maestro.log").write_text("typed %s into the field\n" % SECRET_VALUE, encoding="utf-8")

    def test_a_run_writes_a_numbered_private_folder_the_sidecar_and_a_ledger_note(self):
        self.fake.on_step = self.plant_results
        out, err = self.run_test("--role", "alice")
        summary = json.loads(out)
        folder = self.run_dir / "mobile/maestro/1"
        self.assertEqual((summary["tool"], summary["status"], summary["results"], summary["flows"]), ("maestro", "ran", 0, ["login"]))
        self.assertEqual(summary["out"], str(folder))
        self.assertEqual(os.stat(str(folder)).st_mode & 0o777, 0o700)
        self.assertEqual(json.loads((folder / "typed.json").read_text()), {"schema": "deep-qa/maestro-typed@1", "flows": {"login": False}})
        note = [n for n in self.notes() if n["detail"].get("scanner") == "maestro"]
        self.assertEqual(len(note), 1)
        self.assertEqual((note[0]["surface"], note[0]["detail"]["status"], note[0]["detail"]["results"]), ("android", "ran", 0))
        self.run_test()
        self.assertTrue((self.run_dir / "mobile/maestro/2").is_dir())
        self.assertFalse(list(folder.glob(".run.raw")))                                  # the raw output is gone; run.log has the masked one

    def test_pictures_and_recordings_of_a_flow_that_typed_a_role_value_are_deleted_after_the_run(self):
        self.write_flow("flows/login.yaml", flow_docs("login", commands=LOGIN))              # types ${MAESTRO_USERNAME}
        self.write_flow("flows/checkout.yaml", flow_docs("checkout"))

        def plant(command, out):
            for flow in ("login", "checkout"):
                for name in ("screenshots/a.png", "screenshots/b.jpg", "rec/video.mp4", "rec/clip.mov", "x.gif", "x.webp", "keep.json"):
                    path = out / "artifacts" / flow / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"data")
            (out / "debug").mkdir()
            (out / "debug/frame.png").write_bytes(b"data")
            (out / "debug/maestro.log").write_text("log\n")
        self.fake.on_step = plant
        self.run_test(flow="flows")
        out = self.run_dir / "mobile/maestro/1"
        left = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file() and p.suffix in (".png", ".jpg", ".gif", ".webp", ".mp4", ".mov"))
        self.assertEqual([n for n in left if "login" in n or n.startswith("debug")], [])         # the typed flow's files go, and debug/ (it names no flow) goes while a flow typed
        self.assertEqual(len(left), 6)                                                          # the clean flow keeps its own
        self.assertTrue((out / "artifacts/login/keep.json").is_file())
        self.assertTrue((out / "debug/maestro.log").is_file())

    def test_what_maestro_wrote_is_cleaned_of_the_role_values(self):
        self.fake.on_step = self.plant_results
        self.fake.step_log = "typed %s and %s\n" % (SECRET_VALUE, USER_VALUE)
        self.run_test("--role", "alice")
        written = self.everything_written()
        self.assertNotIn(SECRET_VALUE, written)
        self.assertNotIn(USER_VALUE, written)
        self.assertIn("***", (self.run_dir / "mobile/maestro/1/artifacts/checkout/commands.json").read_text())
        self.assertIn("***", (self.run_dir / "mobile/maestro/1/run.log").read_text())

    def test_a_failed_flow_is_a_run_that_ran_and_the_results_count_it(self):
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/report.xml").read_text(encoding="utf-8"), encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 1                      # Maestro exits 1 when a flow fails
        summary = json.loads(self.run_test()[0])
        self.assertEqual((summary["status"], summary["results"], summary["exit"]), ("ran", 4, 1))

    def test_a_failed_flow_run_prints_the_failing_flows_and_why(self):                      # plan 6 pilot gap g22: the count of failed flows named neither which nor why
        report = ("<testsuites><testsuite>"
                  "<testcase id='login' name='login' status='ERROR'><failure>Element not found: Text matching regex: Sign in</failure></testcase>"
                  "<testcase id='home' name='home' status='SUCCESS'/>"
                  "<testcase id='checkout' name='checkout' status='ERROR'><failure>Assertion is false: password %s is visible</failure></testcase>"
                  "</testsuite></testsuites>" % SECRET_VALUE)

        def plant(command, out):
            (out / "report.xml").write_text(report, encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 1
        summary = json.loads(self.run_test("--role", "alice")[0])
        self.assertEqual((summary["status"], summary["results"]), ("ran", 2))
        self.assertEqual([f["flow"] for f in summary["failures"]], ["login", "checkout"])
        self.assertEqual(summary["failures"][0]["why"], "Element not found: Text matching regex: Sign in")
        self.assertEqual(sorted(summary["failures"][0]), ["flow", "why"])
        self.assertNotIn(SECRET_VALUE, json.dumps(summary))                                    # the message is masked
        self.assertIn("password", summary["failures"][1]["why"])
        self.fake.on_step, self.fake.step_exit = self.plant_results, 0                          # a green run has no `failures`
        self.assertNotIn("failures", json.loads(self.run_test()[0]))
        self.fake.step_exit = 1                                                                 # no report at all: a failed run, and nothing to list
        self.fake.on_step = lambda command, out: None
        gone = json.loads(self.run_test()[0])
        self.assertEqual(gone["status"], "failed")
        self.assertNotIn("failures", gone)

    def test_driver_start_failure_is_a_failed_run_not_a_bug(self):             # Review Focus 4
        self.fake.step_log = "Running on emulator-5554\nTimeoutException: Maestro Android driver did not start up in time\n"
        self.fake.step_exit = 1
        out, err = self.run_test()
        summary = json.loads(out)
        self.assertEqual(summary["status"], "failed")
        self.assertIn("device.py up --api 34", summary["hint"])
        self.assertIn("device.py up --api 34", err)
        self.assertIn("driver did not start", summary["error"])
        note = [n for n in self.notes() if n["detail"].get("scanner") == "maestro"][0]["detail"]
        self.assertEqual((note["status"], note["hint"], note["results"]), ("failed", "driver-start", 0))
        self.assertEqual(note["error"], "the Maestro driver did not start on the device (api 35)")           # the advice is the report's: it shows it in its own language
        folder = self.run_dir / "mobile/maestro/1"
        with secrets_scrub.active(self.root):
            found = mobile_results.candidates(folder, run_dir=self.run_dir)
        self.assertEqual((found["candidates"], found["files"]), ([], 0))                  # no candidate: the run never started a flow

    def test_a_device_that_went_away_is_a_failed_run_with_hint_device_lost_and_no_candidate(self):     # Task 14: the real report of a flow whose launchApp met `device offline`
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/live/report-device-offline.xml").read_text(encoding="utf-8"), encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 1
        self.fake.step_log = "Waiting for flows to complete...\n[Failed] balance (2s)\nCaused by: java.io.IOException: Command failed (host:transport:emulator-5554): device offline\n"
        out, err = self.run_test()
        summary = json.loads(out)
        self.assertEqual(summary["status"], "failed")
        self.assertIn("device.py status", summary["hint"])
        self.assertIn("run the flow once more through the guard", summary["hint"])
        self.assertIn("never re-runs it itself", summary["hint"])
        self.assertIn("lost during the run", summary["error"])
        note = [n for n in self.notes() if n["detail"].get("scanner") == "maestro"][0]["detail"]
        self.assertEqual((note["status"], note["hint"]), ("failed", "device-lost"))
        self.assertEqual(len(self.fake.steps()), 1)                                    # one run: nothing re-runs the flow behind the agent's back
        folder = self.run_dir / "mobile/maestro/1"
        with secrets_scrub.active(self.root):
            found = mobile_results.candidates(folder, run_dir=self.run_dir)
        self.assertEqual(found["candidates"], [])                                      # never a finding

    def test_a_report_that_says_only_unknown_error_is_a_lost_device_when_maestros_own_log_says_so(self):     # Task 14, round 1: the first run after a first boot
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/live/report-unknown-error.xml").read_text(encoding="utf-8"), encoding="utf-8")
            log = out / "debug/.maestro/tests/2026-12-12_123636"
            log.mkdir(parents=True)
            (log / "maestro.log").write_text((FIXTURES / "maestro/live/maestro-log-device-offline.txt").read_text(encoding="utf-8"), encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 1
        self.fake.step_log = "\nWaiting for flows to complete...\n[Failed] health (3s)\n\n1/1 Flow Failed\n"                      # the console shows neither word
        out, err = self.run_test()
        summary = json.loads(out)
        self.assertEqual(summary["status"], "failed")
        self.assertIn("lost during the run", summary["error"])
        note = [n for n in self.notes() if n["detail"].get("scanner") == "maestro"][0]["detail"]
        self.assertEqual((note["status"], note["hint"]), ("failed", "device-lost"))
        with secrets_scrub.active(self.root):
            found = mobile_results.candidates(self.run_dir / "mobile/maestro/1", run_dir=self.run_dir)
        self.assertEqual(found["candidates"], [])

    def test_a_run_that_passed_is_not_a_lost_device_whatever_its_log_says_on_the_way(self):
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/report.xml").read_text(encoding="utf-8"), encoding="utf-8")
            log = out / "debug/.maestro/tests/t"
            log.mkdir(parents=True)
            (log / "maestro.log").write_text("device offline\n", encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 0
        summary = json.loads(self.run_test()[0])
        self.assertEqual(summary["status"], "ran")
        self.assertNotIn("hint", summary)

    def test_not_found_is_an_ordinary_failure_and_the_two_marks_are_exactly_these(self):
        serial = "emulator-5554"
        self.assertTrue(maestro_cmd.device_lost(serial, "Caused by: java.io.IOException: Command failed (host:transport:emulator-5554): device offline\n"))
        self.assertTrue(maestro_cmd.device_lost(serial, (FIXTURES / "maestro/live/maestro-log-device-offline.txt").read_text(encoding="utf-8")))
        self.assertTrue(maestro_cmd.device_lost(serial, "maestro.android.DeviceServerDiedException: Device server died during 'deviceInfo' on emulator-5554 (421ms since last byte)\n"))
        for text in ("Element not found: Text matching regex: Login", "device 'emulator-5554' not found", "Assertion is false: \"Api is Up\" is visible", "",
                     "Assertion is false: \"Command failed (host:transport:emulator-5554): device offline\" is visible",       # the app's own text inside an assertion message
                     "Assertion is false: \"Device offline\" is visible", "Device server died", "device offline",
                     "Caused by: java.io.IOException: Command failed (host:transport:emulator-5556): device offline"):         # another serial is not this run's device
            self.assertFalse(maestro_cmd.device_lost(serial, text), text)

    def test_an_assertion_that_mentions_a_lost_device_is_still_an_assertion_candidate(self):          # the words are the app's: they must not demote a real finding
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/report.xml").read_text(encoding="utf-8").replace('"Order placed" is visible', '"Device offline" is visible'), encoding="utf-8")
        self.fake.on_step, self.fake.step_exit = plant, 1
        self.fake.step_log = 'Assertion is false: "Device offline" is visible\nAssertion is false: "Command failed (host:transport:emulator-5554): device offline" is visible\n'
        out, err = self.run_test()
        self.assertEqual(json.loads(out)["status"], "ran")
        self.assertNotIn("hint", json.loads(out))
        folder = self.run_dir / "mobile/maestro/1"
        self.assertFalse((folder / mobile_results.LOST_MARKER).exists())
        with secrets_scrub.active(self.root):
            found = mobile_results.candidates(folder, run_dir=self.run_dir)
        self.assertIn("maestro-assertion", [c["oracle"] for c in found["candidates"]])

    def test_a_lost_run_leaves_a_marker_and_builds_no_candidate_even_with_an_assert_step(self):
        def plant(command, out):
            (out / "report.xml").write_text((FIXTURES / "maestro/report.xml").read_text(encoding="utf-8"), encoding="utf-8")           # holds real assertion failures
        self.fake.on_step, self.fake.step_exit = plant, 1
        self.fake.step_log = "Waiting for flows to complete...\nCaused by: java.io.IOException: Command failed (host:transport:emulator-5554): device offline\n"
        out, err = self.run_test()
        self.assertEqual(json.loads(out)["status"], "failed")
        folder = self.run_dir / "mobile/maestro/1"
        self.assertTrue((folder / mobile_results.LOST_MARKER).is_file())
        with secrets_scrub.active(self.root):
            found = mobile_results.candidates(folder, run_dir=self.run_dir)
        self.assertEqual((found["candidates"], found.get("lost")), ([], True))
        (folder / mobile_results.LOST_MARKER).unlink()
        with secrets_scrub.active(self.root):
            self.assertTrue(mobile_results.candidates(folder, run_dir=self.run_dir)["candidates"])         # without the marker the same folder gives its candidates: the gate is the marker

    def test_maestros_driver_is_stopped_through_the_guard_before_and_after_every_run(self):
        self.run_test()
        events = self.fake.timeline
        stops = [i for i, e in enumerate(events) if e[0] == "run" and "force-stop" in e[1]]
        step = next(i for i, e in enumerate(events) if e[0] == "step")
        self.assertEqual(len(stops), 4)
        self.assertEqual([i < step for i in stops], [True, True, False, False])
        packages = [events[i][1][events[i][1].index("force-stop") + 1] for i in stops]
        self.assertEqual(packages, ["dev.mobile.maestro", "dev.mobile.maestro.test"] * 2)
        argv = events[stops[0]][1]
        self.assertEqual(argv[argv.index("--class") + 1], "mutate")
        self.assertEqual(argv[argv.index("--target") + 1], "app:" + APP)

    def test_a_driver_that_cannot_be_stopped_is_a_warning_and_the_run_goes_on(self):
        original = self.fake.runner

        def refusing(argv, **kw):
            if "force-stop" in [str(w) for w in argv]:
                return 1, "", "error"
            return original(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", refusing):
            out, err = self.run_test()
        self.assertIn("could not be stopped", err)
        self.assertEqual(json.loads(out)["status"], "failed")                          # no report here: the usual failed run, not a crash of the wrapper

    def test_a_guard_refusal_prints_the_guards_reason_and_detail(self):                    # plan 6 pilot gap g12: the wrapper said "the guard refused it:" and nothing else
        refusal = json.dumps({"verdict": "deny", "reason": "class-too-low", "tool": "maestro", "required_class": "mutate", "detail": "the run allows observe only"})
        self.fake.step_exit = 125
        self.fake.step_log = "some output of the guard\n" + refusal + "\n"
        out, err = self.run_test(expect=125)
        self.assertEqual(json.loads(out)["status"], "refused")
        self.assertIn("the guard refused it: class-too-low", err)
        self.assertIn("the run allows observe only", err)
        self.assertIn("required_class=mutate", err)
        (note,) = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "maestro" and n["detail"]["status"] == "refused"]
        self.assertIn("class-too-low", note["error"])
        self.assertIn("the run allows observe only", note["error"])
        self.fake.step_log = "the guard says: " + SECRET_VALUE + " is not welcome\n"           # no JSON answer: what the guard wrote, masked
        out, err = self.run_test("--role", "alice", expect=125)
        self.assertIn("is not welcome", err)
        self.assertNotIn(SECRET_VALUE, err + self.everything_written())
        self.fake.step_log = "Maestro printed this\n"                                          # a run that did not end in a guard code shows no guard reason
        self.fake.step_exit = 1
        out, err = self.run_test()
        self.assertNotIn("guard refused", err)

    def test_a_run_with_no_report_is_a_failed_run_and_the_guards_own_codes_are_notes(self):
        out, err = self.run_test()
        self.assertEqual(json.loads(out)["status"], "failed")
        self.assertNotIn("hint", json.loads(out))
        self.fake.step_exit = 124
        out, err = self.run_test(expect=124)
        self.assertEqual(json.loads(out)["status"], "timeout")
        self.fake.step_exit = 125
        out, err = self.run_test(expect=125)
        self.assertEqual(json.loads(out)["status"], "refused")
        self.assertEqual([n["detail"]["status"] for n in self.notes() if n["detail"].get("scanner") == "maestro"], ["failed", "failed", "refused"])

    def test_the_logcat_is_taken_through_the_guard_masked_and_bounded(self):
        self.fake.logcat_text = "12-10 10:00:01.000  4242  4242 E App: token=abcdef0123456789abcdef0123456789 and %s\n" % SECRET_VALUE + "x" * 100
        self.run_test("--role", "alice")
        taken = (self.run_dir / "mobile/maestro/1/logcat.txt")
        text = taken.read_text()
        self.assertNotIn(SECRET_VALUE, text)
        self.assertNotIn("abcdef0123456789abcdef0123456789", text)
        self.assertEqual(os.stat(str(taken)).st_mode & 0o777, 0o600)
        logcat = [e[1] for e in self.fake.timeline if e[0] == "run" and "logcat" in e[1]][0]
        self.assertEqual(logcat[logcat.index("--class") + 1], "observe")
        self.assertEqual(logcat[logcat.index("--") + 1:], ["adb", "-s", SERIAL, "logcat", "-d", "-v", "threadtime", "-t", "20000"])
        self.fake.logcat_text = "x" * (maestro_cmd.LOGCAT_LIMIT + 5000)
        self.run_test()
        self.assertEqual(os.stat(str(self.run_dir / "mobile/maestro/2/logcat.txt")).st_size, maestro_cmd.LOGCAT_LIMIT)
        self.fake.logcat_exit = 1
        self.assertFalse(json.loads(self.run_test()[0])["logcat"])
        self.assertFalse((self.run_dir / "mobile/maestro/3/logcat.txt").exists())

    def test_the_sidecar_lists_the_flows_that_typed_a_role_value(self):
        self.write_flow("flows/login.yaml", flow_docs("login", commands=LOGIN))
        self.run_test(flow="flows")
        folder = self.run_dir / "mobile/maestro/1"
        self.assertEqual(json.loads((folder / "typed.json").read_text())["flows"], {"checkout": False, "login": True})


# ---------------------------------------------------------------- install

class Install(Base):
    def install(self, *extra, expect=0):
        code, out, err = self.main("install", "--run", self.run_id, *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def test_install_runs_adb_install_with_r_and_t_and_never_g(self):
        self.build_apk()
        self.install()
        (argv,) = self.fake.installs()
        self.assertEqual(argv[argv.index("--class") + 1], "mutate")
        self.assertEqual(argv[argv.index("--target") + 1], "app:" + APP)
        command = argv[argv.index("--") + 1:]
        self.assertEqual(command[:6], ["adb", "-s", SERIAL, "install", "-r", "-t"])
        self.assertNotIn("-g", command)
        self.assertEqual(len(command), 7)
        path, read = self.fake.installed[0]
        self.assertTrue(path.endswith(".apk"))
        self.assertEqual(read, APK_BYTES)                                              # what was installed is what was checked
        self.assertNotEqual(path, str(self.run_dir / "mobile/app.apk"))
        self.assertFalse(os.path.exists(path))
        self.assertEqual(sorted(p.name for p in (self.run_dir / "mobile").iterdir()), ["app.apk", "build.json"])
        note = [n for n in self.notes() if "install" in n["detail"]]
        self.assertEqual(note[0]["detail"]["install"], APP)

    def test_install_refuses_an_apk_of_another_package(self):
        self.build_apk()
        self.fake.package = OTHER
        out, err = self.install(expect=4)
        self.assertIn(OTHER, err)
        self.assertIn("nothing was installed", err)
        self.assertEqual(self.fake.installs(), [])
        self.assertEqual(sorted(p.name for p in (self.run_dir / "mobile").iterdir()), ["app.apk", "build.json"])        # the private copy is gone
        (self.root / "other.apk").write_bytes(APK_BYTES)
        self.install("--apk", "other.apk", expect=4)
        self.assertEqual(self.main("install", "--run", self.run_id, "--apk", "other.apk", "--dry-run")[0], 4)
        self.assertEqual(self.fake.installs(), [])

    def test_the_default_apk_must_be_the_one_build_json_describes(self):
        self.build_apk(sha="0" * 64)
        out, err = self.install(expect=5)
        self.assertIn("sha256", err)
        self.assertEqual(self.fake.installs(), [])
        self.build_apk()
        (self.run_dir / "mobile/app.apk").write_bytes(APK_BYTES + b" changed afterwards")
        self.install(expect=5)
        self.assertEqual(self.main("install", "--run", self.run_id, "--dry-run")[0], 5)
        self.assertEqual(self.fake.installs(), [])

    def test_without_a_built_apk_or_a_device_nothing_is_installed(self):
        self.install(expect=4)
        self.build_apk()
        devstate.remove(self.root, self.run_id)
        self.install(expect=4)
        self.assertEqual(self.fake.installs(), [])

    def test_an_apk_flag_goes_through_the_build_readers_checks(self):
        (self.root / "debug.apk").write_bytes(APK_BYTES)
        self.install("--apk", "debug.apk")
        self.assertEqual(self.fake.installed[0][1], APK_BYTES)
        outside = make_project(self, {"x.apk": "PK"})
        self.assertEqual(self.main("install", "--run", self.run_id, "--apk", str(outside / "x.apk"))[0], 2)
        (self.root / "link.apk").symlink_to(outside / "x.apk")
        self.assertEqual(self.main("install", "--run", self.run_id, "--apk", "link.apk")[0], 2)
        (self.run_dir / "evidence").mkdir(exist_ok=True)
        (self.run_dir / "evidence/inside.apk").write_bytes(APK_BYTES)
        self.assertEqual(self.main("install", "--run", self.run_id, "--apk", ".deep-qa/runs/%s/evidence/inside.apk" % self.run_id)[0], 2)      # the state folder is never an APK
        self.assertEqual(len(self.fake.installs()), 1)

    def test_a_package_that_cannot_be_read_is_never_installed(self):
        self.build_apk()
        with mock.patch.object(self.fake, "runner", lambda argv, **kw: (1, "", "error") if argv[0].endswith("aapt2") else (0, "", "")), \
                mock.patch.object(build_app, "RUNNER", lambda argv, **kw: (1, "", "error")):
            self.install(expect=4)
        self.assertEqual(self.fake.installs(), [])

    def test_aapt2_is_needed_and_its_install_is_named(self):
        self.build_apk()
        sdk = provision.android_root("android-sdk", LOCK, self.environ)
        (sdk / "build-tools/36.0.0/aapt2").unlink()
        code, out, err = self.main("install", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("provision.py install --tool android-sdk", err)

    def test_a_failed_adb_install_is_the_exit_code_of_the_guard_and_is_not_noted(self):
        self.build_apk()
        self.fake.install_exit = 125
        code, out, err = self.main("install", "--run", self.run_id)
        self.assertEqual(code, 125)
        self.assertIn("INSTALL_FAILED", err)
        self.assertEqual([n for n in self.notes() if "install" in n["detail"]], [])

    def test_a_remote_device_needs_its_tunnel_before_an_install(self):
        self.build_apk()
        self.plant_device(backend="remote-kvm", ssh="DEEP_QA_KVM_SSH", tunnels=[5151], emulator_pid=4242)
        with mock.patch.object(kvm, "tunnel_alive", lambda pids: False):
            self.install(expect=4)
        self.assertEqual(self.fake.installs(), [])


if __name__ == "__main__":
    unittest.main()
