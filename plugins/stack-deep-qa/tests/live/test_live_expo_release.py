"""The live check of the Android Release build of an Expo app (final fix wave of plan 4, item B3): one short Elastic Metal lease.

A Debug build of an Expo or React Native app asks a Metro server for its JavaScript, and nothing serves one to an emulator on a rented machine (an iOS Debug build showed the red
"No script URL provided" screen for the same reason). `build_app.py` therefore builds these two as `release`, signed with the project's debug keystore. This class proves it on one
machine: the Expo blank template (App B of `android_targets.json`) is built on the lease, installed on the emulator, launched, and one Maestro flow asserts its first screen and that no
red error screen is up. It is the only class of the wave that spends money: one lease, 60 minutes, deleted right after (`lease_harness.leased` registers the delete and a sweep that must
find nothing before anything is ordered).

Run it (from the plugin folder, with the Scaleway names and `DEEP_QA_SSH_KEY` in the environment, and the tools installed as for `test_live_android.py`):

    DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 DEEP_QA_LIVE_TTL_MINUTES=60 python3 -B -m unittest discover -s tests/live -p 'test_live_expo_release.py' -v

(`discover` on purpose: a foreign `tests` package in site-packages can shadow `python3 -m unittest tests.live.<module>`.)

It skips by itself without them, and in the default suite.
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
from pathlib import Path
from typing import Any, Dict, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import android_apps as apps  # noqa: E402
import lease_harness as lh  # noqa: E402
from helpers import DEEPQA, MOBQA  # noqa: E402

import devstate  # noqa: E402
import kvm  # noqa: E402
import adbtool  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402

DEVICE = MOBQA / "device.py"
MAESTRO = MOBQA / "maestro_cmd.py"
BUILD = MOBQA / "build_app.py"
DETECT = DEEPQA / "detect.py"
APP_B = "app-b"
TTL_MINUTES = 60
UP_TIMEOUT_S = 1500.0

# The Expo blank template shows one line of text on its first screen; its wording changes between SDKs ("Open up App.js ..." and "Open up App.tsx ..."), so the flow asserts the stable start of it. A red
# error screen of React Native says "No script URL provided" (a Debug build with no Metro) or "Unable to load script": neither may be on the screen.
EXPO_FLOW = """appId: {package}
name: expo-release
---
- launchApp:
    clearState: true
