"""Plan 4 task 8: `build_app.py`, a debug APK build with a preflight.

No test runs npm, Gradle, Flutter, aapt2 or ssh: the long steps, the aapt2 and java calls, the pipe to a lease and the fetch from it are fakes behind the
module's seams (`STEP`, `RUNNER`, `PIPE`, `FETCH`, `FREE`, `WHICH` and `kvm.RUNNER`). `git` and `tar` are real, on a throw-away repository, because the
copy of the project is the thing under test. The demo lease host is `203.0.113.9`; it, its login and the user's own paths never reach an output.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
from hopmachine import vouch_lease
import build_app
import common
import devstate
import kvm
import lease
import provision
import state
from cmdkit import Stop
from scope import draft_text

APP = "com.example.shop"
OTHER = "com.example.other"
LEASED_HOST = "203.0.113.9"
LEASE_USER = "ubuntu"
LOCK = provision.load_lock()
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": ".", "ids": {"android": APP}}]})
BADGING = (FIXTURES / "android" / "aapt2-badging.txt").read_text(encoding="utf-8")
WRAPPER = (FIXTURES / "android" / "gradle-wrapper.properties").read_text(encoding="utf-8")
APP_JSON = (FIXTURES / "android" / "app.json").read_text(encoding="utf-8")
GRADLE_BUILD = (FIXTURES / "android" / "gradle-build.txt").read_text(encoding="utf-8")
WATCHED = ("AndroidManifest.xml", "deepqa_network_security_config.xml")
APK_BYTES = b"PK\x03\x04 a debug apk of the demo shop"
GIB = 1024 ** 3
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

FILES = {
    "expo": {"package.json": '{"name": "demo", "dependencies": {"expo": "58.1.2"}}', "package-lock.json": "{}", "app.json": APP_JSON},
    "react-native": {"package.json": '{"name": "demo", "dependencies": {"react-native": "0.89.0"}}', "package-lock.json": "{}",
                     "android/gradlew": "#!/bin/sh\n", "android/gradle/wrapper/gradle-wrapper.properties": WRAPPER, "android/app/build.gradle": GRADLE_BUILD},
    "flutter": {"pubspec.yaml": "name: demo\ndependencies:\n  flutter:\n    sdk: flutter\n", "android/gradlew": "#!/bin/sh\n",
                "android/gradle/wrapper/gradle-wrapper.properties": WRAPPER, "android/app/build.gradle": GRADLE_BUILD},
    "native-android": {"gradlew": "#!/bin/sh\n", "gradle/wrapper/gradle-wrapper.properties": WRAPPER, "app/build.gradle": GRADLE_BUILD, "settings.gradle": "include ':app'\n"},
}
PATHS = {"expo": ".", "react-native": ".", "flutter": ".", "native-android": "app"}
APK_AT = {"expo": "android/app/build/outputs/apk/release", "react-native": "android/app/build/outputs/apk/release",
          "flutter": "build/app/outputs/flutter-apk", "native-android": "app/build/outputs/apk/debug"}
APK_NAME = {"expo": "app-release.apk", "react-native": "app-release.apk", "flutter": "app-debug.apk", "native-android": "app-debug.apk"}


def git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(root), env={**os.environ, **GIT_ENV}, capture_output=True, text=True, check=True)
    return done.stdout


class Fake:
    """Every seam of `build_app.py` and of the ssh runner of `kvm.py`; `timeline` keeps what ran, in order."""

    def __init__(self, test: unittest.TestCase, framework: str, project: Path) -> None:
        self.test, self.framework, self.project = test, framework, project
        self.timeline = []
        self.package = APP
        self.flutter_json = json.dumps({"frameworkVersion": "3.50.2", "channel": "stable"})
        self.free = 100 * GIB
        self.on_path = {"node": "/usr/bin/node", "npm": "/usr/bin/npm", "flutter": "flutter-bin"}
        self.codes = {}                                   # step name -> exit code
        self.limit_reached = set()                        # step names that run for their whole time limit before they end
        self.remote_elapsed = {}                          # a marker of the ssh script -> seconds it took
        self.now = 1000.0
        self.run_envs = []
        self.tails = {}                                   # step name -> log text
        self.apks = None                                  # files a Gradle or Flutter step leaves, relative to its cwd; None: the framework's own
        self.copy_listing = None
        self.first_cwd = None
        self.step_cwds = []
        self.step_envs = []
        self.remote_codes = {}                            # a marker of the ssh script -> exit code
        self.remote_out = {}                              # a marker -> stdout
        self.remote_apks = [APK_NAME[framework]]
        self.remote_sha = hashlib.sha256(APK_BYTES).hexdigest()
        self.manifest = None                              # text that `expo prebuild` writes as android/app/src/main/AndroidManifest.xml (None: it writes none)
        self.seen = []                                    # (step name, {path in the copy: text}) of the manifest and the config file as each local step starts
        self.remote_manifest = None                       # what the lease answers for a read of its AndroidManifest.xml
        self.remote_inputs = []                           # (script, stdin) of every ssh call that was given a stdin
        self.fetched = APK_BYTES
        self.node_version = "v24.24.0"                    # what `node --version` answers on this machine (local build)
        self.facts = {"sdkmanager": "1", "java": 'openjdk version "17.0.21" 2026-10-20', "platforms": "android-35", "licences": "0", "free_kb": str(100 * 1024 * 1024),
                      "node": "1", "node_version": "v24.24.0", "flutter": "1"}

    # ---- build_app.RUNNER
    def runner(self, argv, *, env=None, cwd=None, timeout=None, input=None):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv))
        self.run_envs.append((argv, dict(env or {})))
        if argv[0] == "git":
            return provision.run_command(argv, env={**(env or {}), **GIT_ENV}, cwd=cwd, timeout=timeout)
        if argv[0].endswith("aapt2"):
            return (0, "package: name='%s' versionCode='1'\n" % self.package, "") if self.package == APP else (0, BADGING.replace(APP, self.package), "")
        if argv[0].endswith("flutter") and "--version" in argv:
            return 0, self.flutter_json, ""
        if argv[0] == "node" and argv[1:] == ["--version"]:
            return (0, self.node_version + "\n", "") if self.node_version else (127, "", "node: not found")
        return 0, "", ""

    # ---- build_app.STEP
    def step(self, argv, env, cwd, timeout, log):
        argv = [str(w) for w in argv]
        self.timeline.append(("step", argv))
        self.step_cwds.append(cwd)
        self.step_envs.append(dict(env))
        cwd = Path(cwd)
        if self.first_cwd is None:
            self.first_cwd = cwd
            self.copy_listing = sorted(str(p.relative_to(cwd)) for p in cwd.rglob("*") if p.is_file())
        name = self.name_of(argv)
        copy = Path(log).parent / "src"
        self.seen.append((name, {str(p.relative_to(copy)): p.read_text(encoding="utf-8") for p in sorted(copy.rglob("*"))
                                 if p.is_file() and p.name in WATCHED and "node_modules" not in p.parts}))
        Path(log).write_text(self.tails.get(name, "log of %s\n" % name), encoding="utf-8")
        code = self.codes.get(name, 0)
        if name in self.limit_reached:
            self.now += timeout
        if code != 0:
            return code
        if name == "install":                               # the manager leaves `node_modules/.bin/expo` in the folder of every package.json it installs (a workspace has several)
            for manifest in [cwd / "package.json"] + [p for p in cwd.rglob("package.json") if "node_modules" not in p.parts]:
                (manifest.parent / "node_modules/.bin").mkdir(parents=True, exist_ok=True)
                (manifest.parent / "node_modules/.bin/expo").write_text("#!/bin/sh\n", encoding="utf-8")
                (manifest.parent / "node_modules/.bin/expo").chmod(0o755)                    # a package manager links its binaries executable
        elif name == "expo prebuild":
            shutil.rmtree(str(cwd / "android"), ignore_errors=True)
            shutil.rmtree(str(cwd / "ios"), ignore_errors=True)
            (cwd / "android/gradle/wrapper").mkdir(parents=True)
            (cwd / "android/gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
            (cwd / "android/gradle/wrapper/gradle-wrapper.properties").write_text(WRAPPER, encoding="utf-8")
            if self.manifest is not None:
                (cwd / "android/app/src/main").mkdir(parents=True)
                (cwd / "android/app/src/main/AndroidManifest.xml").write_text(self.manifest, encoding="utf-8")
        elif name in ("gradle", "flutter"):
            relative = self.apks if self.apks is not None else self.default_apks(name)
            for rel, content in relative:
                target = cwd / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, str) and content.startswith("->"):
                    target.symlink_to(content[2:])
                else:
                    target.write_bytes(content)
        return 0

    def default_apks(self, name):
        if self.framework == "flutter":
            return [("build/app/outputs/flutter-apk/app-debug.apk", APK_BYTES)]
        if self.framework == "native-android":
            return [("app/build/outputs/apk/debug/app-debug.apk", APK_BYTES)]
        return [("app/build/outputs/apk/release/app-release.apk", APK_BYTES)]               # Expo and React Native build `release`; cwd is <project>/android

    @staticmethod
    def name_of(argv):
        words = " ".join(argv)
        if argv[0] in ("npm", "pnpm", "yarn"):
            return "install"
        for needle, name in (("expo prebuild", "expo prebuild"), ("gradlew", "gradle")):
            if needle in words:
                return name
        if argv[0] == "flutter" and "build" in argv:
            return "flutter"
        return words

    # ---- build_app.PIPE, build_app.FETCH, build_app.FREE, build_app.WHICH
    def pipe(self, producer, consumer, env, cwd, timeout):
        self.timeline.append(("pipe", [str(w) for w in producer], [str(w) for w in consumer]))
        if str(consumer[0]) == "ssh":
            code = self.remote_codes.get("tar -x", 0)
            return code, "" if code == 0 else "the copy over ssh failed (exit %d)" % code
        return build_app._pipe(producer, consumer, env, cwd, timeout)

    def fetch(self, argv, dest, env, timeout):
        self.timeline.append(("fetch", [str(w) for w in argv], str(dest)))
        Path(dest).write_bytes(self.fetched)
        return self.remote_codes.get("fetch", 0)

    def clock(self):
        return self.now

    def free_bytes(self, path):
        return self.free

    def which(self, name, path=None):
        return self.on_path.get(name)

    # ---- kvm.RUNNER (what runs on the lease)
    def ssh(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("ssh", argv))
        script = argv[-1]
        for marker, code in self.remote_codes.items():
            if marker in script and marker not in ("tar -x", "fetch"):
                self.now += self.remote_elapsed.get(marker, 0)
                return code, self.remote_out.get(marker, "log tail %s %s\n" % (LEASED_HOST, LEASE_USER)), "stderr names %s" % LEASED_HOST
        if "AndroidManifest.xml" in script and "head -c" in script and "cat >" not in script:
            return (0, self.remote_manifest, "") if self.remote_manifest is not None else (98, "", "")
        if kw.get("input") is not None:
            self.remote_inputs.append((script, kw["input"]))
            return 0, "", ""
        if "sdkmanager=" in script:
            return 0, "".join("%s=%s\n" % kv for kv in self.facts.items()), ""
        if "sha256sum" in script:
            return 0, "%s  app-debug.apk %s\n" % (self.remote_sha, LEASE_USER), ""
        if "outputs/apk/debug" in script or "outputs/apk/release" in script or "flutter-apk" in script:
            return 0, "".join(name + "\n" for name in self.remote_apks), ""
        return 0, "log tail\n", ""

    # ---- reading the timeline
    def steps(self):
        return [e[1] for e in self.timeline if e[0] == "step"]

    def runs(self):
        return [e[1] for e in self.timeline if e[0] == "run"]

    def ssh_scripts(self):
        return [e[1][-1] for e in self.timeline if e[0] == "ssh"]


class Base(unittest.TestCase):
    FRAMEWORK = "expo"

    def setUp(self):
        self.project = make_project(self, {})
        self.root = self.project
        for rel, text in FILES[self.FRAMEWORK].items():
            self.put(rel, text)
        self.put(".deep-qa/scope.yml", SCOPE)
        git(self.root, "init", "-q")
        self.commit()
        self.run_id = state.new_run(self.root, "standard")
        self.write_surfaces(self.FRAMEWORK)
        self.tools_dir = make_project(self, {})
        self.tmp = make_project(self, {})
        self.user_home = make_project(self, {})
        self.environ = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""), "HOME": str(self.user_home), "TMPDIR": str(self.tmp),
                        "LANG": "C.UTF-8", "SCW_SECRET_KEY": "scw-demo-secret-value", "DEEP_QA_SSH_KEY": str(self.user_home / "id_demo"),
                        "AWS_SECRET_ACCESS_KEY": "aws-demo-secret-value", "NPM_TOKEN": "npm-demo-token-value"}
        self.fake = Fake(self, self.FRAMEWORK, self.root)
        self.install_pinned()
        patchers = [mock.patch.object(build_app, "RUNNER", self.fake.runner), mock.patch.object(build_app, "STEP", self.fake.step),
                    mock.patch.object(build_app, "PIPE", self.fake.pipe), mock.patch.object(build_app, "FETCH", self.fake.fetch),
                    mock.patch.object(build_app, "FREE", self.fake.free_bytes), mock.patch.object(build_app, "CLOCK", self.fake.clock), mock.patch.object(build_app, "WHICH", self.fake.which),
                    mock.patch.object(kvm, "RUNNER", self.fake.ssh), mock.patch.object(common, "subprocess", LedgerAppendInProcess()),
                    mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- the project
    def put(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if rel.endswith("gradlew"):
            path.chmod(0o755)

    def commit(self):
        git(self.root, "add", "--", ".", ":!.deep-qa")
        git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "demo", "--allow-empty")

    def write_surfaces(self, framework, path=None, ids=APP):
        data = {"schema": "deep-qa/surfaces@1", "root": ".", "truncated": False, "compose": [],
                "surfaces": [{"surface": "android", "framework": framework, "path": PATHS[framework] if path is None else path, "evidence": [],
                              "ids": {"android": ids} if ids else {}}]}
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", data)

    # ---- the toolchain
    def sdk(self, environ=None):
        return provision.android_root("android-sdk", LOCK, environ or self.environ)

    def install_pinned(self):
        sdk = self.sdk()
        (sdk / "cmdline-tools/latest/bin").mkdir(parents=True)
        (sdk / "cmdline-tools/latest/bin/sdkmanager").write_text("#!/bin/sh\n", encoding="utf-8")
        (sdk / "platforms/android-35").mkdir(parents=True)
        (sdk / "build-tools/36.0.0").mkdir(parents=True)
        (sdk / "build-tools/36.0.0/aapt2").write_text("#!/bin/sh\n", encoding="utf-8")
        node = provision.release_target("node", LOCK, self.environ) / "bin"
        node.mkdir(parents=True)
        (node / "node").write_text("#!/bin/sh\n", encoding="utf-8")
        jdk = provision.java_home(LOCK, self.environ)
        (jdk / "bin").mkdir(parents=True)
        (jdk / "bin/java").write_text("#!/bin/sh\n", encoding="utf-8")
        (jdk / "release").write_text('JAVA_VERSION="17.0.21"\n', encoding="utf-8")

    def install_user_sdk(self):
        home = make_project(self, {"sdk/cmdline-tools/latest/bin/sdkmanager": "x", "sdk/build-tools/35.0.0/aapt2": "x", "sdk/build-tools/9.0.0/aapt2": "x",
                                   "sdk/platforms/android-35/android.jar": "x", "sdk/licenses/android-sdk-license": "24333f8a63b6825ea9c5514f83c2829b004d1fee\n",
                                   "jdk/bin/java": "x", "jdk/release": 'JAVA_VERSION="17.0.2"\nIMPLEMENTOR="Example"\n',
                                   "jdk21/bin/java": "x", "jdk21/release": 'JAVA_VERSION="21.0.4"\n', "jdk8/bin/java": "x", "jdk8/release": 'JAVA_VERSION="1.8.0_402"\n',
                                   "nojdk/bin/java": "x"})
        return home / "sdk", home / "jdk"

    # ---- the command
    def main(self, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if environ is not None:
                with mock.patch.dict(os.environ, environ, clear=True):
                    code = build_app.main(["--root", str(self.root), *args])
            else:
                code = build_app.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def build(self, *extra, expect=0, environ=None):
        code, out, err = self.main("build-android-debug", "--run", self.run_id, *extra, environ=environ)
        self.assertEqual(code, expect, out + err)
        return out, err

    def preflight(self, *extra, expect=0):
        code, out, err = self.main("preflight", "--run", self.run_id, *extra)
        self.assertEqual(code, expect, out + err)
        return out + err

    def mobile(self):
        return common.paths.run_dir(self.root, self.run_id) / "mobile"

    def result(self):
        return json.loads((self.mobile() / "build.json").read_text(encoding="utf-8"))

    def nothing_written(self):
        self.assertFalse((self.mobile() / "build.json").exists())
        self.assertFalse((self.mobile() / "app.apk").exists())

    def everything_written(self):
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file() and "lease" not in path.name and "leases" not in path.parts:                         # the lease record is the lease module's own, and holds the address
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)

    def plant_lease(self, ip=LEASED_HOST, user=LEASE_USER):
        record = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                  "name": "deepqa-%s-abcd" % self.run_id, "ip": ip, "ssh_user": user, "prepared_at": "2026-12-10T12:00:00Z"}
        lease.save_record(self.root, record)
        vouch_lease(self.root, record, os.environ)                                    # the key file of the state home vouches for the address of the record (rr-lease)


# ---------------------------------------------------------------- the package of an APK

class PackageOf(Base):
    def test_package_of_reads_the_recorded_transcript_of_the_real_aapt2(self):                       # Task 14: aapt2 36.0.0 on the pinned demo APK, not a hand-written transcript
        recorded = (FIXTURES / "android" / "live" / "aapt2-badging.txt").read_text(encoding="utf-8")
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            return 0, recorded, ""
        self.assertEqual(build_app.package_of(Path("/p/app.apk"), runner=runner), "com.app.damnvulnerablebank")
        self.assertEqual(calls[0][1:3], ["dump", "badging"])
        self.assertTrue(recorded.splitlines()[1].startswith("package: name="))                       # a comment line first, then aapt2's own first line
        self.assertIn("targetSdkVersion:'29'", recorded)

    def test_package_of_reads_the_package_line_of_aapt2_dump_badging(self):
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            return 0, BADGING, ""
        self.assertEqual(build_app.package_of(Path("x.apk"), runner=runner, aapt2="/sdk/build-tools/36.0.0/aapt2"), APP)
        self.assertEqual(calls, [["/sdk/build-tools/36.0.0/aapt2", "dump", "badging", "x.apk"]])

    def test_an_apk_whose_package_cannot_be_read_is_never_accepted(self):
        for code, out in ((1, ""), (0, ""), (0, "no package line here\n"), (0, "package: name='not a package'\n"), (0, "package: name=''\n")):
            with self.assertRaises(Stop, msg=(code, out)) as caught:
                build_app.package_of(Path("x.apk"), runner=lambda argv, **kw: (code, out, "error"), aapt2="aapt2")
            self.assertEqual(caught.exception.code, 4)

    def test_the_apk_flag_skips_the_build_and_still_reads_the_package(self):
        self.put("debug/app-debug.apk", "x")
        (self.root / "debug/app-debug.apk").write_bytes(APK_BYTES)
        out, _err = self.build("--apk", "debug/app-debug.apk")
        self.assertEqual(self.fake.steps(), [])                                       # nothing was built
        self.assertFalse([e for e in self.fake.timeline if e[0] in ("pipe", "ssh", "fetch")])
        aapt = [argv for argv in self.fake.runs() if argv[0].endswith("aapt2")]
        self.assertEqual(len(aapt), 1)
        self.assertEqual(aapt[0][1:3], ["dump", "badging"])
        result = self.result()
        self.assertEqual((result["package"], result["where"], result["framework"]), (APP, "supplied", None))
        self.assertEqual(result["sha256"], hashlib.sha256(APK_BYTES).hexdigest())
        self.assertEqual((self.mobile() / "app.apk").read_bytes(), APK_BYTES)
        self.assertEqual(json.loads(out)["package"], APP)

    def test_apk_package_must_match_the_scope_app(self):                          # Review Focus 5: an APK of another package is exit 4, nothing written, nothing installed
        self.put("other.apk", "x")
        (self.root / "other.apk").write_bytes(APK_BYTES)
        self.fake.package = OTHER
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--apk", "other.apk")
        self.assertEqual(code, 4, err)
        self.assertIn(APP, err)
        self.nothing_written()
        self.assertEqual([argv for argv in self.fake.runs() if argv[0] in ("adb", "maestro")], [])

    def test_without_aapt2_both_the_apk_flag_and_the_build_exit_4_and_name_the_install(self):
        (self.sdk() / "build-tools/36.0.0/aapt2").unlink()
        self.put("debug/app-debug.apk", "x")
        for args in (("--apk", "debug/app-debug.apk"), ()):
            code, _out, err = self.main("build-android-debug", "--run", self.run_id, *args)
            self.assertEqual(code, 4, err)
            self.assertIn("provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0", err)
        self.nothing_written()
        self.assertEqual(self.fake.steps(), [])

    def test_the_apk_flag_takes_a_file_inside_the_project_and_not_a_lease(self):
        outside = make_project(self, {"a.apk": "x"})
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--apk", str(outside / "a.apk"))
        self.assertEqual(code, 2, err)
        self.put("a.apk", "x")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--apk", "a.apk", "--where", "lease:lease-one")
        self.assertEqual(code, 2, err)
        self.nothing_written()


# ---------------------------------------------------------------- the copy

class TheCopy(Base):
    def test_expo_prebuild_runs_only_in_a_temporary_copy(self):                  # TOOLS 6.1: prebuild deletes android/ and ios/; the owner's tree is untouched
        self.put("android/old.txt", "the owner's native folder")
        self.commit()
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if ".git/" not in str(p) and ".deep-qa" not in str(p))
        self.build()
        after = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if ".git/" not in str(p) and ".deep-qa" not in str(p))
        self.assertEqual(before, after)                                           # android/old.txt is still there, no node_modules appeared
        self.assertTrue((self.root / "android/old.txt").is_file())
        self.assertFalse((self.root / "node_modules").exists())
        self.assertTrue(self.fake.step_cwds)
        for cwd in self.fake.step_cwds:
            self.assertFalse(Path(cwd).resolve().is_relative_to(self.root.resolve()), cwd)       # outside the project
            self.assertTrue(Path(cwd).resolve().is_relative_to(self.tmp.resolve()), cwd)         # under TMPDIR
        self.assertEqual(os.listdir(str(self.tmp)), [])                          # removed afterwards

    def test_the_copy_holds_only_tracked_files(self):                            # git archive HEAD; dirty: true when the tree has changes
        self.put("scratch.txt", "untracked")
        self.put("node_modules/leftover/index.js", "x")
        self.put(".gitignore", "node_modules/\n")
        self.build()
        self.assertEqual(self.fake.copy_listing, ["app.json", "package-lock.json", "package.json"])
        self.assertTrue(self.result()["dirty"])
        git(self.root, "add", "--", ".gitignore", "scratch.txt")
        git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "more")
        self.build()
        self.assertFalse(self.result()["dirty"])                                  # node_modules is ignored, everything else is committed

    def test_a_dirty_tree_ignores_the_state_folder(self):
        self.build()
        self.assertFalse(self.result()["dirty"])                                  # .deep-qa is untracked and does not count
        self.put("package.json", '{"name": "changed", "dependencies": {"expo": "58.1.2"}}')
        self.build()
        self.assertTrue(self.result()["dirty"])

    def test_the_state_folder_never_reaches_the_copy_even_when_it_is_tracked(self):
        self.put(".deep-qa/notes/leak.txt", "a secret that a tracked state folder would carry")
        git(self.root, "add", "-f", "--", ".deep-qa/notes/leak.txt")
        git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "tracked state")
        self.build()
        self.assertEqual(self.fake.copy_listing, ["app.json", "package-lock.json", "package.json"])      # gone before the first build step
        self.assertFalse(any(".deep-qa" in cwd for cwd in self.fake.step_cwds))

    def test_a_state_folder_that_cannot_be_removed_from_the_copy_stops_the_build(self):                   # final fix wave C6: the removal is not fail-open
        self.put(".deep-qa/notes/leak.txt", "a secret that a tracked state folder would carry")
        git(self.root, "add", "-f", "--", ".deep-qa/notes/leak.txt")
        git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "tracked state")
        with mock.patch.object(build_app, "_discard", lambda path: None):                                  # a removal that silently did nothing
            code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("state folder could not be removed", err)
        self.assertEqual(self.fake.steps(), [])                                                           # nothing was built
        self.nothing_written()

    def test_git_runs_without_the_fsmonitor_hook(self):
        self.build()
        gits = [argv for argv in self.fake.runs() if argv[0] == "git"]
        self.assertTrue(gits)
        for argv in gits:
            self.assertEqual(argv[1:3], ["-c", "core.fsmonitor=false"], argv)
        pipe = next(e for e in self.fake.timeline if e[0] == "pipe")
        self.assertEqual(pipe[1][:4], ["git", "-c", "core.fsmonitor=false", "archive"])

    def test_a_project_without_a_commit_or_a_repository_is_refused(self):
        shutil.rmtree(str(self.root / ".git"))
        code, out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("git", out + err)
        self.assertEqual(self.fake.steps(), [])
        self.nothing_written()

    def test_the_copy_is_removed_when_a_step_fails(self):
        self.fake.codes["gradle"] = 1
        self.fake.tails["gradle"] = "FAILURE: Build failed with an exception.\n"
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("gradle", err)
        self.assertIn("exit 1", err)
        self.assertIn("Build failed with an exception", err)                      # the tail of the log is shown
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.nothing_written()

    def test_a_step_past_its_timeout_exits_124(self):
        self.fake.codes["install"] = 124
        self.fake.limit_reached.add("install")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 124, err)
        self.assertIn("step install ran past", err)
        self.assertIn("time limit", err)
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_a_step_killed_before_its_limit_is_exit_4_and_not_a_timeout(self):          # a Gradle out-of-memory kill is 137 long before the limit
        for code in (137, 143, 139):
            self.fake.codes["gradle"] = code
            result, _out, err = self.main("build-android-debug", "--run", self.run_id)
            self.assertEqual(result, 4, (code, err))
            self.assertIn("gradle assembleRelease", err)                                  # an Expo build is a release build
            self.assertIn("killed (out of memory or stopped)", err)
            self.assertIn("exit %d" % code, err)
            self.assertNotIn("time limit", err)
        self.fake.codes["gradle"] = 124                                                 # a step that itself ends with 124 long before the limit is only a failed step
        result, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(result, 4, err)
        self.assertIn("failed (exit 124)", err)
        self.assertNotIn("time limit", err)
        self.fake.codes["gradle"] = 137                                                 # the same 137 after the whole limit is the kill that follows a timeout
        self.fake.limit_reached.add("gradle")
        result, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(result, 124, err)
        self.assertIn("time limit", err)
        self.nothing_written()

    def test_a_signal_while_a_step_runs_still_removes_the_copy(self):
        def killed(argv, env, cwd, timeout, log):
            raise SystemExit(143)
        with mock.patch.object(build_app, "STEP", killed):
            with self.assertRaises(SystemExit):
                self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_the_copy_is_made_mode_0700(self):
        seen = []
        original = self.fake.step

        def spy(argv, env, cwd, timeout, log):
            seen.append(os.stat(str(Path(cwd).parent if Path(cwd).name == "android" else cwd)).st_mode & 0o777)
            return original(argv, env, cwd, timeout, log)
        with mock.patch.object(build_app, "STEP", spy):
            self.build()
        self.assertEqual(set(seen), {0o700})


# ---------------------------------------------------------------- the frameworks

class Expo(Base):
    def test_expo_build_argv_and_environment(self):                              # npm ci --ignore-scripts, the project's own expo, ./gradlew assembleRelease (final fix wave B3)
        self.build()
        steps = self.fake.steps()
        self.assertEqual(steps[0], ["npm", "ci", "--ignore-scripts"])
        self.assertEqual(steps[1], ["node_modules/.bin/expo", "prebuild", "--platform", "android", "--no-install"])
        self.assertEqual(steps[2][:2], ["./gradlew", "assembleRelease"])
        self.assertNotIn("assembleDebug", steps[2])
        self.assertIn("--no-daemon", steps[2])
        self.assertIn("-Pandroid.builder.sdkDownload=false", steps[2])
        self.assertEqual(len(steps), 3)
        self.assertFalse([w for argv in steps for w in argv if "npx" in w])
        cwds = [Path(c) for c in self.fake.step_cwds]
        self.assertEqual(cwds[2], cwds[1] / "android")                            # Gradle runs where prebuild made it
        for env in self.fake.step_envs:
            self.assertEqual(env["CI"], "1")
            self.assertEqual(env["EXPO_NO_TELEMETRY"], "1")
            self.assertEqual(env["DO_NOT_TRACK"], "1")
            self.assertEqual(env["GRADLE_OPTS"], "-Dorg.gradle.daemon=false")
            self.assertEqual(env["ORG_GRADLE_PROJECT_android.builder.sdkDownload"], "false")

    def test_the_build_environment_is_an_allow_list(self):
        self.environ_with = dict(self.environ, GRADLE_USER_HOME=str(self.user_home / "gradle"), ANDROID_SDK_ROOT=str(self.sdk()), GITHUB_TOKEN="gh-demo-token",
                                 DEEP_QA_TOOLS_DIR=str(self.tools_dir), EXPO_TOKEN="expo-demo-token", SSH_AUTH_SOCK="/tmp/agent")
        self.build(environ=self.environ_with)
        allowed = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME", "CI", "EXPO_NO_TELEMETRY",
                   "DO_NOT_TRACK", "GRADLE_OPTS", "ORG_GRADLE_PROJECT_android.builder.sdkDownload"}
        for env in self.fake.step_envs:
            self.assertEqual(set(env) - allowed, set(), env)
            self.assertEqual(env["GRADLE_USER_HOME"], str(self.user_home / "gradle"))
            self.assertEqual(env["HOME"], str(self.user_home))
        everything = json.dumps(self.fake.step_envs)
        for secret in ("scw-demo-secret-value", "aws-demo-secret-value", "npm-demo-token-value", "gh-demo-token", "expo-demo-token", "/tmp/agent"):
            self.assertNotIn(secret, everything)

    def test_the_pinned_toolchain_is_used_when_the_user_has_none(self):
        del self.fake.on_path["node"]                                              # no node of the user's on PATH either
        self.build()
        env = self.fake.step_envs[0]
        self.assertEqual(env["ANDROID_HOME"], str(self.sdk()))
        self.assertEqual(env["JAVA_HOME"], str(provision.java_home(LOCK, self.environ)))
        result = self.result()
        self.assertEqual((result["sdk"], result["jdk"], result["node"]), ("pinned", "pinned", "pinned"))
        self.assertTrue(env["PATH"].startswith(str(provision.java_home(LOCK, self.environ) / "bin")))
        self.assertIn(str(provision.release_target("node", LOCK, self.environ) / "bin"), env["PATH"])

    def test_the_users_node_on_path_wins_and_the_pinned_one_is_not_put_on_path(self):
        self.build()
        self.assertEqual(self.result()["node"], "user")
        self.assertNotIn(str(provision.release_target("node", LOCK, self.environ) / "bin"), self.fake.step_envs[0]["PATH"])

    def test_each_tool_is_decided_on_its_own(self):
        sdk, jdk = self.install_user_sdk()
        sdk_only = dict(self.environ, ANDROID_HOME=str(sdk))
        self.build(environ=sdk_only)
        env = self.fake.step_envs[0]
        self.assertEqual((env["ANDROID_HOME"], env["JAVA_HOME"]), (str(sdk), str(provision.java_home(LOCK, self.environ))))
        self.assertEqual((self.result()["sdk"], self.result()["jdk"]), ("user", "pinned"))
        java_only = dict(self.environ, JAVA_HOME=str(jdk))                         # JAVA_HOME alone is no reason to give up the pinned SDK
        self.build(environ=java_only)
        env = self.fake.step_envs[-1]
        self.assertEqual((env["ANDROID_HOME"], env["JAVA_HOME"]), (str(self.sdk()), str(jdk)))
        self.assertEqual((self.result()["sdk"], self.result()["jdk"]), ("pinned", "user"))
        root_only = dict(self.environ, ANDROID_SDK_ROOT=str(sdk))                  # the older variable counts when ANDROID_HOME is not set
        self.build(environ=root_only)
        self.assertEqual(self.fake.step_envs[-1]["ANDROID_HOME"], str(sdk))
        self.assertEqual(self.result()["sdk"], "user")

    def test_a_users_jdk_that_is_not_17_is_not_used_and_not_a_failure(self):
        sdk, jdk = self.install_user_sdk()
        for name, why in (("jdk21", "JDK 21"), ("jdk8", "JDK 8"), ("nojdk", "release file can be read")):
            environ = dict(self.environ, JAVA_HOME=str(jdk.parent / name))
            code, out, err = self.main("preflight", "--run", self.run_id, environ=environ)
            self.assertEqual(code, 0, (name, out, err))
            line = next(l for l in out.splitlines() if "jdk:" in l)
            self.assertTrue(line.startswith("ok"), line)
            self.assertIn(why, line)                                               # the row says why the pinned JDK is used
            self.assertIn("pinned", line)
            self.assertNotIn(str(jdk.parent), out)
            self.build(environ=environ)
            self.assertEqual(self.fake.step_envs[-1]["JAVA_HOME"], str(provision.java_home(LOCK, self.environ)))
            self.assertEqual(self.result()["jdk"], "pinned")
        self.build(environ=dict(self.environ, JAVA_HOME=str(jdk)))                 # release says 17: the user's own is used
        self.assertEqual((self.fake.step_envs[-1]["JAVA_HOME"], self.result()["jdk"]), (str(jdk), "user"))

    def test_the_users_own_toolchain_wins_on_a_local_build_and_no_path_is_recorded(self):
        sdk, jdk = self.install_user_sdk()
        self.build(environ=dict(self.environ, ANDROID_HOME=str(sdk), JAVA_HOME=str(jdk)))
        env = self.fake.step_envs[0]
        self.assertEqual((env["ANDROID_HOME"], env["JAVA_HOME"]), (str(sdk), str(jdk)))
        self.assertEqual((self.result()["sdk"], self.result()["jdk"], self.result()["node"]), ("user", "user", "user"))
        aapt = [argv for argv in self.fake.runs() if argv[0].endswith("aapt2")][0]
        self.assertEqual(aapt[0], str(sdk / "build-tools/35.0.0/aapt2"))             # 35.0.0 is the highest numbered folder that holds an aapt2: 9.0.0 sorts below it
        text = (self.mobile() / "build.json").read_text(encoding="utf-8") + self.everything_written()
        self.assertNotIn(str(sdk), text)
        self.assertNotIn(str(self.tools_dir), text)

    def test_nothing_is_installed_downloaded_or_accepted(self):
        self.build()
        commands = [argv[0].rsplit("/", 1)[-1] for argv in self.fake.steps() + self.fake.runs()]
        for forbidden in ("sdkmanager", "android", "avdmanager", "adb", "maestro"):
            self.assertNotIn(forbidden, commands)
        self.assertFalse([w for argv in self.fake.steps() + self.fake.runs() for w in argv if "licen" in w])
        self.assertFalse((self.sdk() / "licenses").exists())                       # the preflight reports licences and never writes one

    def test_build_json_holds_the_result_and_the_apk_is_a_copy_of_the_build_output(self):
        out, _err = self.build()
        result = self.result()
        self.assertEqual(set(result), {"schema", "apk", "sha256", "package", "framework", "where", "dirty", "sdk", "jdk", "node", "warnings", "variant", "manager", "node_version"})
        self.assertEqual(result["variant"], "release")
        self.assertEqual((result["apk"], result["package"], result["framework"], result["where"]), ("mobile/app.apk", APP, "expo", "local"))
        self.assertEqual(result["sha256"], hashlib.sha256(APK_BYTES).hexdigest())
        self.assertEqual((self.mobile() / "app.apk").read_bytes(), APK_BYTES)
        self.assertEqual(json.loads(out), result)
        self.assertEqual(os.stat(str(self.mobile() / "app.apk")).st_mode & 0o777, 0o600)
        self.assertIn("android-debug", self.everything_written())                     # the ledger has a note of it
        self.assertNotIn(str(self.tmp), self.everything_written() + out)


class ReactNative(Base):
    FRAMEWORK = "react-native"

    def test_only_a_flutter_step_gets_the_flutter_switch(self):
        self.build()
        for env in self.fake.step_envs:
            self.assertNotIn("FLUTTER_SUPPRESS_ANALYTICS", env)

    def test_react_native_runs_the_gradle_release_build(self):                   # final fix wave B3: a Debug build asks Metro for its bundle
        self.build()
        steps = self.fake.steps()
        self.assertEqual(steps[0], ["npm", "ci", "--ignore-scripts"])
        self.assertEqual(steps[1][:2], ["./gradlew", "assembleRelease"])
        self.assertEqual(self.result()["variant"], "release")
        self.assertEqual(len(steps), 2)
        self.assertEqual(Path(self.fake.step_cwds[1]).name, "android")
        self.assertEqual(self.result()["framework"], "react-native")


class Flutter(Base):
    FRAMEWORK = "flutter"

    def test_flutter_uses_the_flutter_on_path_and_records_its_version(self):
        self.build()
        self.assertEqual(self.fake.steps(), [["flutter", "--suppress-analytics", "build", "apk", "--debug"]])
        self.assertEqual(self.result()["flutter_version"], "3.50.2")
        env = self.fake.step_envs[0]
        self.assertEqual(env["GRADLE_OPTS"], "-Dorg.gradle.daemon=false")          # a Flutter build runs Gradle too
        self.assertEqual(env["ORG_GRADLE_PROJECT_android.builder.sdkDownload"], "false")

    def test_flutter_telemetry_is_off_for_the_run_by_flag_and_variable_and_never_for_good(self):
        self.build()
        probe = next((argv, env) for argv, env in self.fake.run_envs if argv[0] == "flutter")
        self.assertEqual(probe[0], ["flutter", "--suppress-analytics", "--version", "--machine"])     # the version probe too
        self.assertEqual(probe[1]["FLUTTER_SUPPRESS_ANALYTICS"], "true")
        self.assertEqual(self.fake.step_envs[0]["FLUTTER_SUPPRESS_ANALYTICS"], "true")
        for argv in self.fake.steps() + self.fake.runs():
            self.assertNotIn("--disable-analytics", argv)                                           # that one writes the user's own settings
            self.assertNotIn("config", argv)

    def test_a_missing_flutter_is_a_clear_refusal(self):
        del self.fake.on_path["flutter"]
        code, out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("flutter", out + err)
        self.assertEqual(self.fake.steps(), [])
        self.nothing_written()

    def test_the_flutter_apk_is_found_in_the_flutter_folder(self):
        self.fake.apks = [("build/app/outputs/flutter-apk/app-debug.apk", APK_BYTES), ("build/app/outputs/flutter-apk/app-debug.apk.sha1", b"x")]
        self.build()
        self.assertEqual(self.result()["package"], APP)


class Native(Base):
    FRAMEWORK = "native-android"

    def test_a_native_project_runs_the_wrapper_where_it_is(self):
        self.build()
        self.assertEqual(len(self.fake.steps()), 1)
        self.assertEqual(self.fake.steps()[0][:2], ["./gradlew", "assembleDebug"])
        self.assertEqual(self.result()["framework"], "native")


class FindingTheApk(Base):
    def test_the_apk_is_found_by_glob_and_must_be_exactly_one(self):
        self.fake.apks = []
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("no apk", err.lower())
        self.fake.apks = [("app/build/outputs/apk/release/app-release.apk", APK_BYTES), ("app/build/outputs/apk/release/app-other-release.apk", APK_BYTES)]
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("2 apk", err.lower())
        self.nothing_written()
        self.fake.apks = [("app/build/outputs/apk/release/whatever-name.apk", APK_BYTES)]                 # the name is not the contract
        self.build()
        self.assertEqual(self.result()["package"], APP)

    def test_a_release_apk_that_gradle_did_not_sign_is_refused_with_the_way_out(self):          # final fix wave B3: the project's release build type has a keystore of its own
        self.fake.apks = [("app/build/outputs/apk/release/app-release-unsigned.apk", APK_BYTES)]
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("unsigned", err)
        self.assertIn("--apk", err)
        self.nothing_written()

    def test_only_expo_and_react_native_are_release_builds(self):
        self.assertEqual({f: build_app.android_variant(f) for f in ("expo", "react-native", "flutter", "native")},
                         {"expo": "release", "react-native": "release", "flutter": "debug", "native": "debug"})
        for framework, rel in (("expo", "."), ("react-native", "."), ("flutter", "."), ("native", ".")):
            project = build_app.Project(framework, rel, None if framework == "flutter" else ("." if framework == "native" else "android"))
            folder = project.apk_place()[0]
            self.assertIn("/apk/release" if framework in ("expo", "react-native") else ("/apk/debug" if framework == "native" else "flutter-apk"), folder)
            words = [w for step in build_app.plan(project) for w in step.argv]
            self.assertEqual("assembleRelease" in words, framework in ("expo", "react-native"), framework)
            self.assertEqual("assembleDebug" in words, framework == "native", framework)
            self.assertEqual("--debug" in words, framework == "flutter", framework)

    def test_an_apk_that_is_a_link_is_refused(self):
        self.fake.apks = [("app/build/outputs/apk/release/app-release.apk", "->" + str(self.user_home / "id_demo"))]
        (self.user_home / "id_demo").write_text("a private key", encoding="utf-8")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.nothing_written()

    def test_an_apk_of_another_package_is_refused_after_a_build_too(self):
        self.fake.package = OTHER
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.nothing_written()
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_an_unsupported_framework_and_a_missing_detection_are_refusals(self):
        self.write_surfaces("capacitor", path=".")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("--apk", err)
        (self.root / ".deep-qa/cache/surfaces.json").unlink()
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("detect.py", err)
        self.assertEqual(self.fake.steps(), [])

    def test_a_project_folder_that_leaves_the_copy_is_refused(self):
        for bad in ("..", "../x", "/etc", "a/../..", "a\nb"):
            self.write_surfaces("expo", path=bad)
            code, _out, err = self.main("build-android-debug", "--run", self.run_id)
            self.assertEqual(code, 4, (bad, err))
        self.assertEqual(self.fake.steps(), [])


# ---------------------------------------------------------------- the choice of the app

class TheApp(Base):
    def test_the_device_of_the_run_decides_the_app(self):
        dev = devstate.Device("local-kvm", "emulator-5554", 35, 5037, APP, None, None, [], None)
        devstate.save(self.root, self.run_id, dev)
        self.build()
        self.assertEqual(self.result()["package"], APP)
        scope = (self.root / ".deep-qa/scope.yml").read_text(encoding="utf-8")
        (self.root / ".deep-qa/scope.yml").write_text(scope.replace("targets:", "targets:\n  - id: other-app\n    kind: app\n    match: %s\n    env: local\n"
                                                                    "    classes: [observe, mutate]\n    platform: android\n    backends: []\n" % OTHER, 1), encoding="utf-8")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)       # two targets, but the device already says which
        self.assertEqual(code, 0, err)
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--app", "other-app")
        self.assertEqual(code, 2, err)
        code, _out, err = self.main("preflight", "--run", self.run_id, "--app", "other-app")
        self.assertEqual(code, 2, err)

    def test_several_android_targets_need_app_and_none_is_exit_4(self):
        scope = (self.root / ".deep-qa/scope.yml").read_text(encoding="utf-8")
        (self.root / ".deep-qa/scope.yml").write_text(scope.replace("targets:", "targets:\n  - id: other-app\n    kind: app\n    match: %s\n    env: local\n"
                                                                    "    classes: [observe, mutate]\n    platform: android\n    backends: []\n" % OTHER, 1), encoding="utf-8")
        for command in ("build-android-debug", "preflight"):
            code, _out, err = self.main(command, "--run", self.run_id)
            self.assertEqual(code, 2, err)
            self.assertIn("--app", err)
        code, _out, err = self.main("preflight", "--run", self.run_id, "--app", "no-such-target")
        self.assertEqual(code, 2, err)
        (self.root / ".deep-qa/scope.yml").write_text(draft_text({"project": "acme-shop", "surfaces": [{"surface": "web", "path": "web"}]}), encoding="utf-8")
        code, _out, err = self.main("preflight", "--run", self.run_id)
        self.assertEqual(code, 4, err)

    def test_usage_errors(self):
        for args in (("build-android-debug",), ("preflight", "--run", "not-a-run"), ("build-android-debug", "--run", self.run_id, "--where", "elsewhere"),
                     ("build-android-debug", "--run", self.run_id, "--where", "lease:"), ("build-android-debug", "--run", self.run_id, "--where", "lease:a b")):
            code, _out, err = self.main(*args)
            self.assertEqual(code, 2, (args, err))


# ---------------------------------------------------------------- the preflight

class Preflight(Base):
    def rows(self, text):
        return {line.split(":")[0].split(None, 1)[1].strip(): line.split()[0] for line in text.splitlines() if line.startswith(("ok", "WARN", "FAIL"))}

    def test_a_good_machine_passes_with_one_warning_about_the_licences(self):
        text = self.preflight()
        rows = self.rows(text)
        for name in ("project", "android sdk", "jdk", "platform", "aapt2", "node", "free disk"):
            self.assertEqual(rows[name], "ok", text)
        self.assertEqual(rows["licences"], "WARN", text)                           # the pinned install writes none, on purpose: reported, never accepted
        self.assertEqual(self.fake.steps(), [])
        self.assertFalse((self.sdk() / "licenses").exists())

    def test_preflight_names_each_missing_prerequisite(self):
        sdk = self.sdk()
        (sdk / "cmdline-tools/latest/bin/sdkmanager").unlink()
        self.assertIn("sdkmanager", self.check_fail("android sdk"))
        (sdk / "cmdline-tools/latest/bin/sdkmanager").write_text("x", encoding="utf-8")
        jdk = provision.java_home(LOCK, self.environ)
        (jdk / "bin/java").unlink()
        (jdk / "release").unlink()
        self.assertIn("temurin-jdk", self.check_fail("jdk"))                       # no pinned JDK and none of the user's
        (jdk / "bin/java").write_text("x", encoding="utf-8")
        (jdk / "release").write_text('JAVA_VERSION="17.0.21"\n', encoding="utf-8")
        (sdk / "platforms/android-35").rmdir()
        self.assertIn("35", self.check_fail("platform"))
        (sdk / "platforms/android-35").mkdir()
        (sdk / "build-tools/36.0.0/aapt2").unlink()
        self.assertIn("provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0", self.check_fail("aapt2"))
        (sdk / "build-tools/36.0.0/aapt2").write_text("x", encoding="utf-8")
        self.fake.free = 9 * GIB
        self.assertIn("10", self.check_fail("free disk"))
        self.fake.free = 10 * GIB
        self.assertEqual(self.rows(self.preflight())["free disk"], "ok")
        del self.fake.on_path["npm"]
        self.assertEqual(self.rows(self.preflight())["node"], "ok")                   # the pinned Node steps in when the user's is not whole
        node = provision.release_target("node", LOCK, self.environ) / "bin/node"
        node.unlink()
        self.assertIn("node", self.check_fail("node"))

    def check_fail(self, name):
        text = self.preflight(expect=4)
        self.assertEqual(self.rows(text)[name], "FAIL", text)
        return "\n".join(line for line in text.splitlines() if line.startswith("FAIL") and name in line)

    def test_the_platform_is_the_one_the_project_compiles_against(self):
        self.write_surfaces("native-android")
        for rel, text in FILES["native-android"].items():
            self.put(rel, text)
        self.put("app/build.gradle", GRADLE_BUILD.replace("compileSdk 35", "compileSdk = 36"))
        self.commit()
        self.assertIn("36", self.check_fail("platform"))
        self.put("app/build.gradle", GRADLE_BUILD.replace("compileSdk 35", "compileSdkVersion rootProject.ext.compileSdkVersion"))
        self.commit()
        self.assertEqual(self.rows(self.preflight())["platform"], "ok")             # not a number: any installed platform will do for the check

    def test_the_preflight_reads_the_commit_that_is_built_not_the_working_tree(self):
        self.write_surfaces("native-android")
        for rel, text in FILES["native-android"].items():
            self.put(rel, text)
        self.commit()
        self.put("app/build.gradle", GRADLE_BUILD.replace("compileSdk 35", "compileSdk = 36"))             # not committed
        self.put("gradle/wrapper/gradle-wrapper.properties", WRAPPER + "distributionSha256Sum=" + "0" * 64 + "\n")
        rows = self.rows(self.preflight())
        self.assertEqual((rows["platform"], rows["gradle wrapper"]), ("ok", "WARN"))                       # HEAD says 35 and no checksum
        self.commit()
        rows = self.rows(self.preflight(expect=4))
        self.assertEqual((rows["platform"], rows["gradle wrapper"]), ("FAIL", "ok"))
        self.put("app/build.gradle", GRADLE_BUILD)
        self.assertEqual(self.rows(self.preflight(expect=4))["platform"], "FAIL")                          # an uncommitted fix is not seen either

    def test_a_wrapper_without_a_distribution_checksum_is_a_warning(self):
        self.write_surfaces("react-native")
        for rel, text in FILES["react-native"].items():
            self.put(rel, text)
        self.commit()
        text = self.preflight()                                                    # warned, never fixed, exit 0
        self.assertEqual(self.rows(text)["gradle wrapper"], "WARN", text)
        self.assertIn("distributionSha256Sum", text)
        self.assertEqual((self.root / "android/gradle/wrapper/gradle-wrapper.properties").read_text(encoding="utf-8"), WRAPPER)
        self.put("android/gradle/wrapper/gradle-wrapper.properties", WRAPPER + "distributionSha256Sum=" + "0" * 64 + "\n")
        self.commit()
        self.assertEqual(self.rows(self.preflight())["gradle wrapper"], "ok")

    def test_the_wrapper_warning_reaches_build_json_for_an_expo_prebuild_too(self):
        self.build()
        self.assertTrue([w for w in self.result()["warnings"] if "distributionSha256Sum" in w])
        self.assertTrue([w for w in self.result()["warnings"] if "licence" in w])

    def test_a_failed_preflight_stops_the_build_and_prints_the_rows(self):
        (self.sdk() / "cmdline-tools/latest/bin/sdkmanager").unlink()
        code, out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("FAIL android sdk", out + err)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [])      # no copy was made
        self.nothing_written()

    def test_the_users_sdk_is_the_one_that_is_looked_at_when_ANDROID_HOME_is_set(self):
        sdk, jdk = self.install_user_sdk()
        text = self.main("preflight", "--run", self.run_id, environ=dict(self.environ, ANDROID_HOME=str(sdk)))[1]
        self.assertIn("user SDK", text)
        self.assertEqual(self.rows(text)["android sdk"], "ok", text)
        self.assertEqual(self.rows(text)["licences"], "ok", text)                    # the user's SDK has a licence file
        (sdk / "cmdline-tools/latest/bin/sdkmanager").unlink()
        code, out, err = self.main("preflight", "--run", self.run_id, environ=dict(self.environ, ANDROID_HOME=str(sdk)))
        self.assertEqual(code, 4, err)
        self.assertNotIn("install --tool android-sdk --yes", out)                    # the pinned install is no cure for the user's own SDK
        self.assertNotIn(str(sdk), out + err)


# ---------------------------------------------------------------- a lease

class Remote(Base):
    def setUp(self):
        super().setUp()
        self.plant_lease()

    def build_remote(self, *extra, expect=0):
        return self.build("--where", "lease:lease-one", *extra, expect=expect)

    def test_a_remote_build_ships_git_archive_and_fetches_the_apk_with_its_sha256(self):
        out, err = self.build_remote()
        pipes = [e for e in self.fake.timeline if e[0] == "pipe"]
        self.assertEqual(len(pipes), 1)
        self.assertEqual(pipes[0][1], ["git", "-c", "core.fsmonitor=false", "archive", "HEAD"])
        consumer = pipes[0][2]
        self.assertEqual(consumer[0], "ssh")
        self.assertEqual(consumer[consumer.index("-F") + 1], os.devnull)              # a lease is reached under -F /dev/null
        script = consumer[-1]
        self.assertIn("deepqa-build-%s" % self.run_id, script)
        self.assertIn("tar -x", script)
        self.assertLess(script.index("tar -x"), script.index(".deep-qa"))             # the state folder is removed on the lease right after extraction
        self.assertEqual(self.fake.steps(), [])                                       # nothing is built here
        scripts = self.fake.ssh_scripts()
        self.assertTrue(all('export PATH="$HOME"/.cache/deep-qa/tools/node/' in script for script in scripts))     # the pinned node is on the lease's PATH
        order = [next(i for i, s in enumerate(scripts) if needle in s) for needle in ("npm ci --ignore-scripts", "expo prebuild", "gradlew assembleRelease", "sha256sum")]
        self.assertEqual(order, sorted(order))
        for script in scripts:
            if "gradlew" in script:
                self.assertIn("ORG_GRADLE_PROJECT_android.builder.sdkDownload=false", script)
                self.assertIn("-Dorg.gradle.daemon=false", script)
                self.assertIn("env -i", script)                                       # an allow-listed environment, not the login's
                self.assertIn("timeout -k", script)
        fetch = next(e for e in self.fake.timeline if e[0] == "fetch")
        self.assertEqual(fetch[1][0], "ssh")
        self.assertIn("head -c", fetch[1][-1])
        self.assertIn("deepqa-build-%s" % self.run_id, fetch[1][-1])
        result = self.result()
        self.assertEqual((result["where"], result["sdk"], result["package"]), ("lease:lease-one", "pinned", APP))
        self.assertEqual(result["sha256"], hashlib.sha256(APK_BYTES).hexdigest())
        self.assertEqual((self.mobile() / "app.apk").read_bytes(), APK_BYTES)
        self.assertIn("rm -rf", scripts[-1])                                          # the folder on the lease is removed afterwards
        self.assertIn("deepqa-build-%s" % self.run_id, scripts[-1])

    def test_a_checksum_mismatch_exits_5_and_writes_nothing(self):
        self.fake.fetched = APK_BYTES + b"tampered"
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 5, err)
        self.nothing_written()
        self.assertIn("rm -rf", self.fake.ssh_scripts()[-1])                           # still cleaned up
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_the_host_the_address_and_the_login_never_reach_an_output(self):
        self.fake.remote_codes["gradlew"] = 1
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("log tail", err)                                                 # the tail of the log is shown ...
        for secret in (LEASED_HOST, LEASE_USER):
            self.assertNotIn(secret, out + err)                                        # ... with the host and the login masked
            self.assertNotIn(secret, self.everything_written())
        self.assertIn("gradle", err)
        self.assertIn("exit 1", err)

    def test_a_successful_remote_build_leaks_nothing_either(self):
        out, err = self.build_remote()
        for secret in (LEASED_HOST, LEASE_USER):
            self.assertNotIn(secret, out + err)
            self.assertNotIn(secret, self.everything_written())
            self.assertNotIn(secret, (self.mobile() / "build.json").read_text(encoding="utf-8"))

    def test_a_short_login_is_masked_too(self):
        self.plant_lease(user="bob")
        self.fake.remote_codes["gradlew"] = 1
        self.fake.remote_out["gradlew"] = "downloading for bob at %s\n" % LEASED_HOST
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertNotIn("bob", out + err)
        self.assertNotIn(LEASED_HOST, out + err)
        self.assertEqual(build_app.mask_lease("bob and bobby and %s" % LEASED_HOST, ["bob", LEASED_HOST]), "*** and bobby and ***")

    def test_the_script_that_ships_the_project_to_the_lease_checks_that_the_state_folder_is_gone(self):          # final fix wave C6
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 0, err)
        pipes = [e for e in self.fake.timeline if e[0] == "pipe"]
        script = pipes[0][2][-1]
        self.assertIn('rm -rf -- "$HOME/deepqa-build-%s/.deep-qa" && test ! -e "$HOME/deepqa-build-%s/.deep-qa"' % (self.run_id, self.run_id), script)

    def test_a_remote_step_past_its_timeout_exits_124(self):
        self.fake.remote_codes["npm ci"] = 124
        self.fake.remote_elapsed["npm ci"] = 1300
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 124, err)
        self.assertIn("step install ran past", err)
        self.assertIn("rm -rf", self.fake.ssh_scripts()[-1])

    def test_on_a_lease_the_clock_decides_between_a_kill_and_a_timeout(self):
        self.fake.remote_codes["gradlew"] = 137                                          # an out-of-memory kill, long before the limit
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("killed (out of memory or stopped)", err)
        self.assertIn("gradle assembleRelease", err)
        self.assertNotIn("time limit", err)
        self.fake.remote_elapsed["gradlew"] = 3700                                       # `timeout -k` ended the step with a KILL after the limit
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 124, err)
        self.assertIn("time limit", err)
        self.fake.remote_codes["gradlew"] = 255                                          # ssh itself failed: neither
        self.fake.remote_elapsed["gradlew"] = 1
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertNotIn("killed", err)
        self.assertNotIn("time limit", err)

    def test_a_failed_copy_to_the_lease_is_exit_4_and_the_folder_is_still_removed(self):
        self.fake.remote_codes["tar -x"] = 255
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("rm -rf", self.fake.ssh_scripts()[-1])
        self.assertNotIn(LEASED_HOST, err)

    def test_the_apk_on_the_lease_must_be_exactly_one(self):
        self.fake.remote_apks = []
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.fake.remote_apks = ["a-debug.apk", "b-debug.apk"]
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.nothing_written()

    def test_the_remote_preflight_names_what_the_lease_lacks(self):
        for key, value, needle in (("sdkmanager", "0", "sdkmanager"), ("java", 'openjdk version "21.0.4" 2026-07-16', "17"), ("platforms", "", "35"),
                                   ("free_kb", str(9 * 1024 * 1024), "10"), ("node", "0", "node")):
            self.fake.facts = {**Fake(self, "expo", self.root).facts, key: value}
            code, out, err = self.main("preflight", "--run", self.run_id, "--where", "lease:lease-one")
            self.assertEqual(code, 4, (key, out, err))
            self.assertIn(needle, "\n".join(l for l in (out + err).splitlines() if l.startswith("FAIL")), key)
            for secret in (LEASED_HOST, LEASE_USER):
                self.assertNotIn(secret, out + err)
        self.fake.facts = Fake(self, "expo", self.root).facts
        self.assertEqual(self.main("preflight", "--run", self.run_id, "--where", "lease:lease-one")[0], 0)

    def test_aapt2_is_needed_on_the_agent_machine_for_a_remote_build_too(self):
        (self.sdk() / "build-tools/36.0.0/aapt2").unlink()
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0", out + err)
        self.assertEqual([e for e in self.fake.timeline if e[0] in ("pipe", "fetch")], [])

    def test_a_lease_of_another_run_or_a_missing_lease_is_refused(self):
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:nothing")
        self.assertEqual(code, 2, err)
        self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [])

    def test_the_hosts_tool_paths_are_linux_x86_64_whatever_this_machine_is(self):
        def computed():
            return kvm.remote_env(LOCK), build_app.Lease(self.root, self.run_id, "lease-one", self.environ, LOCK).prefix, provision.mobile_env(LOCK, {"HOME": "<home>"})["JAVA_HOME"]

        def on(system, machine):
            return mock.patch.multiple(provision.platform, system=lambda: system, machine=lambda: machine)
        with on("Linux", "x86_64"):
            linux = computed()
        with on("Darwin", "arm64"):
            mac = computed()
        self.assertNotEqual(linux[2], mac[2])                                       # this machine's own JDK folder does follow its platform ...
        self.assertEqual(mac[:2], linux[:2])                                        # ... the host's never does
        self.assertNotIn("Contents/Home", mac[0])
        self.assertIn("node-v24.24.0-linux-x64", mac[1])
        with on("Linux", "aarch64"):
            self.assertEqual(computed()[:2], linux[:2])

    def test_the_remote_folder_name_is_checked_against_the_run_id_pattern(self):
        self.assertEqual(build_app.remote_dir(self.run_id), "deepqa-build-" + self.run_id)
        for bad in ("../x", "20261210-101500-abcd; rm -rf ~", "x", ""):
            with self.assertRaises(ValueError):
                build_app.remote_dir(bad)


CATALOG = (FIXTURES / "android" / "live" / "libs.versions.toml").read_text(encoding="utf-8")


MANAGERS = FIXTURES / "android" / "managers"
NO_LOCKFILE_TEXT = "no lockfile in the commit that is built: commit one (the plugin never makes one: it would build other versions than yours)"


class DetectingTheManager(unittest.TestCase):
    """Plan 6 task 12 (B1): the package manager comes from the lockfile that the commit holds, in the project's folder or the nearest one above it."""

    def detect(self, rel, files, **kw):
        return build_app.detect_manager(rel, lambda path: path in files, lambda path: files.get(path, ""), **kw)

    def test_detects_pnpm_yarn_and_npm_from_the_lockfile_in_the_folder_or_above_it(self):
        pnpm = (MANAGERS / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8")
        yarn = (MANAGERS / "yarn-classic/yarn.lock").read_text(encoding="utf-8")
        cases = [
            (".", {"pnpm-lock.yaml": pnpm}, ("pnpm", ".", "pnpm-lock.yaml")),
            (".", {"yarn.lock": yarn}, ("yarn", ".", "yarn.lock")),
            (".", {"package-lock.json": "{}"}, ("npm", ".", "package-lock.json")),
            (".", {"npm-shrinkwrap.json": "{}"}, ("npm", ".", "npm-shrinkwrap.json")),
            ("apps/shop", {"apps/shop/pnpm-lock.yaml": pnpm}, ("pnpm", "apps/shop", "pnpm-lock.yaml")),                          # in the project's own folder
            ("apps/shop", {"pnpm-lock.yaml": pnpm}, ("pnpm", ".", "pnpm-lock.yaml")),                                           # a workspace keeps one at its root
            ("apps/shop", {"apps/yarn.lock": yarn}, ("yarn", "apps", "yarn.lock")),                                              # any folder between
            ("apps/shop", {"package-lock.json": "{}", "apps/shop/yarn.lock": yarn}, ("yarn", "apps/shop", "yarn.lock")),        # the nearest one decides
        ]
        for rel, files, wanted in cases:
            with self.subTest(rel=rel, files=sorted(files)):
                found = self.detect(rel, files)
                self.assertEqual((found.name, found.folder, found.lockfile), wanted)
        self.assertEqual(self.detect(".", {"pnpm-lock.yaml": pnpm}).lock_version, "9.0")
        self.assertEqual(self.detect(".", {"package-lock.json": "{}", "npm-shrinkwrap.json": "{}"}).name, "npm")                  # the two npm files are one manager

    def test_the_package_manager_field_is_read_from_the_nearest_package_json(self):
        pnpm = (MANAGERS / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8")
        files = {"pnpm-lock.yaml": pnpm, "package.json": '{"packageManager": "pnpm@10.4.0+sha512.abcdef"}', "apps/shop/package.json": '{"name": "shop"}'}
        found = self.detect("apps/shop", files)
        self.assertEqual(found.declared, ("pnpm", "10.4.0"))                                       # the hash after `+` is not part of the version
        self.assertEqual(self.detect("apps/shop", {**files, "apps/shop/package.json": '{"packageManager": "yarn@1.22.19"}'}).declared, ("yarn", "1.22.19"))
        self.assertEqual(self.detect(".", {"pnpm-lock.yaml": pnpm, "package.json": "not json"}).declared, ("", ""))


class SelectingThePin(unittest.TestCase):
    """Which pinned pnpm builds an app: the project's own major when it is pinned, else the newest pin whose `reads` covers the lockfile."""

    def pick(self, declared, lock_version="9.0", lock=LOCK, name="pnpm"):
        manager = build_app.Manager(name, ".", name + "-lock.yaml", lock_version, declared)
        return build_app.select_pin(manager, lock)

    def lock_with(self, reads_10, reads_11):
        import copy
        lock = copy.deepcopy(LOCK)
        lock["tools"]["pnpm-10"]["reads"] = reads_10
        lock["tools"]["pnpm-11"]["reads"] = reads_11
        return lock

    def test_the_node_in_use_decides_among_the_pins_that_read_the_lockfile(self):
        for node, declared, want in (((20, 11, 0), ("", ""), ("pnpm-10", "fallback", "")), ((20, 11, 0), ("pnpm", "9.15.9"), ("pnpm-10", "fallback", "")),
                                     ((22, 12, 9), ("", ""), ("pnpm-10", "fallback", "")), ((22, 13, 0), ("", ""), ("pnpm-11", "fallback", "")),
                                     ((18, 12, 0), ("pnpm", "10.4.0"), ("pnpm-10", "project-pin", "")), ((24, 24, 0), ("pnpm", "10.4.0"), ("pnpm-10", "project-pin", "")),
                                     ((20, 11, 0), ("pnpm", "11.2.1"), ("", "", "needs Node")), ((18, 11, 9), ("", ""), ("", "", "needs Node")), ((16, 20, 2), ("pnpm", "10.1.0"), ("", "", "needs Node"))):
            with self.subTest(node=node, declared=declared):
                manager, error = build_app.select_pin(build_app.Manager("pnpm", ".", "pnpm-lock.yaml", "9.0", declared), LOCK, node)
                self.assertEqual((manager.tool, manager.why), want[:2])
                self.assertTrue(want[2] in error and (error != "" or want[2] == ""), error)
                if error:
                    self.assertIn("%d.%d.%d" % node, error)
                else:
                    self.assertEqual(manager.node, "%d.%d.%d" % node)

    def test_without_a_known_node_nothing_is_held_against_a_pin(self):
        manager, error = build_app.select_pin(build_app.Manager("pnpm", ".", "pnpm-lock.yaml", "9.0"), LOCK, None)
        self.assertEqual((error, manager.tool, manager.node), ("", "pnpm-11", ""))

    def test_the_node_version_text_is_read_from_node_version_output(self):
        self.assertEqual(build_app.node_version_of("v20.11.0\n"), (20, 11, 0))
        self.assertEqual(build_app.node_version_of("v22.13.1"), (22, 13, 1))
        for text in ("", "node: not found", "garbage", "v20"):
            self.assertIsNone(build_app.node_version_of(text), text)

    def test_a_pre_release_or_nightly_node_is_read_as_its_release(self):                                 # plan 6 minors M1 (L370)
        self.assertEqual(build_app.node_version_of("v22.13.0-rc.1"), (22, 13, 0))
        self.assertEqual(build_app.node_version_of("v24.0.0-nightly20261201abc\n"), (24, 0, 0))
        self.assertEqual(build_app.node_version_of("v22.13.0+build.5"), (22, 13, 0))
        for text in ("v22.13.0 rc", "v22.13-rc.1", "v22.13.0-rc 1", "node v22.13.0-rc.1", "garbage-v22.13.0"):
            self.assertIsNone(build_app.node_version_of(text), text)                                   # a suffix with a space, no patch number, or garbage is still no version

    def test_the_project_pin_of_a_pinned_major_is_used(self):
        for declared, tool, why in ((("pnpm", "10.4.0"), "pnpm-10", "project-pin"), (("pnpm", "11.2.1"), "pnpm-11", "project-pin"),
                                    (("pnpm", "9.15.9"), "pnpm-11", "fallback"), (("pnpm", "12.0.1"), "pnpm-11", "fallback"), (("", ""), "pnpm-11", "fallback"),
                                    (("yarn", "1.22.19"), "pnpm-11", "fallback")):
            with self.subTest(declared=declared):
                manager, error = self.pick(declared)
                self.assertEqual((error, manager.tool, manager.why, manager.version), ("", tool, why, LOCK["tools"][tool]["version"]))
                self.assertEqual(manager.name, "pnpm")

    def test_a_pin_that_does_not_read_the_lockfile_gives_way_to_one_that_does_and_none_is_an_error(self):
        lock = self.lock_with(["9.0"], ["9.0", "10.0"])
        manager, error = self.pick(("pnpm", "10.1.0"), "10.0", lock)                                  # the project's pin cannot read its own lockfile: the 11 pin can
        self.assertEqual((error, manager.tool, manager.why), ("", "pnpm-11", "fallback"))
        manager, error = self.pick(("pnpm", "10.1.0"), "9.0", lock)
        self.assertEqual((error, manager.tool, manager.why), ("", "pnpm-10", "project-pin"))
        manager, error = self.pick(("", ""), "11.0", lock)
        self.assertEqual(manager.tool, "")
        for text in ("11.0", LOCK["tools"]["pnpm-10"]["version"], LOCK["tools"]["pnpm-11"]["version"], "9.0, 10.0"):
            self.assertIn(text, error)                                                                # the lockfile's version and what each pin reads
        self.assertNotEqual(self.pick(("", ""), "", LOCK)[1], "")                                      # a lockfile that names no version is read by no pin

    def test_yarn_and_npm_have_one_pin_or_none(self):
        manager, error = self.pick(("yarn", "1.22.22"), "", LOCK, "yarn")
        self.assertEqual((error, manager.tool, manager.version, manager.why), ("", "yarn", LOCK["tools"]["yarn"]["version"], "project-pin"))
        manager, error = self.pick(("", ""), "", LOCK, "yarn")
        self.assertEqual((error, manager.why), ("", "fallback"))
        manager, error = self.pick(("npm", "10.9.0"), "", LOCK, "npm")
        self.assertEqual((error, manager.tool, manager.version, manager.why), ("", "", "", ""))      # npm comes with Node: nothing is pinned or recorded


class Managers(Base):
    """The `install` step by the project's own lockfile, for pnpm and yarn classic as well as npm; nothing is fetched and no lockfile is made."""

    def use_tree(self, tree, *, field=None, drop_npm=True):
        if drop_npm:
            git(self.root, "rm", "-q", "-f", "package-lock.json")
        for source in (MANAGERS / tree).iterdir():
            if source.name != "package.json":
                shutil.copy(str(source), str(self.root / source.name))
        if field is not None:
            self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}, "packageManager": field}))
        self.commit()

    def install_manager(self, tool):
        """The pinned manager of lock entry `tool` (`pnpm-10`, `pnpm-11`, `yarn`), as the stand-in script under the executable's own name."""
        entry = LOCK["tools"][tool]
        exe = next(iter(entry["packages"]))
        directory = provision.install_dir(tool, LOCK, self.environ)
        (directory / "node_modules/.bin").mkdir(parents=True)
        shutil.copy(str(MANAGERS / "fake-manager.sh"), str(directory / "node_modules/.bin" / exe))
        (directory / "node_modules/.bin" / exe).chmod(0o755)
        provision._write_marker(directory, tool, entry)
        return directory / "node_modules/.bin"

    def rows(self, text):
        return {line.split(":")[0].split(None, 1)[1].strip(): line.split()[0] for line in text.splitlines() if line.startswith(("ok", "WARN", "FAIL"))}

    def test_pnpm_install_step_uses_frozen_lockfile_ignore_scripts_and_a_store_inside_the_scratch_folder(self):
        self.use_tree("pnpm")
        self.install_manager("pnpm-11")
        self.build()
        steps = self.fake.steps()
        self.assertEqual(steps[0][:5], ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts", "--store-dir"])
        self.assertEqual(len(steps[0]), 6)
        store = Path(steps[0][5])
        self.assertTrue(store.is_relative_to(self.tmp), store)                                   # in the scratch folder, which is removed afterwards ...
        self.assertFalse(store.is_relative_to(Path(self.fake.step_cwds[0])), store)             # ... and never in the copy of the project
        self.assertEqual(store.name, "pnpm-store")
        self.assertEqual(steps[1][0], "node_modules/.bin/expo")                                  # the other steps are the ones they were
        self.assertEqual(Path(self.fake.step_cwds[0]), Path(self.fake.step_cwds[1]))
        self.assertEqual(self.fake.step_envs[0]["pnpm_config_pm_on_fail"], "ignore")             # pnpm is not to fetch the version the package.json names
        self.assertNotIn("pnpm_config_pm_on_fail", self.fake.step_envs[1])
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.assertEqual(self.result()["manager"], "pnpm")
        self.assertNotIn(str(self.tmp), json.dumps(self.result()))                               # the name only, no path

    def test_pnpm_10_gets_its_own_switches_and_not_the_one_of_pnpm_11(self):                       # plan 6 minors M1 (L363)
        self.use_tree("pnpm", field="pnpm@10.4.0")
        self.install_manager("pnpm-10")
        self.build()
        self.assertEqual(self.result()["manager_version"], LOCK["tools"]["pnpm-10"]["version"])
        env = self.fake.step_envs[0]
        self.assertEqual(env["npm_config_manage_package_manager_versions"], "false")
        self.assertEqual(env["pnpm_config_manage_package_manager_versions"], "false")
        self.assertNotIn("pnpm_config_pm_on_fail", env)
        self.assertNotIn("pnpm_config_manage_package_manager_versions", self.fake.step_envs[1])        # the other steps do not get them

    def move_the_project_to(self, folder):
        for rel in ("package.json", "app.json"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            git(self.root, "mv", rel, folder + "/" + rel)
        self.write_surfaces("expo", path=folder)

    def test_a_workspace_that_hoists_expo_to_the_lockfile_folder_runs_the_root_binary(self):        # plan 6 minors M1 (L358)
        self.move_the_project_to("apps/shop")
        self.commit()
        original = self.fake.step

        def hoisted(argv, env, cwd, timeout, log):
            code = original(argv, env, cwd, timeout, log)
            if self.fake.name_of([str(w) for w in argv]) == "install":
                (Path(cwd) / "apps/shop/node_modules/.bin/expo").unlink()                               # only the root holds it, as npm leaves a hoisted package
            return code
        with mock.patch.object(build_app, "STEP", hoisted):
            self.build()
        steps = self.fake.steps()
        self.assertEqual(steps[1], ["../../node_modules/.bin/expo", "prebuild", "--platform", "android", "--no-install"])
        self.assertEqual(Path(self.fake.step_cwds[1]), Path(self.fake.step_cwds[0]) / "apps/shop")
        self.assertTrue((Path(self.fake.step_cwds[1]) / steps[1][0]).resolve().is_relative_to(Path(self.fake.step_cwds[0]).resolve()))
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_a_workspace_project_with_its_own_expo_runs_its_own_and_one_without_any_keeps_the_old_failure(self):
        self.move_the_project_to("apps/shop")
        self.commit()
        self.build()
        self.assertEqual(self.fake.steps()[1][0], "node_modules/.bin/expo")                          # both hold one: the project's own is first
        original = self.fake.step

        def nowhere(argv, env, cwd, timeout, log):
            code = original(argv, env, cwd, timeout, log)
            if self.fake.name_of([str(w) for w in argv]) == "install":
                for folder in ("apps/shop", "."):
                    (Path(cwd) / folder / "node_modules/.bin/expo").unlink()
            return code
        with mock.patch.object(build_app, "STEP", nowhere):
            self.build()
        self.assertEqual(self.fake.steps()[-2][0], "node_modules/.bin/expo")                         # none is executable: the project's own path is run, and fails as it always did

    def test_a_hoisted_binary_that_is_a_link_out_of_the_copy_is_not_chosen(self):
        outside = make_project(self, {"expo": "#!/bin/sh\n"})
        (outside / "expo").chmod(0o755)
        self.move_the_project_to("apps/shop")
        self.commit()
        original = self.fake.step

        def planted(argv, env, cwd, timeout, log):
            code = original(argv, env, cwd, timeout, log)
            if self.fake.name_of([str(w) for w in argv]) == "install":
                (Path(cwd) / "apps/shop/node_modules/.bin/expo").unlink()
                (Path(cwd) / "node_modules/.bin/expo").unlink()
                (Path(cwd) / "node_modules/.bin/expo").symlink_to(outside / "expo")
            return code
        with mock.patch.object(build_app, "STEP", planted):
            self.build()
        self.assertEqual(self.fake.steps()[1][0], "node_modules/.bin/expo")                          # the link leaves the copy: not picked, the project's own path is run

    def test_the_prebuild_step_names_where_expo_may_be_only_when_a_workspace_may_hoist_it(self):
        flat = build_app.Project("expo", ".", "android")
        nested = build_app.Project("expo", "apps/shop", "android")
        root = build_app.Manager("npm", ".", "package-lock.json")
        between = build_app.Manager("yarn", "apps", "yarn.lock")
        own = build_app.Manager("npm", "apps/shop", "package-lock.json")
        self.assertEqual(build_app.expo_bins(flat, root), ("node_modules/.bin/expo",))
        self.assertEqual(build_app.expo_bins(flat, None), ("node_modules/.bin/expo",))
        self.assertEqual(build_app.expo_bins(nested, root), ("node_modules/.bin/expo", "../node_modules/.bin/expo", "../../node_modules/.bin/expo"))      # each folder from the project up to the lockfile's
        self.assertEqual(build_app.expo_bins(nested, between), ("node_modules/.bin/expo", "../node_modules/.bin/expo"))      # up to the lockfile's folder and no further
        self.assertEqual(build_app.expo_bins(nested, own), ("node_modules/.bin/expo",))
        for manager, wanted in ((root, 3), (None, 0), (own, 0)):
            for steps in (build_app.plan(nested, manager, "/x"), build_app.ios_steps(nested, False, manager, "/x")):
                prebuild = next(step for step in steps if step.name == "expo prebuild")
                self.assertEqual((prebuild.argv[0], len(prebuild.bins)), ("node_modules/.bin/expo", wanted))
        deep = build_app.expo_bins(build_app.Project("expo", "apps/web/shop", "android"), root)
        self.assertEqual(deep, ("node_modules/.bin/expo", "../node_modules/.bin/expo", "../../node_modules/.bin/expo", "../../../node_modules/.bin/expo"))

    def test_the_install_runs_where_the_lockfile_is_and_the_later_steps_where_the_project_is(self):
        for rel in ("package.json", "app.json"):
            (self.root / "apps/shop").mkdir(parents=True, exist_ok=True)
            git(self.root, "mv", rel, "apps/shop/" + rel)
        self.use_tree("pnpm")
        self.write_surfaces("expo", path="apps/shop")
        self.install_manager("pnpm-11")
        self.build()
        copy = Path(self.fake.step_cwds[0])
        self.assertEqual(Path(self.fake.step_cwds[1]), copy / "apps/shop")
        self.assertEqual(self.fake.steps()[0][:2], ["pnpm", "install"])

    def test_yarn_classic_install_step_uses_frozen_lockfile_and_a_cache_inside_the_scratch_folder(self):
        self.use_tree("yarn-classic")
        self.install_manager("yarn")
        self.build()
        steps = self.fake.steps()
        self.assertEqual(steps[0][:6], ["yarn", "install", "--frozen-lockfile", "--ignore-scripts", "--non-interactive", "--cache-folder"])
        self.assertEqual(len(steps[0]), 7)
        cache = Path(steps[0][6])
        self.assertTrue(cache.is_relative_to(self.tmp), cache)
        self.assertEqual(cache.name, "yarn-cache")
        self.assertEqual(self.fake.step_envs[0]["SKIP_YARN_COREPACK_CHECK"], "1")
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.assertEqual(self.result()["manager"], "yarn")

    def test_npm_stays_what_it_was_and_records_its_name(self):
        self.build()
        self.assertEqual(self.fake.steps()[0], ["npm", "ci", "--ignore-scripts"])
        self.assertEqual(self.result()["manager"], "npm")
        self.assertNotIn("pnpm_config_pm_on_fail", self.fake.step_envs[0])

    def test_a_failed_install_names_the_step_and_still_removes_the_store(self):
        self.use_tree("pnpm")
        self.install_manager("pnpm-11")
        self.fake.codes["install"] = 1
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("step install failed (exit 1)", err)
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.nothing_written()

    def test_yarn_berry_exits_4_and_names_the_apk_option(self):
        self.use_tree("yarn-berry")
        self.install_manager("yarn")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("yarn Berry is not supported: build the APK yourself and pass --apk", err)
        self.assertEqual(self.fake.steps(), [])
        self.nothing_written()
        self.assertEqual(self.rows(self.preflight(expect=4))["package manager"], "FAIL")

    def test_two_lockfiles_exit_4_unless_package_manager_field_picks_one_and_a_disagreeing_field_is_a_warn(self):
        self.use_tree("two-lockfiles")
        self.install_manager("pnpm-11")
        self.install_manager("yarn")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("two lockfiles", err)
        self.assertIn("pnpm-lock.yaml", err)
        self.assertIn("yarn.lock", err)
        self.assertIn("packageManager", err)
        self.assertEqual(self.fake.steps(), [])
        self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}, "packageManager": "npm@10.9.0"}))
        self.commit()
        self.assertEqual(self.main("build-android-debug", "--run", self.run_id)[0], 4)                  # a field that names neither does not settle it
        self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}, "packageManager": "yarn@1.22.22"}))
        self.commit()
        self.build()
        self.assertEqual(self.fake.steps()[0][:2], ["yarn", "install"])                                  # the field picked one
        self.fake.timeline.clear()
        self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}, "packageManager": "pnpm@11.29.1"}))
        self.commit()
        self.build()
        self.assertEqual(self.fake.steps()[0][:2], ["pnpm", "install"])
        # one lockfile and a field that names another manager: the lockfile decides, the disagreement is a warning that names both
        git(self.root, "rm", "-q", "-f", "yarn.lock")
        self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}, "packageManager": "yarn@1.22.22"}))
        self.commit()
        text = self.preflight()
        self.assertTrue([line for line in text.splitlines() if line.startswith("ok   package manager")], text)
        warn = [line for line in text.splitlines() if line.startswith("WARN package manager")]
        self.assertEqual(len(warn), 1, text)
        self.assertIn("yarn@1.22.22", warn[0])
        self.assertIn("pnpm", warn[0])
        self.fake.timeline.clear()
        self.build()
        self.assertEqual(self.fake.steps()[0][:2], ["pnpm", "install"])
        self.assertTrue([w for w in self.result().get("warnings", []) if "yarn@1.22.22" in w])

    def package_manager_lines(self, text, status):
        return [line for line in text.splitlines() if line.startswith(status + " package manager")]

    def test_pnpm_10_in_package_manager_selects_the_10_pin(self):
        self.use_tree("pnpm", field="pnpm@10.4.0+sha512.abcdef")
        bin_10 = self.install_manager("pnpm-10")                                                   # only the 10 pin is installed: the 11 pin would be a missing-manager FAIL
        text = self.preflight()
        self.assertEqual(len(self.package_manager_lines(text, "ok  ")), 1, text)
        warn = self.package_manager_lines(text, "WARN")
        self.assertEqual(len(warn), 1, text)                                                       # a minor or patch difference is a warning, not a stop
        self.assertIn("10.4.0", warn[0])
        self.assertIn(LOCK["tools"]["pnpm-10"]["version"], warn[0])
        self.build()
        self.assertEqual(self.fake.steps()[0][:2], ["pnpm", "install"])
        self.assertEqual(self.fake.step_envs[0]["PATH"].split(os.pathsep)[0], str(bin_10))
        result = self.result()
        self.assertEqual((result["manager"], result["manager_version"], result["manager_why"]), ("pnpm", LOCK["tools"]["pnpm-10"]["version"], "project-pin"))

    def test_pnpm_11_in_package_manager_selects_the_11_pin(self):
        self.use_tree("pnpm", field="pnpm@%s" % LOCK["tools"]["pnpm-11"]["version"])
        bin_11 = self.install_manager("pnpm-11")
        text = self.preflight()
        self.assertEqual(self.package_manager_lines(text, "WARN"), [], text)                       # the project names the very version that is pinned
        self.build()
        self.assertEqual(self.fake.step_envs[0]["PATH"].split(os.pathsep)[0], str(bin_11))
        result = self.result()
        self.assertEqual((result["manager_version"], result["manager_why"]), (LOCK["tools"]["pnpm-11"]["version"], "project-pin"))

    def test_pnpm_9_in_package_manager_selects_the_newest_pinned_major_with_a_warn(self):
        self.use_tree("pnpm", field="pnpm@9.15.9")
        self.install_manager("pnpm-10")
        bin_11 = self.install_manager("pnpm-11")
        text = self.preflight()
        warn = self.package_manager_lines(text, "WARN")
        self.assertEqual(len(warn), 1, text)
        self.assertIn("9.15.9", warn[0])                                                           # both versions: the project's and the one used
        self.assertIn(LOCK["tools"]["pnpm-11"]["version"], warn[0])
        self.build()
        self.assertEqual(self.fake.step_envs[0]["PATH"].split(os.pathsep)[0], str(bin_11))
        result = self.result()
        self.assertEqual((result["manager_version"], result["manager_why"]), (LOCK["tools"]["pnpm-11"]["version"], "fallback"))
        self.assertTrue([w for w in result["warnings"] if "9.15.9" in w])

    def test_no_package_manager_field_selects_the_newest_pinned_major_without_a_warn(self):
        self.use_tree("pnpm")
        self.install_manager("pnpm-10")
        bin_11 = self.install_manager("pnpm-11")
        text = self.preflight()
        self.assertEqual(self.package_manager_lines(text, "WARN"), [], text)
        self.build()
        self.assertEqual(self.fake.step_envs[0]["PATH"].split(os.pathsep)[0], str(bin_11))
        result = self.result()
        self.assertEqual((result["manager"], result["manager_version"], result["manager_why"]), ("pnpm", LOCK["tools"]["pnpm-11"]["version"], "fallback"))

    def test_a_project_pin_that_equals_the_pinned_version_says_nothing_of_the_newest_pin_on_an_old_node(self):      # plan 6 minors M1 (L369)
        self.use_tree("pnpm", field="pnpm@%s" % LOCK["tools"]["pnpm-10"]["version"])
        self.fake.node_version = "v20.11.0"                                                         # pnpm 11 needs Node >= 22.13: it was passed over, but the project never asked for it
        self.install_manager("pnpm-10")
        text = self.preflight()
        self.assertEqual(self.package_manager_lines(text, "WARN"), [], text)
        self.assertNotIn("newest", text)
        self.build()
        self.assertEqual(self.result()["manager_why"], "project-pin")
        self.assertFalse([w for w in self.result()["warnings"] if "newest" in w])
        self.fake.timeline.clear()
        self.put("package.json", json.dumps({"name": "demo", "dependencies": {"expo": "58.1.2"}}))      # no field: the pin is the newest one that runs here, and that WARN stays
        self.commit()
        warn = self.package_manager_lines(self.preflight(), "WARN")
        self.assertEqual(len(warn), 1, warn)
        self.assertIn("newest", warn[0])

    def test_node_20_with_no_package_manager_field_falls_back_to_pnpm_10_with_a_warn_naming_both_versions(self):
        self.use_tree("pnpm")
        self.fake.node_version = "v20.11.0"                                                         # pnpm 11 needs Node >= 22.13: only the 10 pin is usable
        bin_10 = self.install_manager("pnpm-10")
        text = self.preflight()
        warn = self.package_manager_lines(text, "WARN")
        self.assertEqual(len(warn), 1, text)
        for needle in ("20.11.0", LOCK["tools"]["pnpm-11"]["version"], LOCK["tools"]["pnpm-11"]["node_min"], LOCK["tools"]["pnpm-10"]["version"]):
            self.assertIn(needle, warn[0])
        self.assertEqual(self.package_manager_lines(text, "FAIL"), [], text)
        self.build()
        self.assertEqual(self.fake.step_envs[0]["PATH"].split(os.pathsep)[0], str(bin_10))
        result = self.result()
        self.assertEqual((result["manager_version"], result["manager_why"], result["node_version"]), (LOCK["tools"]["pnpm-10"]["version"], "fallback", "20.11.0"))

    def test_node_20_with_pnpm_11_named_by_the_project_is_a_fail_row_and_exit_4_before_anything_is_copied(self):
        self.use_tree("pnpm", field="pnpm@11.2.1")
        self.fake.node_version = "v20.11.0"
        self.install_manager("pnpm-10")
        self.install_manager("pnpm-11")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        fail = self.package_manager_lines(err, "FAIL")
        self.assertEqual(len(fail), 1, err)
        for needle in ("20.11.0", LOCK["tools"]["pnpm-11"]["version"], "pnpm@11.2.1", LOCK["tools"]["pnpm-11"]["node_min"]):
            self.assertIn(needle, fail[0])
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [])

    def test_a_node_no_pin_runs_on_is_a_fail_row_and_exit_4(self):
        self.use_tree("pnpm")
        self.fake.node_version = "v16.20.2"
        self.install_manager("pnpm-10")
        self.install_manager("pnpm-11")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        fail = self.package_manager_lines(err, "FAIL")
        self.assertEqual(len(fail), 1, err)
        for needle in ("16.20.2", LOCK["tools"]["pnpm-10"]["version"], LOCK["tools"]["pnpm-10"]["node_min"], LOCK["tools"]["pnpm-11"]["version"], LOCK["tools"]["pnpm-11"]["node_min"]):
            self.assertIn(needle, fail[0])
        self.assertEqual(self.fake.steps(), [])

    def test_node_24_keeps_the_choices_and_the_record_names_the_node(self):
        self.use_tree("pnpm")
        self.install_manager("pnpm-10")
        self.install_manager("pnpm-11")
        for field, tool, why in ((None, "pnpm-11", "fallback"), ("pnpm@10.4.0", "pnpm-10", "project-pin"), ("pnpm@11.2.1", "pnpm-11", "project-pin")):
            with self.subTest(field=field):
                manifest = {"name": "demo", "dependencies": {"expo": "58.1.2"}}
                self.put("package.json", json.dumps({**manifest, "packageManager": field} if field else manifest))
                self.commit()
                self.build()
                result = self.result()
                self.assertEqual((result["manager_version"], result["manager_why"], result["node_version"]), (LOCK["tools"][tool]["version"], why, "24.24.0"))

    def test_an_unreadable_node_version_does_not_stop_a_build_and_is_not_recorded(self):
        self.use_tree("pnpm")
        self.fake.node_version = ""                                                                 # `node --version` fails: nothing to compare, the newest pin is used
        self.install_manager("pnpm-11")
        self.build()
        result = self.result()
        self.assertEqual(result["manager_version"], LOCK["tools"]["pnpm-11"]["version"])
        self.assertNotIn("node_version", result)

    def test_a_missing_pin_of_the_chosen_major_names_that_pins_install_command(self):
        self.use_tree("pnpm", field="pnpm@10.4.0")
        self.install_manager("pnpm-11")                                                            # the other major is there; the project's is not
        text = self.preflight(expect=4)
        fail = self.package_manager_lines(text, "FAIL")
        self.assertEqual(len(fail), 1, text)
        self.assertIn("provision.py install --tool pnpm-10", fail[0])
        self.assertEqual(self.fake.steps(), [])

    def test_yarn_records_its_version_and_why(self):
        self.use_tree("yarn-classic", field="yarn@1.22.19")
        self.install_manager("yarn")
        text = self.preflight()
        self.assertEqual(len(self.package_manager_lines(text, "WARN")), 1, text)
        self.build()
        result = self.result()
        self.assertEqual((result["manager"], result["manager_version"], result["manager_why"]), ("yarn", LOCK["tools"]["yarn"]["version"], "project-pin"))
        self.use_tree("yarn-classic", field="yarn@4.1.0", drop_npm=False)
        self.fake.timeline.clear()
        text = self.preflight()
        self.assertEqual(len(self.package_manager_lines(text, "WARN")), 1, text)                   # a Berry pin on a classic lockfile: the lockfile decides
        self.build()
        self.assertEqual(self.result()["manager_why"], "fallback")

    def test_no_lockfile_exits_4_and_nothing_is_installed_or_made(self):
        self.use_tree("none")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn(NO_LOCKFILE_TEXT, err)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(git(self.root, "status", "--porcelain", "--", ".", ":!.deep-qa").strip(), "")
        self.assertEqual([p.name for p in self.root.iterdir() if "lock" in p.name], [])                  # no lockfile was made, in the project or anywhere else
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.nothing_written()
        self.assertIn(NO_LOCKFILE_TEXT, self.preflight(expect=4))

    def test_a_missing_pinned_manager_is_a_fail_row_naming_the_install_command_and_never_runs_corepack_or_npx(self):
        self.use_tree("pnpm")
        text = self.preflight(expect=4)
        self.assertEqual(self.rows(text)["package manager"], "FAIL")
        self.assertIn("provision.py install --tool pnpm-11", text)
        code, _out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.steps(), [])
        self.nothing_written()
        everything = json.dumps(self.fake.timeline)
        self.assertNotIn("corepack", everything)
        self.assertNotIn("npx", everything)
        self.install_manager("pnpm-11")
        self.assertEqual(self.rows(self.preflight())["package manager"], "ok")
        self.build()
        self.assertFalse([w for argv in self.fake.steps() for w in argv if w in ("corepack", "npx")])

    def test_a_pnpm_lockfile_version_the_pinned_pnpm_cannot_read_is_a_fail_row_naming_both_versions(self):
        self.use_tree("pnpm-v6")
        self.install_manager("pnpm-11")
        text = self.preflight(expect=4)
        row = [line for line in text.splitlines() if line.startswith("FAIL package manager")]
        self.assertEqual(len(row), 1, text)
        self.assertIn("6.0", row[0])                                                                       # the lockfile's version ...
        self.assertIn("9.0", row[0])                                                                       # ... and what the pinned pnpm reads
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(self.main("build-android-debug", "--run", self.run_id)[0], 4)
        self.assertEqual(self.fake.steps(), [])

    def test_the_pinned_manager_directory_is_on_path_for_build_steps_only_and_the_environment_stays_an_allow_list(self):
        self.environ_with = dict(self.environ, GITHUB_TOKEN="gh-demo-token", DEEP_QA_TOOLS_DIR=str(self.tools_dir))
        self.use_tree("pnpm")
        bin_dir = self.install_manager("pnpm-11")
        self.build(environ=self.environ_with)
        allowed = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME", "CI", "EXPO_NO_TELEMETRY",
                   "DO_NOT_TRACK", "GRADLE_OPTS", "ORG_GRADLE_PROJECT_android.builder.sdkDownload", "pnpm_config_pm_on_fail"}
        for env in self.fake.step_envs:
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(bin_dir), env["PATH"])                  # first, so no other pnpm on PATH wins
            self.assertEqual(set(env) - allowed, set(), env)
            self.assertFalse([k for k in env if k.startswith(("SCW_", "DEEP_QA_"))], env)
        for _argv, env in self.fake.run_envs:                                                              # git and aapt2 get no manager directory
            self.assertNotIn(str(bin_dir), env.get("PATH", ""))
        self.assertNotIn("gh-demo-token", json.dumps(self.fake.step_envs))
        env = build_app.build_env(self.environ, build_app.toolchain(self.environ, LOCK))
        self.assertNotIn(str(bin_dir), env["PATH"])                                                        # without a manager directory the environment is what it was

    def test_the_pinned_manager_runs_through_the_real_step_with_its_own_directory_first_on_path(self):
        self.use_tree("pnpm")
        bin_dir = self.install_manager("pnpm-11")
        work = make_project(self, {"copy/package.json": "{}"})
        env = build_app.build_env(self.environ, build_app.toolchain(self.environ, LOCK), bin_dir)
        steps = build_app.plan(build_app.Project("expo", ".", "android"), build_app.Manager("pnpm", ".", "pnpm-lock.yaml", "9.0", ("", ""), "pnpm-11", "11.29.1", "fallback"), str(work))
        step = steps[0]
        code = build_app._step(step.argv, {**env, **dict(step.env)}, str(work / "copy"), 30.0, work / "step.log")
        self.assertEqual(code, 0, (work / "step.log").read_text())
        line = (bin_dir / "calls.log").read_text(encoding="utf-8").strip()
        self.assertTrue(line.startswith("pnpm install --frozen-lockfile --ignore-scripts --store-dir %s/pnpm-store" % work), line)
        self.assertIn("cwd=%s" % (work / "copy"), line)
        self.assertIn("path0=%s" % bin_dir, line)
        self.assertIn("pm_on_fail=ignore", line)

    def lay_out_pnpm_node_modules(self, target):
        """What `pnpm install` leaves: `node_modules/react-native` is a link into `node_modules/.pnpm`, not a folder."""
        original = self.fake.step

        def step(argv, env, cwd, timeout, log):
            code = original(argv, env, cwd, timeout, log)
            if self.fake.name_of([str(w) for w in argv]) == "install":
                folder = Path(cwd) / "node_modules"
                inside = folder / ".pnpm/react-native@0.89.0/node_modules/react-native/gradle"
                inside.mkdir(parents=True)
                (inside / "libs.versions.toml").write_text(CATALOG, encoding="utf-8")
                (folder / "react-native").symlink_to(target if target else ".pnpm/react-native@0.89.0/node_modules/react-native")
            return code
        return step

    def test_catalogue_is_found_through_a_symlinked_node_modules_package(self):
        self.use_tree("pnpm")
        self.install_manager("pnpm-11")
        seen = []
        with mock.patch.object(build_app, "STEP", self.lay_out_pnpm_node_modules(None)), mock.patch.object(build_app, "ensure_parts", lambda ctx, text: seen.append(text)):
            self.build()
        self.assertEqual(seen, [CATALOG])                                                              # the link is followed: `sdk_asks` reads the catalogue it points at

    def test_a_node_modules_link_that_leaves_the_copy_is_not_read(self):
        outside = make_project(self, {"react-native/gradle/libs.versions.toml": "secret = 'outside the copy'\n"})
        self.use_tree("pnpm")
        self.install_manager("pnpm-11")
        seen = []
        with mock.patch.object(build_app, "STEP", self.lay_out_pnpm_node_modules(str(outside / "react-native"))), mock.patch.object(build_app, "ensure_parts", lambda ctx, text: seen.append(text)):
            self.build()
        self.assertEqual(seen, [""])

    def test_the_ios_plan_uses_the_same_install_step_and_the_mac_tool_list_includes_the_managers(self):
        project = build_app.Project("expo", ".", "android")
        for manager, wanted in ((build_app.Manager("pnpm", ".", "pnpm-lock.yaml", "9.0"), ["pnpm", "install", "--frozen-lockfile", "--ignore-scripts", "--store-dir", "/x/pnpm-store"]),
                                (build_app.Manager("yarn", "apps", "yarn.lock"), ["yarn", "install", "--frozen-lockfile", "--ignore-scripts", "--non-interactive", "--cache-folder", "/x/yarn-cache"]),
                                (None, ["npm", "ci", "--ignore-scripts"])):
            steps = build_app.ios_steps(project, False, manager, "/x")
            self.assertEqual((steps[0].name, list(steps[0].argv), steps[0].cwd), ("install", wanted, manager.folder if manager else "."))
            self.assertEqual(steps[0].timeout, build_app.IOS_TIMEOUTS["install"])
            self.assertEqual([s.name for s in steps], ["install", "expo prebuild", "pod install"])
        self.assertEqual([s.name for s in build_app.ios_steps(build_app.Project("react-native", ".", "android"), False, None, "/x")], ["install", "pod install"])
        for name in ("pnpm-10", "pnpm-11", "yarn"):
            self.assertIn(name, lease.MAC_TOOLS)
            self.assertIn("ios", LOCK["tools"][name]["surfaces"])