- assertVisible: "Open up.*"
- assertNotVisible: ".*No script URL provided.*"
- assertNotVisible: ".*Unable to load script.*"
"""


def tail(text: str, n: int = 700) -> str:
    return (text or "").strip()[-n:]


class ExpoReleaseLive(unittest.TestCase):
    session: lh.LeaseSession
    answers: Dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.pins = apps.targets()
        cls.B = cls.pins["app_b"]
        cls.answers = {}
        cls.session = lh.leased(cls, apps=[(APP_B, cls.B["package"])], ttl_minutes=TTL_MINUTES)
        live = cls.session
        cls.root, cls.run_id = live.root, live.run_id
        cls.work = Path(tempfile.mkdtemp(prefix="deep-qa-expo-rel-"))
        cls.addClassCleanup(shutil.rmtree, str(cls.work), True)
        cls.addClassCleanup(cls.local_cleanup)                 # registered after the machine's cleanup, so it runs first: the device stops, then the machine goes
        cls.need_tools()
        cls.make_expo_repo()
        started = time.monotonic()
        cls.answers["create"] = live.create(TTL_MINUTES, os.environ.get(lh.ZONE_VAR))
        cls.answers["ours"] = live.verify_ours()                # the first paid step: is the machine ours, by tag and by name?
        cls.answers["prepare"] = live.prepare()
        cls.answers["set_up_s"] = round(time.monotonic() - started, 1)

    @classmethod
    def need_tools(cls) -> None:
        missing = []
        lock = provision.load_lock()
        for name in ("android-sdk", "temurin-jdk", "maestro", "node", "yq"):
            entry = lock["tools"][name]
            try:
                if entry["source"] == "android-sdk":
                    ok, detail = True, ""
                elif entry["source"] == "docker":                  # yq runs as a pinned image: it is present when the image is, never by a marker file
                    ok, detail = provision._docker_state(name, entry, provision.RUNNER)
                else:
                    ok, detail = provision._file_state(name, entry, lock, os.environ)
            except Exception as exc:
                ok, detail = False, type(exc).__name__
            if not ok:
                missing.append("%s (%s)" % (name, detail))
        if missing:
            raise unittest.SkipTest("install first, with the human's yes: %s" % "; ".join(missing))

    @classmethod
    def tool_path(cls) -> str:
        lock = provision.load_lock()
        return str(provision.release_path("node", lock, os.environ) / "bin") + os.pathsep + os.environ.get("PATH", "")

    @classmethod
    def make_expo_repo(cls) -> None:
        """App B: the pinned template, the exact pinned expo, one lockfile (no code of the project runs: `--ignore-scripts`), one commit, in the project folder (as `test_live_android.py` makes it)."""
        b, root = cls.B, cls.root
        env = {"PATH": cls.tool_path(), "HOME": str(cls.work), "npm_config_cache": str(cls.work / "npm-cache"), "CI": "1", "NO_UPDATE_NOTIFIER": "1"}
        pack = cls.work / "pack"
        pack.mkdir()
        for argv in apps.expo_template_commands(env, pack, b):
            code, _out, err = provision.run_command(argv, env=env, cwd=str(pack), timeout=300.0)
            if code != 0:
                raise AssertionError("npm pack failed: %s" % tail(err))
        tgz = next(pack.glob("*.tgz"))
        subprocess.run(["tar", "-xzf", str(tgz), "-C", str(root), "--strip-components=1", "--no-same-owner"], check=True, timeout=120)
        package = root / "package.json"
        package.write_text(apps.patch_expo_package_json(package.read_text(), b["expo"], "demo-expo-app"), encoding="utf-8")
        appjson = root / "app.json"
        appjson.write_text(apps.patch_expo_app_json(appjson.read_text(), b["package"], "demo-expo-app"), encoding="utf-8")
        if (root / "gitignore").exists():
            (root / "gitignore").rename(root / ".gitignore")
        code, _out, err = provision.run_command(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"], env=env, cwd=str(root), timeout=900.0)
        if code != 0:
            raise AssertionError("npm install --package-lock-only failed: %s" % tail(err))
        git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.test", "-c", "init.defaultBranch=main"]
        exclude = root / ".git" / "info" / "exclude"
        subprocess.run(git + ["init", "-q", str(root)], check=True, timeout=60)
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("flows/\n", encoding="utf-8")
        for argv in (git + ["-C", str(root), "add", "-A"], git + ["-C", str(root), "commit", "-q", "-m", "demo expo app"]):
            subprocess.run(argv, check=True, timeout=120)

    @classmethod
    def local_cleanup(cls) -> None:
        try:
            cls.session.script(DEVICE, "down", "--run", cls.run_id, timeout=300.0)
        except Exception:
            pass

    # ------------------------------------------------------------------ helpers

    def script(self, path: Path, *args: str, timeout: float = 900.0, ok: Tuple[int, ...] = (0,)) -> Tuple[int, str, str]:
        code, out, err = self.session.script(path, *args, timeout=timeout)
        if ok is not None and code not in ok:
            raise AssertionError("%s %s exited %d: %s" % (path.name, args[0] if args else "", code, tail(err or out, 1500)))
        return code, out, err

    def guarded(self, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
        dev = devstate.load(self.root, self.run_id)
        lock = provision.load_lock()
        env = kvm.local_env(lock, self.session.environ)
        return kvm.run(adbtool.guarded(self.root, self.run_id, dev, args, timeout=timeout), env, timeout)

    def latest_maestro_dir(self) -> Path:
        base = paths.run_dir(self.root, self.run_id) / "mobile" / "maestro"
        numbers = sorted(int(p.name) for p in base.iterdir() if p.name.isdigit())
        self.assertTrue(numbers, "Maestro left no folder")
        return base / str(numbers[-1])

    # ------------------------------------------------------------------ 01 the build

    def test_01_the_expo_app_builds_as_release_on_the_lease(self):
        """`build-android-debug` of an Expo project runs `assembleRelease`, and the APK it keeps is signed (no `-unsigned` name) and is the scope's app."""
        self.script(DETECT, "--write", ok=None)
        where = "lease:%s" % self.session.lease_id
        started = time.monotonic()
        code, out, err = self.script(BUILD, "build-android-debug", "--run", self.run_id, "--app", APP_B, "--where", where, "--install-sdk-parts", timeout=4500.0, ok=None)
        self.answers["expo_release_build_s"] = round(time.monotonic() - started, 1)
        text = out + err
        self.answers["build_output_tail"] = lh.rewrite_recorded(self.session, tail(text, 1500))
        self.assertEqual(code, 0, tail(text, 1500))
        build = json.loads((paths.run_dir(self.root, self.run_id) / "mobile" / "build.json").read_text(encoding="utf-8"))
        self.answers["build"] = {k: build.get(k) for k in ("framework", "variant", "package", "where")}
        self.assertEqual((build["package"], build["framework"], build.get("variant")), (self.B["package"], "expo", "release"))
        self.assertTrue((paths.run_dir(self.root, self.run_id) / "mobile" / "app.apk").is_file())
        self.assertNotIn("assembleDebug", text)

    # ------------------------------------------------------------------ 02 install, launch, one flow

    def test_02_the_release_apk_installs_launches_and_runs_one_flow_with_no_red_screen(self):
        self.script(DEVICE, "up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", str(self.session.lease_id), "--api", str(devstate.APIS[0]), "--app", APP_B,
                    timeout=UP_TIMEOUT_S)
        code, out, err = self.script(MAESTRO, "install", "--run", self.run_id, timeout=600.0)
        self.answers["install"] = lh.rewrite_recorded(self.session, tail(out + err, 400))
        flows = self.root / "flows"
        flows.mkdir(exist_ok=True)
        (flows / "expo-release.yaml").write_text(EXPO_FLOW.format(package=self.B["package"]), encoding="utf-8")
        self.script(MAESTRO, "check", "--run", self.run_id, "--flow", "flows/expo-release.yaml")
        passed = False
        for attempt in (1, 2, 3):                                                  # a lost device is the infrastructure's (the live Android run met it); the app's own failure ends it
            code, out, err = self.script(MAESTRO, "test", "--run", self.run_id, "--flow", "flows/expo-release.yaml", timeout=900.0, ok=None)
            folder = self.latest_maestro_dir()
            import mobile_results
            try:
                passed = "expo-release" in mobile_results.passed_flows(folder / "report.xml")
            except ValueError:
                passed = False
            self.answers.setdefault("flow_attempts", []).append("passed" if passed else ("device-lost" if (folder / mobile_results.LOST_MARKER).is_file() else "failed"))
            if passed or not (folder / mobile_results.LOST_MARKER).is_file():
                break
        self.answers["flow_exit"] = code
        shot = paths.run_dir(self.root, self.run_id) / "evidence" / "android" / "expo-release.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        self.script(DEVICE, "screenshot", "--run", self.run_id, "--out", str(shot), ok=None)
        logcat = self.guarded("logcat", "-d", "-t", "400")[1]
        self.answers["logcat_names_no_script_url"] = "No script URL provided" in logcat
        self.answers["logcat_has_react_native_start"] = bool(re.search(r"ReactNativeJS|ReactNative|Hermes", logcat))
        self.assertFalse(self.answers["logcat_names_no_script_url"], "the app asked for a script URL: the build is not self-contained")
        self.assertTrue(passed, "the Maestro flow did not pass: %s" % tail(err or out, 800))

    # ------------------------------------------------------------------ 03 what the run counted

    def test_03_answers_are_kept(self):
        """The answers of the run, as one recording (no host, no login: `record_output` checks the text first)."""
        times = self.session.timings.seconds()
        self.answers["timings"] = times
        text = json.dumps(self.answers, indent=2, sort_keys=True, default=str)
        lh.record_output(self.session, "android", "expo-release-answers.json", text)
        sys.stderr.write("[expo-release] %s\n" % lh.rewrite_recorded(self.session, text))


if __name__ == "__main__":
    unittest.main()