class ManagersOnALease(Base):
    """The same install step on a lease: the pinned manager is the lease's own (`lease.py prepare` put it there), the store is beside the copy."""
    use_tree = Managers.use_tree

    def setUp(self):
        super().setUp()
        self.plant_lease()

    def test_a_lease_build_installs_with_the_pinned_manager_first_on_path_and_a_store_beside_the_copy(self):
        self.use_tree("yarn-classic")
        self.build("--where", "lease:lease-one")
        scripts = self.fake.ssh_scripts()
        folder = "deepqa-build-%s" % self.run_id
        install = next(s for s in scripts if "yarn install" in s)
        version = LOCK["tools"]["yarn"]["version"]
        self.assertIn("yarn install --frozen-lockfile --ignore-scripts --non-interactive --cache-folder \"$HOME\"/%s-pm/yarn-cache" % folder, install)
        self.assertIn('PATH="$HOME"/.cache/deep-qa/tools/yarn/%s/node_modules/.bin:"$PATH"' % version, install)
        self.assertIn("SKIP_YARN_COREPACK_CHECK=1", install)
        self.assertIn("env -i", install)
        for script in scripts:
            self.assertNotIn("corepack", script)
            self.assertNotIn("npx", script)
        order = [next(i for i, s in enumerate(scripts) if needle in s) for needle in ("yarn install", "expo prebuild", "gradlew assembleRelease")]
        self.assertEqual(order, sorted(order))
        self.assertIn("-pm", scripts[-1])                                                                  # removed with the copy
        self.assertEqual(self.result()["manager"], "yarn")

    def test_pnpm_10_on_a_lease_exports_its_own_switches_and_not_the_one_of_pnpm_11(self):           # plan 6 minors M1 (L363)
        self.use_tree("pnpm", field="pnpm@10.4.0")
        self.build("--where", "lease:lease-one")
        install = next(s for s in self.fake.ssh_scripts() if "pnpm install" in s)
        self.assertIn("tools/pnpm-10/", install)
        self.assertIn("npm_config_manage_package_manager_versions=false", install)
        self.assertIn("pnpm_config_manage_package_manager_versions=false", install)
        self.assertNotIn("pm_on_fail", install)
        prebuild = next(s for s in self.fake.ssh_scripts() if "prebuild" in s)
        self.assertNotIn("manage_package_manager_versions", prebuild)

    def test_a_workspace_project_on_a_lease_picks_expo_in_the_step_script_after_the_install(self):      # plan 6 minors M1 (L358)
        for rel in ("package.json", "app.json"):
            (self.root / "apps/shop").mkdir(parents=True, exist_ok=True)
            git(self.root, "mv", rel, "apps/shop/" + rel)
        self.write_surfaces("expo", path="apps/shop")
        self.commit()
        self.build("--where", "lease:lease-one")
        scripts = self.fake.ssh_scripts()
        prebuild = next(s for s in scripts if "prebuild" in s)
        self.assertIn("cd \"$D\"/%s || exit 97; B=node_modules/.bin/expo; R=$(realpath \"$D\" 2>/dev/null || readlink -f \"$D\" 2>/dev/null); "
                      "for c in node_modules/.bin/expo ../node_modules/.bin/expo ../../node_modules/.bin/expo; "
                      "do if test -n \"$R\" && test -f \"$c\" && test -x \"$c\"; then r=$(realpath \"$c\" 2>/dev/null || readlink -f \"$c\" 2>/dev/null); "
                      "case \"$r\" in \"$R\"/*) B=\"$c\"; break;; esac; fi; done; timeout" % "apps/shop", prebuild)           # one `test -x` per place, in the step's own folder, after `cd`; a place counts when its resolved path is below the copy
        self.assertIn('env -i HOME="$HOME"', prebuild)
        self.assertIn('"$B" prebuild --platform android --no-install', prebuild)
        self.assertNotIn("expo prebuild", prebuild)
        self.assertLess(next(i for i, s in enumerate(scripts) if "npm ci" in s), scripts.index(prebuild))
        gradle = next(s for s in scripts if "gradlew assembleRelease" in s)
        self.assertNotIn("$B", gradle)

    def test_a_project_at_the_lockfile_folder_keeps_its_prebuild_script_as_it_was(self):
        self.build("--where", "lease:lease-one")
        prebuild = next(s for s in self.fake.ssh_scripts() if "prebuild" in s)
        self.assertIn("node_modules/.bin/expo prebuild --platform android --no-install", prebuild)
        self.assertNotIn("$B", prebuild)

    def test_the_node_version_is_read_on_the_lease_and_chooses_the_pin(self):
        self.use_tree("pnpm")
        self.fake.facts = {**self.fake.facts, "node_version": "v20.11.0"}                          # what the lease's own `node --version` says (the pinned Node is 24: this is the fake's word)
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 0, err)
        scripts = self.fake.ssh_scripts()
        self.assertTrue([s for s in scripts if "node --version" in s])                              # asked where the build runs
        self.assertTrue([s for s in scripts if "pnpm install" in s and "tools/pnpm-10/" in s], scripts)
        result = self.result()
        self.assertEqual((result["manager_version"], result["manager_why"], result["node_version"]), (LOCK["tools"]["pnpm-10"]["version"], "fallback", "20.11.0"))

    def test_a_lease_without_the_pinned_manager_fails_the_preflight_and_copies_nothing(self):
        self.use_tree("pnpm")
        self.fake.remote_codes["tools/pnpm-11/"] = 1
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("FAIL package manager", err)
        self.assertIn("provision.py install --tool pnpm-11", err)
        self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [])
        self.assertNotIn(LEASED_HOST, err)


SCOPE_LOOPBACK = (FIXTURES / "android" / "manifests" / "scope-loopback.yml").read_text(encoding="utf-8")        # the demo app's scope with `backends: [http://127.0.0.1:8080]`
ALLOWED_ENV = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME", "CI", "EXPO_NO_TELEMETRY", "DO_NOT_TRACK", "GRADLE_OPTS",
               "ORG_GRADLE_PROJECT_android.builder.sdkDownload"}
URL_VAR = "EXPO_PUBLIC_API_URL=http://127.0.0.1:8080"
LIVE_SHAPE = "sk_" + "live_" + "A1b2C3d4E5f6G7h8"                                  # the shape of a live Stripe key, built from fragments


class BuildVariables(Base):
    """`--build-var NAME=VALUE` (plan 6, B2): public build variables for the bundling steps, and only those."""

    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)

    def reset(self):
        """Forget what an earlier build of this test did, so the next command is judged alone."""
        for seen in (self.fake.timeline, self.fake.step_envs, self.fake.step_cwds):
            seen.clear()
        shutil.rmtree(str(self.mobile()), ignore_errors=True)

    def refused(self, *variables, code=2, text=None):
        self.reset()
        args = [w for item in variables for w in ("--build-var", item)]
        got, out, err = self.main("build-android-debug", "--run", self.run_id, *args)
        self.assertEqual(got, code, "%s: %s%s" % (variables, out, err))
        if text is not None:
            self.assertIn(text, err)
        self.assertEqual(self.fake.steps(), [], variables)                                 # nothing was copied or built
        self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [], variables)
        self.nothing_written()
        for item in variables:
            value = item.partition("=")[2]
            if len(value) > 12:
                self.assertNotIn(value, out + err)                                         # a value is never repeated in a message
        return err

    def test_build_var_passes_only_expo_public_names_and_refuses_other_prefixes_and_secret_like_names(self):
        for bad in ("API_URL=x", "NODE_OPTIONS=--inspect", "PATH=/tmp", "EXPO_PUBLIC_=x", "expo_public_flavor=x", "EXPO_PUBLIC_FLAVOR_é=x", "EXPO_PUBLIC_" + "A" * 61 + "=x",
                    "EXPO_TOKEN=x", " EXPO_PUBLIC_FLAVOR=x", "EXPO_PUBLIC_FLAVOR", "=x"):
            self.refused(bad)
        for word in ("SECRET", "TOKEN", "PASSWORD", "PRIVATE", "KEY"):
            err = self.refused("EXPO_PUBLIC_API_%s=x" % word)
            self.assertIn("EXPO_PUBLIC_API_%s" % word, err)                                    # the name may appear, the value never
        self.refused("EXPO_PUBLIC_FLAVOR=a", "EXPO_PUBLIC_FLAVOR=b")                           # the same name twice
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_" + "A" * 60 + "=qa")                            # 60 characters after the prefix are the most
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=qa")

    def test_build_var_value_charset_length_and_production_shape_are_refused(self):
        for value in ("a" * 301, "", "has space", "semi$colon", "back`tick", "quo'te", 'dou"ble', "lt<gt", "pi|pe", "par(en)", "new\nline", "caf\u00e9", "back\\slash", "hash#frag"):
            self.refused("EXPO_PUBLIC_FLAVOR=" + value)
        err = self.refused("EXPO_PUBLIC_FLAVOR=" + LIVE_SHAPE)
        self.assertIn("live Stripe key", err)                                                  # the shape is named, the value is not
        self.assertNotIn(LIVE_SHAPE, err)
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=" + "a" * 300)                           # 300 characters are the most
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=a:/._?=&%@+,;~-b")                        # every character of the set is accepted (it is no URL: no scheme)

    def test_a_url_value_outside_the_scopes_backends_exits_4_and_one_inside_passes(self):
        text = "points outside the scope's backends: the app would talk to a host this run may not touch"
        for url in ("http://127.0.0.1:8000", "https://127.0.0.1:8080", "http://127.0.0.2:4310", "http://api.example.test", "http://127.0.0.1", "wss://127.0.0.1:8080",
                    "ftp://127.0.0.1:8080", "http://"):
            err = self.refused("EXPO_PUBLIC_API_URL=" + url, code=4, text=text)
            self.assertIn("EXPO_PUBLIC_API_URL", err)
        for url in ("http://alice@127.0.0.1:8080", "http://127.0.0.1:8080@api.example.test/x"):
            self.refused("EXPO_PUBLIC_API_URL=" + url, code=2, text="credentials")                 # a login in a URL ends in the shipped bundle, whichever host it names
        for url in ("http://127.0.0.1:8080", "http://127.0.0.1:8080/", "http://127.0.0.1:8080/api/v1?x=1", "HTTP://127.0.0.1:8080", "ws://127.0.0.1:8080/socket"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_API_URL=" + url)
            self.assertEqual(self.result()["build_vars"], ["EXPO_PUBLIC_API_URL"])
        self.put(".deep-qa/scope.yml", SCOPE)                                                  # a scope whose app lists no backend: a URL cannot be one of them
        self.refused(URL_VAR, code=4, text=text)
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=qa")                                     # a value that is no URL needs no backend

    def test_a_value_that_holds_a_second_url_is_refused_whatever_its_first_origin_is(self):
        for value in ("http://127.0.0.1:8080/a,http://evil.test/", "http://127.0.0.1:8080?u=http://evil.test", "http://127.0.0.1:8080/x?u=https://evil.test", "http://127.0.0.1:8080/a;ws://evil.test",
                      "http://127.0.0.1:8080/x?next=file://a"):
            err = self.refused("EXPO_PUBLIC_API_URL=" + value, text="second URL")
            self.assertNotIn("evil.test", err)
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_API_URL=http://127.0.0.1:8080/a?b=1,2;c")                  # one URL with the characters of the set is still fine
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=a:/b//c")                                           # and a value that is no URL may hold `//`, not `://`

    def test_a_value_that_does_not_start_with_a_scheme_holds_no_url_at_all(self):
        for value in ("x,http://evil.test/", "127.0.0.1:8080,http://evil.test/", "a;HTTP://evil.test", "a,ws://evil.test", "a?u=file://b", "a,http://127.0.0.1:8080/"):
            err = self.refused("EXPO_PUBLIC_API_URL=" + value, text="second URL")                          # no origin check runs on such a value, so none may pass
            self.assertNotIn("evil.test", err)
        self.reset()
        self.build("--build-var", "EXPO_PUBLIC_API_HOST=127.0.0.1:8080")                                  # a bare host:port of a scope backend passes (sec-mobile-mcp-cli-telegram-I2)

    def test_a_value_that_reads_as_a_host_must_be_a_host_of_the_scopes_backends(self):                   # sec-mobile-mcp-cli-telegram-I2
        text = "points outside the scope's backends: the app would talk to a host this run may not touch"
        for value in ("evil.example.test", "evil.example.test:8443", "//evil.example.test/api", "evil.example.test/api", "EVIL.Example.test", "evil.example.test.", "192.0.2.7", "192.0.2.7:8080",
                      "127.0.0.1:8000", "127.0.0.2", "127.0.0.2:8080", "//127.0.0.1:8000/x", "//127.0.0.2", "//", "///x", "localhost", "localhost:8080", "::1", "api.example.test?x=1"):
            err = self.refused("EXPO_PUBLIC_API_HOST=" + value, code=4, text=text)
            self.assertIn("EXPO_PUBLIC_API_HOST", err)
        for value in ("127.0.0.1", "127.0.0.1:8080", "//127.0.0.1:8080/api", "//127.0.0.1", "127.0.0.1:8080/api?x=1", "127.0.0.1/api"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_API_HOST=" + value)
            self.assertEqual(self.result()["build_vars"], ["EXPO_PUBLIC_API_HOST"])

    def test_every_host_a_value_names_is_checked_not_only_the_first(self):                               # fix round 1: `//127.0.0.1:8080@evil.example.test` and the lists
        text = "points outside the scope's backends: the app would talk to a host this run may not touch"
        for value in ("127.0.0.1:8080@evil.example.test", "127.0.0.1:8080,evil.example.test", "127.0.0.1:8080;evil.example.test", "127.0.0.1:8080&evil.example.test", "evil.example.test,x", "x,evil.example.test",
                      "evil.example.test&a=1", "evil.example.test;127.0.0.1:8080", "127.0.0.1@evil.example.test", "a@b.example.test@127.0.0.1:8080", "//127.0.0.1:8080;evil.example.test",
                      "//127.0.0.1:8080,evil.example.test", "//127.0.0.1:8080&evil.example.test:8080", "//evil.example.test,127.0.0.1:8080", "//127.0.0.1:8080,", "//,127.0.0.1:8080",
                      "//127.0.0.1:8080;evil.example.test/api", "127.0.0.1:8080,127.0.0.1:8000", "//127.0.0.1:8080,127.0.0.1:8000/x"):
            err = self.refused("EXPO_PUBLIC_API_HOST=" + value, code=4, text=text)
            self.assertIn("EXPO_PUBLIC_API_HOST", err)
            self.assertNotIn("evil.example.test", err)                                                  # the message names the variable and never its value
        for value, text in (("//127.0.0.1:8080@evil.example.test", "holds a login"), ("//evil.example.test@127.0.0.1:8080", "holds a login"), ("//user:pass@127.0.0.1:8080", "holds a login"),
                            ("//127.0.0.1:8080,//evil.example.test", "second host"), ("//127.0.0.1:8080/x//evil.example.test", "second host"), ("//127.0.0.1:8080;//evil.example.test/api", "second host")):
            err = self.refused("EXPO_PUBLIC_API_HOST=" + value, code=2, text=text)
            self.assertIn("EXPO_PUBLIC_API_HOST", err)
            self.assertNotIn("evil.example.test", err)
        for value in ("127.0.0.1:8080,127.0.0.1", "127.0.0.1;127.0.0.1:8080", "//127.0.0.1:8080;127.0.0.1", "//127.0.0.1:8080/api?a=1&b=2", "127.0.0.1:8080/p?a=1&b=2", "//127.0.0.1:8080/a,b;c@d", "jane@example.test",
                      "first.last@example.test", "1.2.3,4.5.6", "a,b;c&d"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_API_HOST=" + value)
            self.assertEqual(self.result()["build_vars"], ["EXPO_PUBLIC_API_HOST"])

    def test_a_scheme_without_slashes_is_read_as_the_url_a_url_parser_makes_of_it(self):                  # re-review: `https:evil.example.test` is `https://evil.example.test/` to `new URL` and `fetch`
        text = "points outside the scope's backends: the app would talk to a host this run may not touch"
        for value in ("https:evil.example.test", "https:/evil.example.test", "HTTPS:evil.example.test", "http:evil.example.test/api", "wss:evil.example.test", "Https:/evil.example.test:8443/x",
                      "http:127.0.0.1:8000", "http:/127.0.0.1:8000", "https:127.0.0.1:8080", "ftp:evil.example.test",
                      "https:%65vil.example.test", "https:-evil.example.test", "https:_evil.example.test", "https:~evil.example.test", "https:+evil.example.test", "HTTPS:/%65vil.example.test",
                      "wss:-evil.example.test/socket"):          # re-review round 1: a host may start with any character a parser accepts, not only a letter or digit
            err = self.refused("EXPO_PUBLIC_API_URL=" + value, code=4, text=text)
            self.assertIn("EXPO_PUBLIC_API_URL", err)
            self.assertNotIn("evil.example.test", err)
        self.refused("EXPO_PUBLIC_API_URL=https:jane@evil.example.test", code=2, text="credentials")          # a login is read as it is in a `://` URL
        for value in ("http:127.0.0.1:8080", "http:/127.0.0.1:8080", "HTTP:127.0.0.1:8080", "http:127.0.0.1:8080/api?x=1", "ws:/127.0.0.1:8080/socket"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_API_URL=" + value)
            self.assertEqual(self.result()["build_vars"], ["EXPO_PUBLIC_API_URL"])
        self.put(".deep-qa/scope.yml", SCOPE)                                                          # a scope whose app lists no backend: values that are no URL still need none
        for value in ("a:/b//c", "12:30", "https:", "foo:bar"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_FLAVOR=" + value)
        import build_app
        for value in ("http:8080", "mailto:jane@example.test", "a:/b//c", "12:30", "foo:bar", "https:", "https:?x=1", "https:#frag", "https:/?x"):          # no URL: the host:port and the plain-word readings are the ones they were
            self.assertIsNone(build_app.url_form(value), value)
        self.assertEqual(build_app.hosts_in_value("http:8080"), [("http", 8080)])

    def test_hosts_in_value_lists_every_host_a_value_names(self):                                        # the unit under the command-level test above
        import build_app
        self.assertEqual(build_app.hosts_in_value("127.0.0.1:8080@evil.example.test"), [("127.0.0.1", 8080), ("evil.example.test", None)])
        self.assertEqual(build_app.hosts_in_value("//A.Example.test.:80;b.example.test/p"), [("a.example.test", 80), ("b.example.test", None)])
        self.assertEqual(build_app.hosts_in_value("//127.0.0.1:8080,"), [("127.0.0.1", 8080), ("", None)])
        self.assertEqual(build_app.hosts_in_value("jane@example.test"), [])
        self.assertEqual(build_app.hosts_in_value("1.2.3,12:30,staging"), [])
        for bad in ("//user@host.example.test", "//a.example.test/x//b.example.test"):
            with self.assertRaises(ValueError):
                build_app.hosts_in_value(bad)

    def test_values_that_are_no_host_need_no_backend(self):                                              # sec-mobile-mcp-cli-telegram-I2: the check must not break plain settings
        self.put(".deep-qa/scope.yml", SCOPE)                                                          # a scope whose app lists no backend: only a host-like value needs one
        for value in ("staging", "qa-sandbox-demo-7", "1.2.3", "1.0", "v1.2", "12:30", "en-US", "1", "true", "/api/v1", "a%3A%2F%2Fb", "jane@example.test", "a:/b//c"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_FLAVOR=" + value)

    def test_building_md_one_origin_rule_refuses_a_second_url_and_lets_the_listed_shapes_without_a_scheme_pass(self):     # docs R16: building.md says both, next to each other
        self.refused("EXPO_PUBLIC_X=x,http://other.test/", text="second URL")
        self.refused("EXPO_PUBLIC_X=//host", code=4, text="points outside the scope's backends")                # a `//host` value is a host: it must be a backend (sec-mobile-mcp-cli-telegram-I2)
        for value in ("a%3A%2F%2Fb", "bare-host"):
            self.reset()
            self.build("--build-var", "EXPO_PUBLIC_X=" + value)

    def test_build_vars_reach_the_bundling_steps_and_not_the_install_step_and_the_environment_stays_an_allow_list(self):
        self.build("--build-var", URL_VAR, "--build-var", "EXPO_PUBLIC_FLAVOR=qa")
        names = {"EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"}
        install, prebuild, gradle = self.fake.step_envs
        self.assertEqual(self.fake.steps()[0][:2], ["npm", "ci"])
        self.assertFalse(names & set(install), install)                                       # the install step runs the project's packages: it sees none of them
        for env in (prebuild, gradle):
            self.assertEqual((env["EXPO_PUBLIC_API_URL"], env["EXPO_PUBLIC_FLAVOR"]), ("http://127.0.0.1:8080", "qa"))
        for env in self.fake.step_envs:
            self.assertEqual(set(env) - ALLOWED_ENV - names, set())                           # still an allow-list: the names are the only additions
        self.assertEqual(set(install) - ALLOWED_ENV, set())
        self.reset()
        self.write_surfaces("react-native")                                                    # a React Native app: the install and Gradle (its bundling runs inside Gradle)
        for rel, text in FILES["react-native"].items():
            self.put(rel, text)
        self.commit()
        self.build("--build-var", "EXPO_PUBLIC_FLAVOR=qa")
        install, gradle = self.fake.step_envs
        self.assertNotIn("EXPO_PUBLIC_FLAVOR", install)
        self.assertEqual(gradle["EXPO_PUBLIC_FLAVOR"], "qa")

    def test_build_vars_are_refused_for_a_project_that_does_not_read_them(self):
        for framework in ("flutter", "native-android"):
            self.write_surfaces(framework, path=PATHS[framework])
            for rel, text in FILES[framework].items():
                self.put(rel, text)
            self.commit()
            self.fake.framework = framework
            self.refused("EXPO_PUBLIC_FLAVOR=qa", code=4, text="Expo and React Native")

    def test_build_json_records_variable_names_and_never_their_values(self):
        value = "qa-sandbox-demo-7"
        out, err = self.build("--build-var", "EXPO_PUBLIC_FLAVOR=" + value, "--build-var", URL_VAR)
        result = self.result()
        self.assertEqual(result["build_vars"], ["EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"])
        for text in (out, err, self.everything_written(), json.dumps(result)):
            self.assertNotIn(value, text)
        ledger = [line for line in self.everything_written().splitlines() if "EXPO_PUBLIC_FLAVOR" in line and "build" in line]
        self.assertTrue(all(value not in line for line in ledger))

    def test_a_supplied_apk_is_not_built_so_build_vars_are_a_usage_error(self):
        self.put("a.apk", "x")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--apk", "a.apk", "--build-var", "EXPO_PUBLIC_FLAVOR=qa")
        self.assertEqual(code, 2, err)
        self.assertIn("--build-var", err)
        self.nothing_written()
        self.assertEqual(self.main("preflight", "--run", self.run_id, "--build-var", "EXPO_PUBLIC_FLAVOR=qa")[0], 2)           # only the two build commands take it

    def test_a_build_without_the_options_has_the_same_steps_and_environment_as_before(self):
        self.build()
        steps = self.fake.steps()
        self.assertEqual([s[:2] for s in steps], [["npm", "ci"], ["node_modules/.bin/expo", "prebuild"], ["./gradlew", "assembleRelease"]])
        for env in self.fake.step_envs:
            self.assertEqual(set(env) - ALLOWED_ENV, set())
        self.assertEqual(self.fake.step_envs[0].get("CI"), "1")
        self.assertEqual(set(self.result()), {"schema", "apk", "sha256", "package", "framework", "where", "dirty", "sdk", "jdk", "warnings", "node", "variant", "manager", "node_version"})


class BuildVariablesOnALease(Base):
    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.plant_lease()

    def test_the_lease_script_of_each_bundling_step_names_the_variables_quoted_and_the_install_step_does_not(self):
        self.build("--where", "lease:lease-one", "--build-var", "EXPO_PUBLIC_API_URL=http://127.0.0.1:8080/a?b=1&c=2;d", "--build-var", "EXPO_PUBLIC_FLAVOR=qa")
        scripts = self.fake.ssh_scripts()
        word = shlex.quote("EXPO_PUBLIC_API_URL=http://127.0.0.1:8080/a?b=1&c=2;d")
        self.assertEqual(word[0], "'")                                                          # shell words of the value are quoted
        install, prebuild, gradle = [next(s for s in scripts if needle in s) for needle in ("npm ci", "expo prebuild", "gradlew assembleRelease")]
        self.assertNotIn("EXPO_PUBLIC", install)
        for script in (prebuild, gradle):
            self.assertIn(word, script)
            self.assertIn("EXPO_PUBLIC_FLAVOR=qa", script)
            self.assertIn("env -i", script)
        self.assertEqual(self.result()["build_vars"], ["EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"])


def tree_digest(root: Path) -> str:
    """One hash of every file of the project but its `.git` and `.deep-qa`, with its path and mode."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if rel.parts[0] in (".git", ".deep-qa") or not path.is_file():
            continue
        digest.update(("%s %o\n" % (rel, path.stat().st_mode & 0o777)).encode() + path.read_bytes())
    return digest.hexdigest()


MANIFEST_DIR = {"expo": "android/app/src/main", "react-native": "android/app/src/main", "flutter": "android/app/src/main", "native-android": "app/src/main"}
ATTR = 'android:networkSecurityConfig="@xml/deepqa_network_security_config"'


class Cleartext(Base):
    """`--cleartext-sandbox` (plan 6, B2): a loopback-only network security config in the scratch copy, after the prebuild and before Gradle."""

    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.manifest_at = MANIFEST_DIR[self.FRAMEWORK] + "/AndroidManifest.xml"
        self.config_at = MANIFEST_DIR[self.FRAMEWORK] + "/res/xml/deepqa_network_security_config.xml"
        self.use_manifest(manifest_fixture())

    def use_manifest(self, text):
        if self.FRAMEWORK == "expo":
            self.fake.manifest = text                                                            # a prebuild writes it
        else:
            self.put(self.manifest_at, text)                                                     # the project has it
            self.commit()

    def build_step(self):
        return [name for name, _files in self.fake.seen][-1]

    def test_the_patch_is_applied_after_prebuild_and_before_gradle_in_the_scratch_copy_and_the_project_tree_is_untouched(self):
        before = tree_digest(self.root)
        self.build("--cleartext-sandbox")
        self.assertEqual(tree_digest(self.root), before)                                         # the owner's tree is untouched: no file made, none changed
        names = [name for name, _files in self.fake.seen]
        last = self.fake.seen[-1][1]                                                             # what the build step (Gradle or Flutter) finds in the copy
        self.assertEqual(sorted(last), sorted([self.manifest_at, self.config_at]), names)
        self.assertIn(ATTR, last[self.manifest_at])
        self.assertEqual(last[self.manifest_at].replace(" " + ATTR, "", 1), manifest_fixture())
        self.assertIn('<domain includeSubdomains="false">127.0.0.1</domain>', last[self.config_at])
        self.assertIn('cleartextTrafficPermitted="true"', last[self.config_at])
        for name, files in self.fake.seen[:-1]:                                                  # no earlier step (install, prebuild) sees a patch
            self.assertFalse([p for p in files if p.endswith("deepqa_network_security_config.xml")] or [p for p, t in files.items() if ATTR in t], name)
        if self.FRAMEWORK == "expo":
            self.assertEqual(names, ["install", "expo prebuild", "gradle"])
            self.assertEqual(self.fake.seen[1][1], {})                                          # the prebuild had written no manifest yet when it started
        result = self.result()
        self.assertEqual(result["test_patches"], ["cleartext-loopback"])
        self.assertTrue([w for w in result["warnings"] if "cleartext-loopback" in w])            # named as a test patch, where the user reads the warnings

    def test_a_manifest_that_already_has_a_network_security_config_stops_the_build_before_gradle(self):
        self.use_manifest(manifest_fixture("AndroidManifest-network-config.xml"))
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("@xml/network_security_config", err)
        self.assertIn("--cleartext-sandbox", err)
        self.assertFalse([s for s in self.fake.steps() if s[0] in ("./gradlew", "flutter")], self.fake.steps())
        self.assertFalse((self.mobile() / "build.json").exists())

    def test_a_manifest_with_no_application_stops_the_build(self):
        self.use_manifest(manifest_fixture("AndroidManifest-no-application.xml"))
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--cleartext-sandbox")
        self.assertEqual((code, "application" in err), (4, True), out + err)
        self.assertFalse((self.mobile() / "build.json").exists())


class CleartextReactNative(Cleartext):
    FRAMEWORK = "react-native"


class CleartextFlutter(Cleartext):
    FRAMEWORK = "flutter"


class CleartextNative(Cleartext):
    FRAMEWORK = "native-android"


class CleartextLinkedFolders(Base):
    """`--cleartext-sandbox` on a copy whose manifest folder, or `android/` itself, is a link to a folder outside the copy (plan 6 minors M1, L401): the patch refuses, and nothing outside is touched."""
    FRAMEWORK = "react-native"

    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.outside = make_project(self, {"app/src/main/AndroidManifest.xml": manifest_fixture()})
        self.manifest = self.outside / "app/src/main/AndroidManifest.xml"
        self.before = self.manifest.read_bytes()

    def link(self, at, target):
        path = self.root / at
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        self.commit()

    def refused(self):
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("not in the copy of the project", err)
        self.assertEqual(self.manifest.read_bytes(), self.before)                              # the manifest outside is byte-identical
        self.assertEqual(sorted(p.name for p in self.manifest.parent.iterdir()), ["AndroidManifest.xml"])      # and no res/xml was made beside it
        self.assertFalse([s for s in self.fake.steps() if s[0] == "./gradlew"], self.fake.steps())           # Gradle never ran
        self.nothing_written()                                                                   # no APK
        return err

    def test_a_manifest_folder_that_is_a_link_out_of_the_copy_is_refused(self):
        self.link("android/app/src/main", self.outside / "app/src/main")
        err = self.refused()
        self.assertIn("--cleartext-sandbox", err)                                                  # the patch itself refused, after the install

    def test_an_android_folder_that_is_a_link_out_of_the_copy_is_refused(self):
        git(self.root, "rm", "-r", "-q", "-f", "android")
        (self.outside / "app").mkdir(exist_ok=True)
        for rel, text in FILES["react-native"].items():
            if rel.startswith("android/"):
                target = self.outside / rel[len("android/"):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        self.link("android", self.outside)
        err = self.refused()
        self.assertIn("its folder is not in the copy of the project", err)                       # this one is the Gradle step's own folder guard: it stops before the patch is tried
        self.assertNotIn("--cleartext-sandbox:", err)

    def test_the_patch_itself_refuses_an_android_folder_that_is_a_link_out_of_the_copy(self):          # plan 6 minors M2 (X7): the guard that `patch_cleartext` has, reached on its own
        copy = make_project(self, {})
        (copy / "android").symlink_to(self.outside)                                            # `android/app/src/main` is a folder, and it is outside
        self.assertTrue((copy / "android/app/src/main").is_dir())
        context = types.SimpleNamespace(machine=None, cleartext_hosts=("127.0.0.1",), test_patches=[], warn=lambda text: None)
        with self.assertRaises(Stop) as caught:
            build_app.patch_cleartext(context, build_app.Project("react-native", ".", None), copy)
        self.assertEqual(caught.exception.code, 4)
        self.assertEqual(caught.exception.message, "--cleartext-sandbox: the app's manifest folder (android/app/src/main) is not in the copy of the project: nothing was patched and no APK was built")
        self.assertEqual(context.test_patches, [])
        self.assertEqual(self.manifest.read_bytes(), self.before)                              # nothing outside was touched
        self.assertEqual(sorted(p.name for p in self.manifest.parent.iterdir()), ["AndroidManifest.xml"])


class CleartextOptions(Base):
    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.fake.manifest = manifest_fixture()

    def test_a_scope_without_a_loopback_backend_exits_4_before_anything_is_copied(self):
        elsewhere = SCOPE_LOOPBACK.replace("      - http://127.0.0.1:8080", "      - https://api.example.test").replace(
            "targets:\n", "targets:\n  - id: api\n    kind: host\n    match: api.example.test\n    env: local\n    classes: [observe]\n", 1)
        for text in (SCOPE, elsewhere):                                                          # no backend at all, and one that is no loopback address
            self.put(".deep-qa/scope.yml", text)
            code, out, err = self.main("build-android-debug", "--run", self.run_id, "--cleartext-sandbox")
            self.assertEqual(code, 4, out + err)
            self.assertIn("nothing to allow", err)
            self.assertEqual(self.fake.steps(), [])
            self.assertEqual([e for e in self.fake.timeline if e[0] == "pipe"], [])

    def test_the_option_is_for_a_build_and_for_android(self):
        self.put("a.apk", "x")
        code, _out, err = self.main("build-android-debug", "--run", self.run_id, "--apk", "a.apk", "--cleartext-sandbox")
        self.assertEqual(code, 2, err)
        self.assertIn("--cleartext-sandbox", err)
        self.assertEqual(self.main("build-ios-simulator", "--run", self.run_id, "--cleartext-sandbox")[0], 2)           # an iOS build has no such option
        self.assertEqual(self.main("preflight", "--run", self.run_id, "--cleartext-sandbox")[0], 2)

    def test_both_options_together_patch_the_copy_and_name_both_in_the_result(self):
        self.build("--cleartext-sandbox", "--build-var", "EXPO_PUBLIC_API_URL=http://127.0.0.1:8080")
        result = self.result()
        self.assertEqual((result["build_vars"], result["test_patches"]), (["EXPO_PUBLIC_API_URL"], ["cleartext-loopback"]))
        self.assertEqual(self.fake.step_envs[-1]["EXPO_PUBLIC_API_URL"], "http://127.0.0.1:8080")

    def test_a_build_without_the_options_has_the_same_steps_and_environment_as_before_and_no_patch_keys(self):
        self.build()
        self.assertEqual([name for name, _f in self.fake.seen], ["install", "expo prebuild", "gradle"])
        self.assertEqual(self.fake.seen[-1][1].keys(), {"android/app/src/main/AndroidManifest.xml"})          # the prebuild's manifest, as it was
        self.assertNotIn(ATTR, self.fake.seen[-1][1]["android/app/src/main/AndroidManifest.xml"])
        result = self.result()
        self.assertFalse({"test_patches", "build_vars"} & set(result))


class CleartextOnALease(Base):
    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.plant_lease()
        self.fake.remote_manifest = manifest_fixture()

    def test_the_lease_manifest_is_read_patched_here_and_written_back_between_prebuild_and_gradle(self):
        self.build("--where", "lease:lease-one", "--cleartext-sandbox")
        scripts = self.fake.ssh_scripts()
        order = {n: next(i for i, s in enumerate(scripts) if n in s) for n in ("expo prebuild", "AndroidManifest.xml", "deepqa_network_security_config.xml", "gradlew assembleRelease")}
        self.assertEqual(order["expo prebuild"] < order["AndroidManifest.xml"] < order["gradlew assembleRelease"], True, order)
        self.assertLess(order["deepqa_network_security_config.xml"], order["gradlew assembleRelease"])
        writes = dict((("config" if "deepqa_network_security_config.xml" in script and "AndroidManifest.xml" not in script else "manifest"), text) for script, text in self.fake.remote_inputs)
        self.assertEqual(sorted(writes), ["config", "manifest"])
        self.assertEqual(writes["manifest"].replace(" " + ATTR, "", 1), manifest_fixture())
        self.assertIn('<domain includeSubdomains="false">127.0.0.1</domain>', writes["config"])
        for script, _text in self.fake.remote_inputs:
            self.assertIn("pwd -P", script)                                                      # the folder stays inside the copy
            self.assertIn("-L", script)                                                          # and no link is followed
        self.assertEqual(self.result()["test_patches"], ["cleartext-loopback"])

    def test_a_lease_manifest_with_a_config_of_its_own_stops_before_gradle(self):
        self.fake.remote_manifest = manifest_fixture("AndroidManifest-network-config.xml")
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("@xml/network_security_config", err)
        self.assertFalse([s for s in self.fake.ssh_scripts() if "gradlew assembleRelease" in s])
        self.assertEqual(self.fake.remote_inputs, [])                                           # nothing was written there

    def test_the_manifest_swap_never_writes_through_an_existing_temporary_name(self):
        self.build("--where", "lease:lease-one", "--cleartext-sandbox")
        swap = next(s for s, _t in self.fake.remote_inputs if "mv -f" in s)
        temp = ".AndroidManifest.xml.deepqa"
        self.assertIn("test ! -e %s && test ! -L %s || exit 94" % (temp, temp), swap)                   # a planted file or link of that name is refused
        self.assertLess(swap.index("exit 94"), swap.index("set -C"))
        self.assertLess(swap.index("set -C"), swap.index("cat > " + temp))                              # and the write itself is noclobber: it never follows a link
        config = next(s for s, _t in self.fake.remote_inputs if "set -C" in s and "mv -f" not in s)
        self.assertIn("test ! -e res/xml/deepqa_network_security_config.xml && test ! -L res/xml/deepqa_network_security_config.xml || exit 95", config)

    def test_a_planted_temporary_name_stops_the_build_and_is_not_removed(self):
        self.fake.remote_codes["mv -f"] = 94
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("exists already on the lease", err)
        self.assertFalse([s for s in self.fake.ssh_scripts() if "gradlew assembleRelease" in s])
        cleanups = [s for s in self.fake.ssh_scripts() if "rm -f -- res/xml/deepqa_network_security_config.xml" in s]
        self.assertEqual(len(cleanups), 1)
        self.assertNotIn(".AndroidManifest.xml.deepqa", cleanups[0].split("rm -f --")[1])                # only what this tool made is removed

    def test_a_res_xml_folder_that_cannot_be_made_is_named_and_not_called_an_existing_file(self):         # plan 6 minors M1 (L400)
        self.fake.remote_codes["mkdir -p res/xml"] = 96
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("res/xml could not be made in the copy on the lease", err)
        self.assertNotIn("exists already", err)
        self.assertFalse([s for s in self.fake.ssh_scripts() if "gradlew assembleRelease" in s])
        make = next(s for s in self.fake.ssh_scripts() if "mkdir -p res/xml" in s)
        self.assertIn("mkdir -p res/xml || exit 96; set -C; test ! -e", make)                          # the mkdir has its own code, and the noclobber test its own
        self.fake.remote_codes["mkdir -p res/xml"] = 95
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("exists already on the lease", err)                                               # 95 keeps its text

    def test_a_refused_swap_that_never_looked_at_the_temporary_name_does_not_remove_it(self):         # plan 6 minors M1 (L413)
        self.fake.remote_codes["mv -f"] = 99
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        cleanups = [s for s in self.fake.ssh_scripts() if "rm -f -- res/xml/deepqa_network_security_config.xml" in s]
        self.assertEqual(len(cleanups), 1)
        self.assertNotIn(".AndroidManifest.xml.deepqa", cleanups[0].split("rm -f --")[1])                # the config file is removed again, a name that was there before is not ours
        self.fake.remote_codes["mv -f"] = 1                                                             # any other failure got past the check: the name is ours, and goes
        self.fake.timeline.clear()
        self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        cleanups = [s for s in self.fake.ssh_scripts() if "rm -f -- res/xml/deepqa_network_security_config.xml" in s]
        self.assertEqual(len(cleanups), 1)
        self.assertIn(".AndroidManifest.xml.deepqa", cleanups[0].split("rm -f --")[1])

    def test_a_config_file_that_exists_on_the_lease_is_never_overwritten(self):
        self.fake.remote_codes["set -C"] = 95
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--cleartext-sandbox")
        self.assertEqual(code, 4, out + err)
        self.assertIn("exists", err)
        self.assertFalse([s for s in self.fake.ssh_scripts() if "gradlew assembleRelease" in s])


class Parts(unittest.TestCase):
    """The SDK parts a React Native build asks for (Task 14, round 1): read from the version catalogue the live run recorded, pinned by the lock, installed only when the human agreed."""

    def test_the_recorded_catalogue_asks_for_four_parts_and_the_lock_pins_all_of_them(self):
        asks = build_app.sdk_asks(CATALOG)
        self.assertEqual(asks, ["platforms;android-37", "build-tools;37.0.0", "ndk;27.1.12297006", "cmake;3.22.1"])
        pinned, unpinned = build_app.pinned_parts(asks, LOCK)
        self.assertEqual(unpinned, [])
        self.assertEqual(pinned["platforms;android-37"], ("android-build", "platform-37"))                    # `android-37` is answered by the platform `37.0`
        self.assertEqual({v[0] for v in pinned.values()}, {"android-build"})
        self.assertEqual(build_app.sdk_asks("nothing = 1"), [])
        pinned, unpinned = build_app.pinned_parts(["ndk;99.0.1", "platforms;android-35"], LOCK)
        self.assertEqual((unpinned, pinned["platforms;android-35"][0]), (["ndk;99.0.1"], "android-sdk"))

    def test_a_catalogue_with_hostile_text_asks_for_nothing_odd(self):
        text = 'compileSdk = "37; rm -rf /"\nbuildTools = "37.0.0\\n"\nndkVersion = "27.1"\n'
        self.assertEqual(build_app.sdk_asks(text), ["ndk;27.1", "cmake;3.22.1"])


class RemoteParts(Base):
    def build_remote(self, *extra, expect=0):
        return self.build("--where", "lease:lease-one", *extra, expect=expect)

    def setUp(self):
        super().setUp()
        self.plant_lease()
        self.calls = []
        present = []
        self.present = present

        def text(machine, relative):
            return CATALOG if relative.endswith("libs.versions.toml") else ""

        def parts_present(machine, paths_):
            self.calls.append(("present", list(paths_)))
            return [p for p in paths_ if p in present]

        def install_parts(machine, names):
            self.calls.append(("install", list(names)))
        for name, func in (("text", text), ("parts_present", parts_present), ("install_parts", install_parts)):
            patcher = mock.patch.object(build_app.Lease, name, func)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_missing_parts_stop_the_build_before_gradle_and_name_the_command(self):
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")
        self.assertEqual(code, 4, err)
        self.assertIn("platforms;android-37", err)
        self.assertIn("provision.py install --tool android-build --packages platform-37,build-tools-37.0.0,ndk-27.1.12297006,cmake-3.22.1 --yes", err)
        self.assertIn("--install-sdk-parts", err)
        self.assertEqual([c for c in self.calls if c[0] == "install"], [])
        self.assertFalse([s for s in self.fake.ssh_scripts() if "gradlew" in s])                 # Gradle never started

    def test_with_the_humans_agreement_they_are_installed_on_the_lease_before_gradle(self):
        out, err = self.build_remote("--install-sdk-parts")
        self.assertEqual([c for c in self.calls if c[0] == "install"], [("install", ["platform-37", "build-tools-37.0.0", "ndk-27.1.12297006", "cmake-3.22.1"])])
        self.assertIn("SDK parts installed", " ".join(self.result()["warnings"]))
        self.assertTrue([s for s in self.fake.ssh_scripts() if "gradlew" in s])

    def test_parts_that_are_there_are_not_installed_again(self):
        self.present.extend(["platforms;android-37.0", "build-tools;37.0.0", "ndk;27.1.12297006", "cmake;3.22.1"])         # the lock's own paths: the folder is android-37.0
        self.build_remote("--install-sdk-parts")
        self.assertEqual([c for c in self.calls if c[0] == "install"], [])
        self.assertEqual([c for c in self.calls if c[0] == "present"][0][1], ["platforms;android-37.0", "build-tools;37.0.0", "ndk;27.1.12297006", "cmake;3.22.1"])

    def test_the_folders_that_provision_makes_are_the_folders_the_check_finds(self):                  # not a mock of the ask: the real script, in a real SDK folder named by the installer
        import subprocess
        import tempfile
        pinned, _unpinned = build_app.pinned_parts(build_app.sdk_asks(CATALOG), LOCK)
        paths_ = [build_app.real_path(ask, pinned, LOCK) for ask in pinned]
        self.assertIn("platforms;android-37.0", paths_)
        with tempfile.TemporaryDirectory() as tmp:
            for pkg in ("platform-37", "build-tools-37.0.0", "ndk-27.1.12297006", "cmake-3.22.1"):
                folder = provision.sdk_package_dir("android-build", pkg, LOCK, {"DEEP_QA_TOOLS_DIR": tmp})
                folder.mkdir(parents=True)
                (folder / "source.properties").write_text("Pkg.Revision=1\n", encoding="utf-8")
            self.assertTrue((Path(tmp) / "android-build").exists() or any(Path(tmp).rglob("android-37.0")), "the installer's own name for the platform folder")
            root = next(p for p in Path(tmp).rglob("android-37.0")).parents[1]
            out = subprocess.run(["bash", "-c", build_app.parts_script(paths_)], env={"ANDROID_HOME": str(root), "PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=30).stdout
            self.assertEqual(sorted(out.split()), sorted(paths_))                                     # all four are found, platform 37 included
            self.assertEqual(subprocess.run(["bash", "-c", build_app.parts_script(["platforms;android-37"])], env={"ANDROID_HOME": str(root), "PATH": os.environ["PATH"]},
                                            capture_output=True, text=True, timeout=30).stdout.split(), [])       # the ask's own name is not a folder

    def test_a_part_the_lock_does_not_pin_stops_the_build_with_its_name(self):
        with mock.patch.object(build_app.Lease, "text", lambda machine, relative: 'compileSdk = "37"\nndkVersion = "99.1.1"\n' if relative.endswith("toml") else ""):
            code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one", "--install-sdk-parts")
        self.assertEqual(code, 4, err)
        self.assertIn("ndk;99.1.1", err)
        self.assertIn("does not pin", err)


class RemoteFlutter(Base):
    FRAMEWORK = "flutter"

    def test_flutter_telemetry_is_off_on_a_lease_too(self):
        self.plant_lease()
        self.build("--where", "lease:lease-one")
        scripts = self.fake.ssh_scripts()
        build = next(script for script in scripts if "build apk" in script)
        self.assertIn("FLUTTER_SUPPRESS_ANALYTICS=true", build)
        self.assertIn("flutter --suppress-analytics build apk --debug", build)
        probe = next(script for script in scripts if "flutter --suppress-analytics --version" in script)      # not the preflight facts, which also ask `node --version`
        self.assertIn("FLUTTER_SUPPRESS_ANALYTICS=true", probe)
        self.assertIn("flutter --suppress-analytics --version --machine", probe)
        self.assertFalse([script for script in scripts if "--disable-analytics" in script])
        self.assertEqual(self.result()["where"], "lease:lease-one")


class ApkEdges(Base):
    """What `--apk` may name, and what `stage` opens."""

    def plant(self, rel="a.apk", data=APK_BYTES):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def refused(self, *args, code):
        result, _out, err = self.main("build-android-debug", "--run", self.run_id, *args)
        self.assertEqual(result, code, err)
        self.nothing_written()
        self.assertEqual([argv for argv in self.fake.runs() if argv[0].endswith("aapt2")], [])         # it was refused before anything read it
        return err

    def test_a_link_that_leaves_the_project_is_refused(self):
        outside = make_project(self, {"real.apk": "x"})
        (outside / "real.apk").write_bytes(APK_BYTES)
        (self.root / "link.apk").symlink_to(outside / "real.apk")
        self.refused("--apk", "link.apk", code=2)

    def test_a_link_to_a_file_inside_the_project_is_the_file_it_names(self):
        self.plant("real/app-debug.apk")
        (self.root / "link.apk").symlink_to(self.root / "real/app-debug.apk")
        self.build("--apk", "link.apk")
        self.assertEqual((self.mobile() / "app.apk").read_bytes(), APK_BYTES)

    def test_a_folder_is_refused(self):
        (self.root / "folder.apk").mkdir()
        self.refused("--apk", "folder.apk", code=2)

    def test_a_file_of_the_state_folder_is_refused(self):
        err = self.refused("--apk", ".deep-qa/scope.yml", code=2)
        self.assertIn("state folder", err)
        (self.root / "other.apk").symlink_to(self.root / ".deep-qa/scope.yml")                           # a link into it is the file it names
        self.refused("--apk", "other.apk", code=2)

    def test_a_file_over_the_size_limit_is_refused(self):
        path = self.root / "huge.apk"
        with open(str(path), "wb") as handle:
            handle.truncate(build_app.APK_LIMIT + 1)                                                    # sparse: no disk is used
        err = self.refused("--apk", "huge.apk", code=2)
        self.assertIn("larger than", err)

    def test_stage_opens_the_source_without_following_a_link_and_checks_what_it_opened(self):
        folder = common.paths.run_dir(self.root, self.run_id)
        real = self.plant()
        (self.root / "link.apk").symlink_to(real)
        (self.root / "dir.apk").mkdir()
        os.mkfifo(str(self.root / "pipe.apk"))
        for name in ("link.apk", "dir.apk", "pipe.apk", "missing.apk"):
            with self.assertRaises(Stop, msg=name) as caught:
                build_app.stage(folder, self.root / name)
            self.assertEqual(caught.exception.code, 4, name)
        with mock.patch.object(build_app, "APK_LIMIT", len(APK_BYTES) - 1):
            with self.assertRaises(Stop) as caught:
                build_app.stage(folder, real)
        self.assertEqual(caught.exception.code, 4)
        self.assertEqual([p.name for p in (folder / "mobile").iterdir()], [])                           # no half-copy was left
        temp, sha = build_app.stage(folder, real)
        self.assertEqual((temp.read_bytes(), sha), (APK_BYTES, hashlib.sha256(APK_BYTES).hexdigest()))


# ---------------------------------------------------------------- the real step runner and the helpers

SESSION_LEASE = "lease-1a2b3c4d"
PUSHED_SHA = "0123456789abcdef0123456789abcdef01234567"
NOT_A_REPOSITORY = "the project is not a git repository with a commit"


class PushedCopy(Base):
    """A build inside the project copy that `remote.py push` leaves on a lease (`~/deep-qa-run/<lease>/project`, no `.git`, `pushed.json` next to it): the copy as pushed is built, and only on that evidence."""

    def setUp(self):
        super().setUp()
        self.put(".deep-qa/scope.yml", SCOPE_LOOPBACK)
        self.source = self.root                                                        # the git work tree the copy is made from
        self.home = make_project(self, {})
        self.make_copy()

    def make_copy(self, parent=None, name="project", evidence=True):
        """The copy as `push` makes it: `git archive HEAD` extracted into `<home>/<parent>/<lease>/<name>` (the plugin's `.deep-qa` state is sent beside it, on its own), the evidence next to it."""
        self.session = self.home / (parent or lease.REMOTE_DIR) / SESSION_LEASE
        shutil.rmtree(str(self.session), ignore_errors=True)
        folder = self.session / name
        folder.mkdir(parents=True)
        archive = subprocess.run(["git", "-C", str(self.source), "archive", "HEAD"], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(folder)], input=archive, check=True)
        shutil.copytree(str(self.source / ".deep-qa"), str(folder / ".deep-qa"))
        self.root = folder
        if evidence:
            self.write_evidence()

    def write_evidence(self, **changes):
        data = {"schema": lease.PUSH_EVIDENCE_SCHEMA, "lease": SESSION_LEASE, "project": "project", "project_sha": PUSHED_SHA}
        data.update(changes)
        path = self.session / lease.PUSH_EVIDENCE
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)
        return path

    def refused(self, text=NOT_A_REPOSITORY):
        code, out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, out + err)
        self.assertIn(text, err)
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.nothing_written()
        return err

    def test_preflight_finds_the_project_in_the_copy_and_asks_git_nothing(self):
        text = self.preflight()
        self.assertIn("ok", next(line for line in text.splitlines() if "project" in line))
        self.assertEqual([argv for argv in self.fake.runs() if argv[0] == "git"], [])
        self.assertEqual(self.fake.steps(), [])

    def test_the_build_runs_its_steps_on_a_scratch_copy_of_the_files_of_the_copy_and_not_of_the_state_folder(self):
        self.put("scratch.txt", "a file of the copy that git never saw")
        self.put(".deep-qa/notes/leak.txt", "state of the run: it never reaches a build")
        before = tree_digest(self.root)
        self.build()
        self.assertEqual(self.fake.copy_listing, ["app.json", "package-lock.json", "package.json", "scratch.txt"])
        self.assertEqual(self.fake.steps()[0][:2], ["npm", "ci"])
        self.assertEqual([e for e in self.fake.timeline if e[0] in ("pipe", "ssh", "fetch")], [])                 # no `git archive`, no lease
        self.assertEqual([argv for argv in self.fake.runs() if argv[0] == "git"], [])
        for cwd in self.fake.step_cwds:
            self.assertTrue(Path(cwd).resolve().is_relative_to(self.tmp.resolve()), cwd)                         # outside the project, under TMPDIR
            self.assertFalse(Path(cwd).resolve().is_relative_to(self.root.resolve()), cwd)
        self.assertEqual(os.listdir(str(self.tmp)), [])
        self.assertEqual(tree_digest(self.root), before)                                                         # the copy itself is untouched
        self.assertFalse((self.root / "node_modules").exists())
        self.assertEqual((self.mobile() / "app.apk").read_bytes(), APK_BYTES)

    def test_build_json_and_the_ledger_name_the_pushed_copy_and_its_sha(self):
        out, _err = self.build()
        result = self.result()
        self.assertEqual((result["source"], result["project_sha"], result["where"], result["dirty"]), ("pushed-copy", PUSHED_SHA, "local", None))
        self.assertEqual(json.loads(out)["source"], "pushed-copy")
        notes = [line for line in self.everything_written().splitlines() if '"android-debug"' in line]
        self.assertTrue(notes)
        self.assertTrue(all("pushed-copy" in line and PUSHED_SHA in line for line in notes), notes)

    def test_a_copy_past_a_cap_is_stopped_before_anything_is_built_and_leaves_no_scratch_folder(self):         # plan 6 minors M1 (L816)
        self.assertEqual((build_app.COPY_MAX_ENTRIES, build_app.COPY_MAX_BYTES), (400000, 8 * GIB))
        for name, low in (("COPY_MAX_ENTRIES", 1), ("COPY_MAX_BYTES", 10), ("COPY_TIMEOUT_S", -1.0)):
            with self.subTest(cap=name), mock.patch.object(build_app, name, low):
                code, out, err = self.main("build-android-debug", "--run", self.run_id)
                self.assertEqual(code, 4, out + err)
                self.assertIn("the copy of the project is too large or took too long to copy: nothing was built", err)
                self.assertEqual(self.fake.steps(), [])
                self.assertEqual(os.listdir(str(self.tmp)), [])
                self.nothing_written()
        self.build()                                                                                      # the real caps hold this copy

    def test_a_copy_that_takes_longer_than_the_limit_is_stopped_by_the_clock(self):
        ticks = iter(range(0, 10 ** 6, 1000))
        with mock.patch.object(build_app, "CLOCK", lambda: next(ticks)):
            code, out, err = self.main("build-android-debug", "--run", self.run_id)
        self.assertEqual(code, 4, out + err)
        self.assertIn("took too long to copy", err)
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_a_file_that_cannot_be_read_is_named_by_its_relative_path_and_the_reason(self):                    # plan 6 minors M1 (L817)
        real = os.open

        def refuse(path, *args, **kwargs):
            if str(path).endswith("/package.json") and str(self.root) in str(path):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=refuse):
            err = self.refused("the copy of the project could not be read (package.json: Permission denied)")
        self.assertNotIn(str(self.root), err)
        self.assertNotIn(str(self.home), err)

    def test_a_git_work_tree_records_no_source_and_runs_git_as_before(self):
        self.root = self.source
        self.build()
        self.assertNotIn("source", self.result())
        self.assertNotIn("project_sha", self.result())
        self.assertTrue([argv for argv in self.fake.runs() if argv[0] == "git"])
        self.assertTrue([e for e in self.fake.timeline if e[0] == "pipe"])

    def test_the_same_copy_without_the_evidence_is_refused_as_before(self):
        (self.session / lease.PUSH_EVIDENCE).unlink()
        self.refused()
        self.assertIn(NOT_A_REPOSITORY, self.preflight(expect=4))

    def test_a_marker_inside_the_project_folder_never_counts(self):
        (self.session / lease.PUSH_EVIDENCE).unlink()
        forged = json.dumps({"schema": lease.PUSH_EVIDENCE_SCHEMA, "lease": SESSION_LEASE, "project": "project", "project_sha": PUSHED_SHA})
        for rel in (lease.PUSH_EVIDENCE, ".deep-qa/" + lease.PUSH_EVIDENCE, "sub/" + lease.PUSH_EVIDENCE):
            self.put(rel, forged)
        self.refused()
        self.assertIn(NOT_A_REPOSITORY, self.preflight(expect=4))

    def test_evidence_that_is_not_what_push_writes_beside_the_project_is_refused(self):
        def bad_schema():
            self.write_evidence(schema="deep-qa/pushed-copy@0")

        def other_lease():
            self.write_evidence(lease="lease-99999999")

        def other_folder():
            self.write_evidence(project="elsewhere")

        def not_a_sha():
            self.write_evidence(project_sha="not-a-commit")

        def no_sha():
            self.write_evidence(project_sha=None)

        def not_json():
            self.write_evidence().write_text("{broken", encoding="utf-8")

        def a_link():
            real = self.write_evidence()
            elsewhere = self.home / "elsewhere.json"
            real.rename(elsewhere)
            real.symlink_to(elsewhere)

        def group_writable():
            self.write_evidence().chmod(0o664)

        def a_folder():
            (self.session / lease.PUSH_EVIDENCE).unlink()
            (self.session / lease.PUSH_EVIDENCE).mkdir()

        def too_big():
            self.write_evidence(note="x" * 10_000)

        def other_parent():
            self.make_copy(parent="elsewhere")

        def other_name():
            self.make_copy(name="app-copy")
            self.write_evidence(project="app-copy")

        for case in (bad_schema, other_lease, other_folder, not_a_sha, no_sha, not_json, a_link, group_writable, a_folder, too_big, other_parent, other_name):
            with self.subTest(case.__name__):
                self.make_copy()
                case()
                self.refused()

    def foreign(self, *paths):
        """A patch of `os.lstat` that reports another owner for exactly these paths (the real ones, and the same paths as spelled): the owner check of `pushed_copy_sha` is told its folder or file is somebody else's,
        without a chown (the suite also runs as a user who may not give a file away)."""
        names = {os.fspath(p) for p in paths} | {os.path.realpath(p) for p in paths}
        real = os.lstat

        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if os.fspath(path) in names:
                fields = list(info)
                fields[4] = info.st_uid + 1                                        # st_uid
                return os.stat_result(fields)
            return info
        return mock.patch.object(lease.os, "lstat", lstat)

    def test_a_copy_whose_evidence_session_folder_or_project_folder_is_not_this_users_is_refused(self):        # plan 6 minors M2 (L818, L819)
        for what, paths in (("the evidence file", [self.session / lease.PUSH_EVIDENCE]), ("the session folder", [self.session]), ("the project folder", [self.root])):
            with self.subTest(what), self.foreign(*paths):
                self.assertIsNone(lease.pushed_copy_sha(self.root))
                self.refused()
        self.assertEqual(lease.pushed_copy_sha(self.root), PUSHED_SHA)                                         # the control: the same copy, owned by this user, is accepted
        mine = os.geteuid()
        with mock.patch.object(lease.os, "geteuid", lambda: mine + 1):                                         # and another user's id makes all three foreign at once
            self.assertIsNone(lease.pushed_copy_sha(self.root))

    def test_a_group_writable_session_and_project_folder_are_still_a_real_copy(self):                         # `push` makes them with `mkdir -p` under the login's umask (0002 on Ubuntu): only the owner is checked
        for folder in (self.session, self.root):
            folder.chmod(0o775)
        self.assertEqual(lease.pushed_copy_sha(self.root), PUSHED_SHA)
        self.build()

    def test_copy_file_follows_no_link_on_the_way_and_none_at_the_end(self):                                     # plan 6 minors M2 (L819)
        self.put("gradlew", "#!/bin/sh\n")
        self.put("real/gradlew", "#!/bin/sh\n")
        self.assertEqual(build_app.copy_file(self.root, "gradlew"), self.root / "gradlew")                      # a plain file
        self.assertEqual(build_app.copy_file(self.root, "real/gradlew"), self.root / "real/gradlew")
        (self.root / "gradlew").unlink()
        (self.root / "gradlew").symlink_to("real/gradlew")                                                     # a link to a file inside the copy
        self.assertIsNone(build_app.copy_file(self.root, "gradlew"))
        (self.root / "linked").symlink_to("real")                                                              # a link to a folder inside the copy
        self.assertIsNone(build_app.copy_file(self.root, "linked/gradlew"))                                     # a file below a linked folder
        self.assertIsNone(build_app.copy_file(self.root, "real"))                                              # a folder is not a file
        self.assertIsNone(build_app.copy_file(self.root, "real/../gradlew"))
        self.assertIsNone(build_app.copy_file(self.root, "missing"))
        ctx = types.SimpleNamespace(root=self.root, pushed_sha=PUSHED_SHA)
        self.assertFalse(build_app.head_has(ctx, "gradlew"))                                                   # the same answer through the preflight's question
        self.assertFalse(build_app.head_has(ctx, "linked/gradlew"))
        self.assertTrue(build_app.head_has(ctx, "real/gradlew"))

    def test_the_project_folder_itself_may_not_be_a_link(self):
        real = self.session / "real"
        (self.session / "project").rename(real)
        (self.session / "project").symlink_to(real)
        self.root = self.session / "project"
        self.refused()

    def test_a_link_that_stays_inside_the_copy_is_copied_as_a_link(self):
        self.put("docs/real.txt", "text")
        (self.root / "docs/link.txt").symlink_to("real.txt")
        (self.root / "docs-link").symlink_to("docs")
        seen = {}
        original = self.fake.step

        def spy(argv, env, cwd, timeout, log):
            for rel in ("docs/link.txt", "docs-link"):
                path = Path(cwd) / rel
                if os.path.islink(str(path)):
                    seen.setdefault(rel, os.readlink(str(path)))
            return original(argv, env, cwd, timeout, log)
        with mock.patch.object(build_app, "STEP", spy):
            self.build()
        self.assertEqual(seen, {"docs/link.txt": "real.txt", "docs-link": "docs"})
        self.assertTrue((self.root / "docs/link.txt").is_symlink())

    def test_a_link_that_leaves_the_copy_stops_the_build_before_any_step(self):
        outside = self.home / "outside.txt"
        outside.write_text("not part of the project", encoding="utf-8")
        cases = {"relative": ("docs/out.txt", "../../outside.txt"), "absolute": ("abs.txt", str(outside)),
                 "through a link up": ("through.txt", "up/../outside.txt"), "to the state folder": ("state.txt", ".deep-qa/scope.yml")}
        self.put("docs/keep.txt", "x")
        (self.root / "up").symlink_to(".")                                                                     # `up/..` is the folder above the copy, whatever the names say
        for label, (rel, target) in cases.items():
            with self.subTest(label):
                (self.root / rel).symlink_to(target)
                err = self.refused("a link that leaves the copy of the project")
                self.assertIn(rel, err)
                self.assertNotIn(str(self.home), err)                                                          # no path of the machine is shown
                (self.root / rel).unlink()
        self.assertEqual(os.listdir(str(self.tmp)), [])

    def test_a_file_that_is_neither_regular_nor_a_folder_nor_a_link_stops_the_build(self):
        os.mkfifo(str(self.root / "pipe"))
        self.refused("is not a regular file")

    def test_build_var_and_cleartext_sandbox_apply_as_they_do_to_a_git_build(self):
        self.fake.manifest = manifest_fixture()
        self.build("--build-var", URL_VAR, "--build-var", "EXPO_PUBLIC_FLAVOR=qa", "--cleartext-sandbox")
        install, prebuild, gradle = self.fake.step_envs
        self.assertNotIn("EXPO_PUBLIC_FLAVOR", install)
        for env in (prebuild, gradle):
            self.assertEqual((env["EXPO_PUBLIC_API_URL"], env["EXPO_PUBLIC_FLAVOR"]), ("http://127.0.0.1:8080", "qa"))
        for env in self.fake.step_envs:
            self.assertEqual(set(env) - ALLOWED_ENV - {"EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"}, set())
        manifest_at = MANIFEST_DIR["expo"] + "/AndroidManifest.xml"
        self.assertIn(ATTR, self.fake.seen[-1][1][manifest_at])                                                  # the patch is made in the scratch copy, after the prebuild
        self.assertNotIn(".deep-qa", self.fake.seen[-1][1])
        result = self.result()
        self.assertEqual((result["build_vars"], result["test_patches"], result["source"]), (["EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"], ["cleartext-loopback"], "pushed-copy"))

    def test_apk_and_where_lease_do_not_read_the_evidence(self):
        self.put("debug/app-debug.apk", "x")
        (self.root / "debug/app-debug.apk").write_bytes(APK_BYTES)
        self.build("--apk", "debug/app-debug.apk")
        self.assertEqual((self.result()["where"], "source" in self.result()), ("supplied", False))
        self.plant_lease()
        code, out, err = self.main("build-android-debug", "--run", self.run_id, "--where", "lease:lease-one")                  # a build on another lease ships `git archive HEAD`: a copy without git is refused, as before
        self.assertEqual(code, 4, out + err)
        self.assertIn(NOT_A_REPOSITORY, err)


class PickScriptRuns(unittest.TestCase):
    """`_pick_script` run for real, in the shells that a lease (bash) and a Mac (bash) give it and in dash: a candidate counts only when its path, with every link followed, stays below the copy's folder `D`."""
    BINS = ("node_modules/.bin/expo", "../../node_modules/.bin/expo")

    def setUp(self):
        self.base = make_project(self, {"outside/expo": "#!/bin/sh\n"})
        (self.base / "outside/expo").chmod(0o755)
        self.copy = self.base / "home/build"
        (self.copy / "apps/shop/node_modules/.bin").mkdir(parents=True)
        (self.copy / "node_modules/.bin").mkdir(parents=True)
        (self.copy / "node_modules/expo/bin").mkdir(parents=True)
        (self.copy / "node_modules/expo/bin/cli").write_text("#!/bin/sh\n")
        (self.copy / "node_modules/expo/bin/cli").chmod(0o755)
        self.step = build_app.Step("expo prebuild", (self.BINS[0], "prebuild"), "apps/shop", 30, (), self.BINS)

    def picked(self, shell, folder=None):
        script = 'D=%s; cd "$D"/%s && %secho "$B"' % (shlex.quote(str(folder or self.copy)), self.step.cwd, build_app._pick_script(self.step))
        done = subprocess.run([shell, "-c", script], capture_output=True, text=True, timeout=30, cwd="/")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout.strip()

    def shells(self):
        return [s for s in ("/bin/bash", "/bin/dash") if os.path.exists(s)]

    def test_a_link_that_leaves_the_copy_is_skipped_and_the_next_place_is_tried(self):
        (self.copy / "apps/shop/node_modules/.bin/expo").symlink_to(self.base / "outside/expo")
        (self.copy / "node_modules/.bin/expo").symlink_to("../expo/bin/cli")                                     # as npm links a package's binary: inside the copy
        for shell in self.shells():
            self.assertEqual(self.picked(shell), "../../node_modules/.bin/expo", shell)

    def test_a_link_that_stays_inside_the_copy_is_picked_and_so_is_a_plain_file(self):
        (self.copy / "apps/shop/node_modules/.bin/expo").symlink_to("../../../../node_modules/expo/bin/cli")
        for shell in self.shells():
            self.assertEqual(self.picked(shell), "node_modules/.bin/expo", shell)
        (self.copy / "apps/shop/node_modules/.bin/expo").unlink()
        (self.copy / "apps/shop/node_modules/.bin/expo").write_text("#!/bin/sh\n")
        (self.copy / "apps/shop/node_modules/.bin/expo").chmod(0o755)
        for shell in self.shells():
            self.assertEqual(self.picked(shell), "node_modules/.bin/expo", shell)

    def test_the_copy_may_itself_be_reached_through_a_link_and_a_folder_that_only_shares_its_prefix_is_not_inside(self):
        lane = self.base / "lane"
        lane.symlink_to(self.copy)
        (self.copy / "apps/shop/node_modules/.bin/expo").symlink_to("../../../../node_modules/expo/bin/cli")
        for shell in self.shells():
            self.assertEqual(self.picked(shell, lane), "node_modules/.bin/expo", shell)
        sibling = self.base / "home/build-other"
        sibling.mkdir()
        (sibling / "expo").write_text("#!/bin/sh\n")
        (sibling / "expo").chmod(0o755)
        (self.copy / "apps/shop/node_modules/.bin/expo").unlink()
        (self.copy / "apps/shop/node_modules/.bin/expo").symlink_to(sibling / "expo")                          # `.../build-other` begins with `.../build` and is not below it
        for shell in self.shells():
            self.assertEqual(self.picked(shell), "node_modules/.bin/expo", shell)                                 # none counts: the first place is run, as it always was

    def test_a_machine_that_cannot_resolve_a_path_accepts_no_candidate(self):
        (self.copy / "apps/shop/node_modules/.bin/expo").write_text("#!/bin/sh\n")
        (self.copy / "apps/shop/node_modules/.bin/expo").chmod(0o755)
        (self.copy / "node_modules/.bin/expo").symlink_to("../expo/bin/cli")
        script = 'D=%s; cd "$D"/%s && realpath() { return 1; }; readlink() { return 1; }; %secho "$B"' % (shlex.quote(str(self.copy)), self.step.cwd, build_app._pick_script(self.step))
        done = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=30, cwd="/")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "node_modules/.bin/expo"))                  # the first candidate, which is run and fails as before; no other is chosen on a guess


class RealSeams(unittest.TestCase):
    def test_a_step_past_its_timeout_is_killed_with_its_own_process_group_only(self):
        folder = make_project(self, {})
        log = folder / "step.log"
        beat = folder / "heartbeat"
        script = ("import subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', 'import sys, time\\nwhile True:\\n    open(sys.argv[1], \"a\").write(\"x\")\\n    time.sleep(0.1)', sys.argv[1]])\n"
                  "time.sleep(60)\n")
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        started = time.monotonic()
        code = build_app._step([sys.executable, "-c", script, str(beat)], dict(os.environ), str(folder), 2.0, log)
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 30)
        self.assertGreater(beat.stat().st_size, 0)                                    # the grandchild was running
        time.sleep(0.3)
        size = beat.stat().st_size
        time.sleep(1.0)
        self.assertEqual(beat.stat().st_size, size)                                   # and is not any more: the whole group of the step was stopped
        self.assertIsNone(bystander.poll())                                           # a process of ours outside the step's group is untouched

    def test_a_step_returns_its_exit_code_and_writes_its_output_to_the_log(self):
        folder = make_project(self, {})
        log = folder / "step.log"
        code = build_app._step([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], dict(os.environ), str(folder), 30.0, log)
        self.assertEqual(code, 3)
        self.assertEqual(sorted(log.read_text(encoding="utf-8").split()), ["err", "out"])
        self.assertEqual(os.stat(str(log)).st_mode & 0o777, 0o600)
        self.assertEqual(build_app._step(["no-such-command-here"], dict(os.environ), str(folder), 30.0, log), 127)

    def test_mask_lease_hides_each_value_whole_and_a_short_one_as_a_word(self):
        text = "root@203.0.113.9 ran as root; rooted is a word; user bob"
        masked = build_app.mask_lease(text, ["203.0.113.9", "root", "bob"])
        self.assertNotIn("203.0.113.9", masked)
        self.assertNotIn("bob", masked)
        self.assertNotIn("root@", masked)
        self.assertIn("rooted", masked)
        self.assertEqual(build_app.mask_lease("nothing here", []), "nothing here")

    def test_the_tail_of_a_log_is_cleaned_of_terminal_controls(self):
        self.assertEqual(build_app.clean_tail("ok\x1b[31mred\x1b[0m\ttab\r\nline\x07" + chr(0x202E) + "end"), "ok?[31mred?[0m\ttab\nline??end")

    def test_the_checksum_line_without_a_checksum_is_a_warning_and_with_one_is_none(self):
        self.assertIn("distributionSha256Sum", build_app.wrapper_warning(WRAPPER))
        self.assertIsNone(build_app.wrapper_warning(WRAPPER + "distributionSha256Sum=" + "a" * 64 + "\n"))
        self.assertIn("distributionSha256Sum", build_app.wrapper_warning(WRAPPER + "#distributionSha256Sum=" + "a" * 64 + "\n"))

    def test_the_compile_sdk_of_a_gradle_file(self):
        for text, number in (("compileSdk 35", 35), ("compileSdk = 36", 36), ("compileSdkVersion 34", 34), ("compileSdkVersion = 35\n", 35),
                             ("compileSdk rootProject.ext.compileSdkVersion", None), ("", None), ("compileSdk = libs.versions.compile.get().toInt()", None)):
            self.assertEqual(build_app.compile_sdk(text), number, text)
        self.assertEqual(build_app.compile_sdk(GRADLE_BUILD), 35)

    def test_the_java_major_version(self):
        for text, number in (('openjdk version "17.0.21" 2026-10-20', 17), ('java version "1.8.0_402"', 8), ('openjdk version "21" 2026-09-16', 21), ("", None), ("nothing", None)):
            self.assertEqual(build_app.java_major(text), number, text)

    def test_the_real_pipe_copies_a_stream_between_two_commands_and_reports_a_failing_end(self):
        folder = make_project(self, {"a.txt": "hello"})
        target = folder / "out"
        target.mkdir()
        code, message = build_app._pipe(["tar", "-c", "a.txt"], ["tar", "-x", "-C", str(target)], dict(os.environ), str(folder), 30.0)
        self.assertEqual((code, message), (0, ""))
        self.assertEqual((target / "a.txt").read_text(encoding="utf-8"), "hello")
        code, message = build_app._pipe(["tar", "-c", "missing.txt"], ["tar", "-x", "-C", str(target)], dict(os.environ), str(folder), 30.0)
        self.assertNotEqual(code, 0)
        self.assertTrue(message)
        self.assertEqual(build_app._pipe(["no-such-command-here"], ["tar", "-x"], dict(os.environ), str(folder), 30.0)[0], 127)
        self.assertEqual(build_app._pipe(["tar", "-c", "a.txt"], ["no-such-command-here"], dict(os.environ), str(folder), 30.0)[0], 127)


if __name__ == "__main__":
    unittest.main()
