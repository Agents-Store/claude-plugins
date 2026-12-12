"""The live Android run (Task 14 of plan 4): one rented Elastic Metal machine, one emulator, two demo apps, the answers to the UNVERIFIED list.

One class, one lease. `setUpClass` does the free work first (downloads, the backend image, the Expo repository, the sandbox), then orders the machine, checks that it
is ours (the first paid step), and prepares it; the cleanup that deletes it, and a sweep by tag that must find nothing, is registered before the order
(`lease_harness.leased`). Tests run in numbered order (`unittest` sorts by name) because they share the machine; each says which item of the UNVERIFIED list it settles.

Run it (from the plugin folder, with the Scaleway names and `DEEP_QA_SSH_KEY` in the environment):

    DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 python3 -B -m unittest tests.live.test_live_android -v

It skips by itself without them, and in the default suite. `DEEP_QA_LIVE_RECORD=1` also keeps the recorded outputs under `tests/fixtures/<tool>/live/`
(through `record.rewrite`; a recording that still holds the machine's address or login is refused).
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
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import android_apps as apps  # noqa: E402
import harness  # noqa: E402
import lease_harness as lh  # noqa: E402
from helpers import APIQA, DEEPQA, FIXTURES, MOBQA  # noqa: E402

import adbtool  # noqa: E402
import devstate  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import mobile_results  # noqa: E402
import monkey_cmd  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402

DEVICE = MOBQA / "device.py"
MAESTRO = MOBQA / "maestro_cmd.py"
MONKEY = MOBQA / "monkey_cmd.py"
MOBSEC = MOBQA / "mobsec_cmd.py"
TRAFFIC = MOBQA / "traffic_cmd.py"
BUILD = MOBQA / "build_app.py"
CODIFY = DEEPQA / "codify.py"
SANDBOX = DEEPQA / "sandbox.py"
FLOWS = DEEPQA / "flows.py"
DETECT = DEEPQA / "detect.py"
ROLE_MATRIX = APIQA / "role_matrix.py"
SERIAL = kvm.SERIAL
APP_A, APP_B = "app-a", "app-b"
ROLE = "shopper"
DEFAULT_API = devstate.APIS[0]
UP_TIMEOUT_S = 1500.0
TOOLS_NEEDED = ("android-sdk", "temurin-jdk", "maestro", "jadx", "mobsfscan", "mobsf", "yq", "python-slim", "debian-slim", "node", "mitmproxy2swagger")

HEALTH_FLOW = """appId: {package}
name: health
---
- launchApp:
    clearState: true
- tapOn:
    id: "apiurl"
- inputText: "{url}"
- hideKeyboard
- tapOn:
    id: "healthc"
- assertVisible: "Api is Up"
"""

BALANCE_FLOW = """appId: {package}
name: balance
---
- launchApp:
    clearState: true
- tapOn:
    id: "apiurl"
- inputText: "{url}"
- hideKeyboard
- tapOn:
    id: "healthc"
- assertVisible: "Api is Up"
- tapOn:
    id: "login1"
- tapOn:
    id: "loginemail_editText"
- inputText: ${{MAESTRO_USERNAME}}
- tapOn:
    id: "login_password_editText"
- inputText: ${{MAESTRO_PASSWORD}}
- hideKeyboard
- tapOn:
    id: "loginbttn"
- assertVisible: "Dashboard"
- tapOn: "My Balance"
- assertVisible: "Your Balance is.*"
"""


def tail(text: str, n: int = 700) -> str:
    return (text or "").strip()[-n:]


class AndroidLive(unittest.TestCase):
    session: lh.LeaseSession
    pins: dict
    answers: Dict[str, Any]

    # ------------------------------------------------------------------ the set-up: free work first, then the machine

    @classmethod
    def setUpClass(cls) -> None:
        cls.pins = apps.targets()
        cls.A, cls.B = cls.pins["app_a"], cls.pins["app_b"]
        cls.answers = {}
        cls.session = lh.leased(cls, apps=[(APP_A, cls.A["package"]), (APP_B, cls.B["package"])])
        live = cls.session
        cls.root = live.root
        cls.run_id = live.run_id
        cls.work = Path(tempfile.mkdtemp(prefix="deep-qa-android-dl-"))
        cls.addClassCleanup(shutil.rmtree, str(cls.work), True)
        cls.addClassCleanup(cls.local_cleanup)                 # registered after the machine's cleanup, so it runs first: the device and the sandbox stop, then the machine goes
        cls.need_tools()
        live.environ.update(cls.accounts_env())
        cls.prepare_apps()
        cls.sandbox_up()
        if os.environ.get("DEEP_QA_LIVE_LOCAL_ONLY") == "1":          # development: the free half only, to try the pieces that need no machine
            return
        if live.attached:
            cls.answers.update(live.extras.get("answers", {}))
            if "ours" not in cls.answers:
                cls.answers["ours"] = live.verify_ours()
            if not live.record().get("prepared_at"):                          # ordered by an earlier run of this development session, never prepared
                started = time.monotonic()
                cls.answers["prepare"] = live.prepare()
                cls.answers["prepare_s"] = round(time.monotonic() - started, 1)
            live.extras["answers"] = cls.answers
            lh.save_keep(live)
            return
        created = live.create(int(os.environ.get(lh.TTL_VAR) or lh.DEFAULT_TTL_MINUTES), os.environ.get(lh.ZONE_VAR))
        cls.answers["create"] = created
        cls.answers["ours"] = live.verify_ours()                     # the first paid step: is the machine ours, by tag and by name?
        started = time.monotonic()
        cls.answers["prepare"] = live.prepare()
        cls.answers["prepare_s"] = round(time.monotonic() - started, 1)
        cls.answers["timings"] = live.timings.seconds()
        live.extras["answers"] = cls.answers
        lh.save_keep(live)

    @classmethod
    def need_tools(cls) -> None:
        missing = []
        lock = provision.load_lock()
        for name in TOOLS_NEEDED:
            entry = lock["tools"][name]
            try:
                if entry["source"] == "docker":
                    ok, detail = provision._docker_state(name, entry, provision.RUNNER)
                elif entry["source"] == "android-sdk":
                    ok, detail = True, ""
                else:
                    ok, detail = provision._file_state(name, entry, lock, os.environ)
            except Exception as exc:                      # a tool the lock cannot even judge is a tool that is not there
                ok, detail = False, type(exc).__name__
            if not ok:
                missing.append("%s (%s)" % (name, detail))
        if missing:
            raise unittest.SkipTest("install first, with the human's yes: %s" % "; ".join(missing))

    @classmethod
    def accounts_env(cls) -> Dict[str, str]:
        """Two demo accounts of the run, made now: a random name and password each, never stored."""
        import secrets
        env = {}
        for who in ("SHOPPER", "NEIGHBOUR"):
            env["DQ_LIVE_USER_%s" % who] = "dq_%s_%s" % (who.lower(), secrets.token_hex(3))
            env["DQ_LIVE_PASS_%s" % who] = "Dq-%s" % secrets.token_hex(8)
        return env

    @classmethod
    def prepare_apps(cls) -> None:
        """App A's APK and source (downloaded into new folders, checked), the backend image, App B's repository: all of it free, before anything is ordered."""
        live = cls.session
        a = cls.A
        apk_dir = cls.root / ".live" / "apk"
        apk_dir.mkdir(parents=True, exist_ok=True)
        cls.apk = apps.fetch_pinned(a["apk"]["url"], a["apk"]["sha256"], a["apk"]["bytes"], apk_dir / "dvba.apk") if not (apk_dir / "dvba.apk").exists() else apk_dir / "dvba.apk"
        if apps.sha256_of(cls.apk) != a["apk"]["sha256"]:
            raise AssertionError("the APK on disk is not the pinned one")
        src_dir = cls.work / "src"
        src_dir.mkdir()
        archive = apps.fetch_pinned(a["source"]["url"], a["source"]["sha256"], a["source"]["bytes"], src_dir / "source.tgz")
        backend = apps.unpack_backend(archive, cls.work / "backend", a["source"]["backend_dir"])
        cls.db_password = apps.new_password()
        (backend / "Dockerfile").write_text(apps.pinned_dockerfile((backend / "Dockerfile").read_text(), a["backend_images"]["node"]), encoding="utf-8")
        config = backend / "config" / "config.json"
        config.write_text(apps.configured_database(config.read_text(), cls.db_password), encoding="utf-8")
        cls.tag = apps.image_tag(a["commit"])
        for key in ("node", "mysql"):
            ref = "%s@%s" % (a["backend_images"][key]["image"], a["backend_images"][key]["digest"])
            code, _o, err = harness.docker("image", "inspect", ref, timeout=60.0)
            if code != 0:
                code, _o, err = harness.docker("pull", ref, timeout=1800.0)
                if code != 0:
                    raise unittest.SkipTest("cannot pull %s: %s" % (ref, tail(err, 200)))
        cls.addClassCleanup(lambda: harness.docker("image", "rm", cls.tag))
        code, _o, err = harness.docker(*apps.build_argv(live.run_id, cls.tag, backend)[1:], timeout=1800.0)
        if code != 0:
            raise AssertionError("the backend image did not build: %s" % tail(err))
        database = cls.root / "dvba" / "database"
        database.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(backend / "database" / "schema+data.sql"), str(database / "schema+data.sql"))
        (cls.root / "compose.yml").write_text(apps.compose_text(cls.tag, a["backend_images"]["mysql"], "dvba/database", cls.db_password, a["source"]["port"]), encoding="utf-8")
        cls.make_expo_repo()

    @classmethod
    def tool_path(cls) -> str:
        lock = provision.load_lock()
        return str(provision.release_path("node", lock, os.environ) / "bin") + os.pathsep + os.environ.get("PATH", "")

    @classmethod
    def make_expo_repo(cls) -> None:
        """App B: the pinned template, the exact pinned expo, one lockfile (no code of the project runs: `--ignore-scripts`), one commit, in the project folder."""
        b = cls.B
        root = cls.root
        if (root / ".git").is_dir() and (root / "package-lock.json").is_file():          # a development session attached to a project that already has its repository
            return
        env = {"PATH": cls.tool_path(), "HOME": str(cls.work), "npm_config_cache": str(cls.work / "npm-cache"), "CI": "1", "NO_UPDATE_NOTIFIER": "1"}
        pack = cls.work / "pack"
        pack.mkdir()
        for argv in apps.expo_template_commands(env, pack, b):
            code, out, err = provision.run_command(argv, env=env, cwd=str(pack), timeout=300.0)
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
        code, out, err = provision.run_command(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"], env=env, cwd=str(root), timeout=900.0)
        if code != 0:
            raise AssertionError("npm install --package-lock-only failed: %s" % tail(err))
        git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.test", "-c", "init.defaultBranch=main"]
        exclude = root / ".git" / "info" / "exclude"
        subprocess.run(git + ["init", "-q", str(root)], check=True, timeout=60)
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".live/\ncompose.yml\ndvba/\nflows/\n", encoding="utf-8")
        for argv in (git + ["-C", str(root), "add", "-A"], git + ["-C", str(root), "commit", "-q", "-m", "demo expo app"]):
            subprocess.run(argv, check=True, timeout=120)

    @classmethod
    def sandbox_up(cls) -> None:
        """App A's backend in this machine's sandbox; the scope then names its port (confirmed again: the human's step, played by the harness) and the two demo roles."""
        live = cls.session
        done = live.script(SANDBOX, "up", "--run", live.run_id, "--compose", "compose.yml", timeout=1200.0)
        if done[0] != 0:
            raise AssertionError("sandbox up failed (exit %d): %s" % (done[0], tail(done[2])))
        env = json.loads((paths.run_dir(cls.root, live.run_id) / "env.json").read_text(encoding="utf-8"))
        cls.backend_port = int(env["services"]["api"][str(cls.A["source"]["port"])])
        cls.backend_url = "http://%s:%d" % (harness.LOOPBACK, cls.backend_port)
        cls.wait_backend()
        live.environ.update(cls.register_accounts())
        text = lh.scope_text(budget=live_budget(live), apps=[(APP_A, cls.A["package"]), (APP_B, cls.B["package"])], backend_port=cls.backend_port,
                             roles=["shopper", "neighbour"])
        text = text.replace("  - name: shopper\n", "  - name: shopper\n    token: ${DQ_LIVE_TOKEN_SHOPPER}\n", 1)
        text = text.replace("  - name: neighbour\n", "  - name: neighbour\n    token: ${DQ_LIVE_TOKEN_NEIGHBOUR}\n", 1)
        os.environ.update({k: v for k, v in live.environ.items() if k.startswith("DQ_LIVE_")})          # the guard parses the scope in this process too
        lh.write_scope(cls.root, live.run_id, text)

    @classmethod
    def wait_backend(cls) -> None:
        deadline = time.monotonic() + 240
        last = ""
        while time.monotonic() < deadline:
            try:
                status, body = cls.http("GET", "/api/health/check")
                if status == 200:
                    return
                last = "status %d" % status
            except OSError as exc:
                last = type(exc).__name__
            time.sleep(5)
        raise AssertionError("the demo backend did not answer in time (%s)" % last)

    @classmethod
    def http(cls, method: str, path: str, payload: Optional[dict] = None, token: Optional[str] = None) -> Tuple[int, bytes]:
        import urllib.request
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = apps.enc_body(payload) if payload is not None else None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(urllib.request.Request(cls.backend_url + path, data=data, headers=headers, method=method), timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    @classmethod
    def register_accounts(cls) -> Dict[str, str]:
        env = cls.session.environ
        tokens = {}
        for who in ("SHOPPER", "NEIGHBOUR"):
            body = {"username": env["DQ_LIVE_USER_%s" % who], "password": env["DQ_LIVE_PASS_%s" % who]}
            cls.http("POST", "/api/user/register", body)
            status, raw = cls.http("POST", "/api/user/login", body)
            token = apps.dec_body(raw)["data"]["accessToken"]
            tokens["DQ_LIVE_TOKEN_%s" % who] = token
        return tokens

    @classmethod
    def local_cleanup(cls) -> None:
        """Stop the device and the sandbox of this run and remove what carries its label: only this run's objects."""
        live = cls.session
        if os.environ.get("DEEP_QA_LIVE_LEAVE_UP") == "1":              # development only: the device and the sandbox stay up for a try by hand (stop them with device.py down and sandbox.py down)
            return
        for argv in ((DEVICE, "down", "--run", live.run_id), (SANDBOX, "down", "--run", live.run_id)):
            try:
                live.script(*argv, timeout=300.0)
            except Exception:
                pass
        try:
            sandbox.remove_tool_containers(cls.root, live.run_id)
        except Exception:
            pass
        left = harness.labelled_objects(live.run_id)
        for name in left["containers"]:
            harness.docker("rm", "-f", name)
        for name in left["networks"]:
            harness.docker("network", "rm", name)
        for name in left["volumes"]:
            harness.docker("volume", "rm", "-f", name)

    # ------------------------------------------------------------------ helpers

    def script(self, path: Path, *args: str, timeout: float = 900.0, ok: Optional[Tuple[int, ...]] = (0,)) -> Tuple[int, str, str]:
        code, out, err = self.session.script(path, *args, timeout=timeout)
        if ok is not None and code not in ok:
            raise AssertionError("%s %s exited %d: %s" % (path.name, args[0] if args else "", code, tail(err or out)))
        return code, out, err

    def adb(self, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
        """An adb command of the run's own infrastructure on the device (the test plays the run: nothing here touches the app's data)."""
        lock = provision.load_lock()
        env = kvm.local_env(lock, self.session.environ)
        return kvm.run(["adb", "-s", SERIAL, *args], env, timeout)

    def guarded(self, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
        dev = devstate.load(self.root, self.run_id)
        lock = provision.load_lock()
        env = kvm.local_env(lock, self.session.environ)
        return kvm.run(adbtool.guarded(self.root, self.run_id, dev, args, timeout=timeout), env, timeout)

    def record(self, tool: str, name: str, text: str) -> None:
        lh.record_output(self.session, tool, name, text)

    def lease_ssh(self, command: str, timeout: float = 300.0) -> str:
        code, out, err = self.session.ssh(command, timeout)
        if code != 0:
            raise AssertionError("ssh command exited %d: %s" % (code, tail(err or out, 300)))
        return out

    def device_up(self) -> bool:
        return devstate.load(self.root, self.run_id) is not None

    def ensure_device(self) -> None:
        """The emulator of this run, up (test 02 starts it; a test run alone, in a development session, starts it here)."""
        if self.device_up():
            return
        self.script(DEVICE, "up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", str(self.session.lease_id), "--api", str(DEFAULT_API), "--app", APP_A,
                    timeout=UP_TIMEOUT_S)

    INFRA_MARKS = ("device offline", "Device server died", "Unknown error", "not found")

    def restart_device(self) -> None:
        """The emulator of this run, stopped and started again, with App A on it: the recovery from a device that Maestro found offline (the live run met it often, see the notes)."""
        self.script(DEVICE, "down", "--run", self.run_id, ok=None)
        self.ensure_app()

    def run_flow(self, flow: str, name: str, *, role: Optional[str] = None, attempts: int = 3) -> Path:
        """`maestro_cmd.py test` of one flow until it passes; the folder of the passing run. A failure that names the device (offline, a driver that died) is the infrastructure's, not
        the app's: the device is restarted and the flow runs again, at most `attempts` times, and every try is counted in the answers. Any other failure ends it at once."""
        tries = []
        for attempt in range(1, attempts + 1):
            extra = ["--role", role] if role else []
            code, out, err = self.script(MAESTRO, "test", "--run", self.run_id, "--flow", flow, *extra, timeout=900.0, ok=None)
            folder = self.latest_maestro_dir()
            report = folder / "report.xml"
            try:
                passed = name in mobile_results.passed_flows(report)
            except ValueError:
                passed = False
            if passed:
                tries.append("passed")
                self.answers.setdefault("flow_tries", {})[name] = tries
                return folder
            text = (report.read_text(encoding="utf-8", errors="replace") if report.is_file() else "") + ((folder / "run.log").read_text(errors="replace") if (folder / "run.log").is_file() else "")
            infra = any(mark in text for mark in self.INFRA_MARKS) or not report.is_file()
            tries.append("infrastructure" if infra else "failed")
            if not infra or attempt == attempts:
                break
            self.restart_device()
        self.answers.setdefault("flow_tries", {})[name] = tries
        raise AssertionError("the flow %s did not pass (%s): %s" % (name, ", ".join(tries), tail(err or out)))

    def ensure_app(self) -> None:
        """App A installed on that emulator (test 04 installs it through the forwarded server)."""
        self.ensure_device()
        if self.guarded("shell", "pm", "list", "packages", self.A["package"])[1].strip() != "package:%s" % self.A["package"]:
            self.script(MAESTRO, "install", "--run", self.run_id, "--apk", ".live/apk/dvba.apk")
        flows = self.root / "flows"
        flows.mkdir(exist_ok=True)
        for name, text in (("health", HEALTH_FLOW), ("balance", BALANCE_FLOW)):
            (flows / (name + ".yaml")).write_text(text.format(package=self.A["package"], url=self.backend_url), encoding="utf-8")

    # ------------------------------------------------------------------ 01 the machine

    def test_01_lease_create_prepare_and_timings(self):
        """Settles: Scaleway tags with a colon, the deadline before ready, the price and the timings of an Elastic Metal order, the licence plan shown first."""
        live = self.session
        rec = live.record()
        self.assertEqual(rec["run_id"], self.run_id)
        self.assertRegex(rec["name"], r"^deepqa-%s-[a-z0-9]{4,12}$" % re.escape(self.run_id))
        ours = self.answers["ours"]
        self.assertEqual(ours["tags"], ["deep-qa", "run:%s" % self.run_id])            # the colon form is what Scaleway keeps
        self.assertTrue(ours["found_by_name"])
        self.assertTrue(rec["deadline_how"].startswith(("systemd-run:", "sleeper:")))
        timings = self.answers.get("timings") or {}                                       # a development session that attached to a machine an earlier run ordered has none
        if timings:
            self.assertTrue(timings["armed_before_ready"], timings)                      # the timer existed before the machine was ready
            self.assertTrue(timings["ours_checked_before_ready"], timings)              # and the machine was shown to be ours (tags, name, filter) before it was ready
        self.assertTrue(rec.get("licence_plan_shown"))
        self.assertEqual((self.answers.get("prepare") or {}).get("kvm", "rw"), "rw")
        summary = {"offer": rec.get("offer"), "zone": rec.get("zone"), "price_per_hour": rec.get("price_per_hour"), "fee": rec.get("fee"), "tags": ours["tags"],
                   "deadline_how": rec["deadline_how"].split(":")[0], "timings": timings, "prepare_s": self.answers.get("prepare_s"),
                   "prepared_tools": (self.answers.get("prepare") or {}).get("tools")}
        self.record("android", "lease-timings.json", json.dumps(summary, indent=2, sort_keys=True))

    # ------------------------------------------------------------------ 02 the emulator

    def test_02_emulator_up_and_adb_through_the_tunnel(self):
        """Settles TOOLS 10 items 3, 4, 5 and the UNVERIFIED lines of android-emulator.md: avdmanager prompts, /dev/kvm mode, recipe A end to end, the console, the pid."""
        live = self.session
        facts = self.lease_ssh("stat -c '%a %U:%G' /dev/kvm; id -nG; id -un")
        self.record("android", "kvm-mode.txt", facts)
        mode, _groups, _user = facts.strip().splitlines()[:3]
        self.assertTrue(self.lease_ssh("test -r /dev/kvm && test -w /dev/kvm && echo rw").strip() == "rw")
        started = time.monotonic()
        code, out, err = self.script(DEVICE, "up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", str(live.lease_id), "--api", str(DEFAULT_API), "--app", APP_A,
                                     "--save-snapshot", timeout=UP_TIMEOUT_S)
        up_s = round(time.monotonic() - started, 1)
        self.record("android", "device-up.json", out)
        self.answers["device_up_s"] = up_s
        devices = self.adb("devices")[1]
        self.record("android", "adb-devices.txt", devices)
        self.assertRegex(devices, r"emulator-5554\s+device")
        self.assertEqual(self.guarded("shell", "getprop", "sys.boot_completed")[1].strip(), "1")
        props = {key: self.guarded("shell", "getprop", key)[1].strip() for key in ("ro.build.version.sdk", "ro.build.tags", "ro.product.cpu.abi", "ro.build.type")}
        self.record("android", "getprop.json", json.dumps(props, indent=2, sort_keys=True))
        self.assertEqual(props["ro.build.version.sdk"], str(DEFAULT_API))
        self.assertEqual(self.guarded("shell", "input", "tap", "10", "10")[0], 0)
        shot = paths.run_dir(self.root, self.run_id) / "evidence" / "android" / "live.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        self.script(DEVICE, "screenshot", "--run", self.run_id, "--out", str(shot))
        self.assertEqual(shot.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        # the console through the forwarded server, the process the host's stop script reads, the prompt avdmanager did not ask
        console = self.adb("emu", "avd", "snapshot", "list")
        self.record("android", "emu-snapshot-list.txt", console[1] + console[2])
        cmdline = self.lease_ssh("pgrep -a -u \"$(id -un)\" -f 'avd deepqa' | head -3")
        self.answers["emulator_cmdline_shows_avd"] = "-avd deepqa" in cmdline
        self.record("android", "emulator-cmdline.txt", re.sub(r"/\S+/", "/", cmdline))
        flags = self.lease_ssh("e=$(find ~ -name emulator -type f -perm -u+x 2>/dev/null | head -1); \"$e\" -help-all 2>&1 | grep -iE 'read-only|metrics|no-snapshot' | head -12")
        self.record("android", "emulator-flags.txt", flags)
        self.assertTrue(self.device_up())

    def test_03_unzipped_packages_work_without_sdkmanager_or_licence_files(self):
        """Settles TOOLS 10 items 1 and 2 (the ruling): the pinned zips, unpacked by this plugin, are what avdmanager and the emulator use, with no sdkmanager and no licenses/ folder."""
        self.ensure_device()
        lock = provision.load_lock()
        packages = lock["tools"]["android-sdk"]["packages"]
        out = self.lease_ssh("cd deep-qa-run/deep-qa/scripts && python3 -B -c \"import provision,os,json; l=provision.load_lock(); "
                             "print(provision.mobile_env(l, os.environ)['ANDROID_HOME'])\"").strip()
        sdk = out.splitlines()[-1]
        self.assertTrue(sdk.startswith("/"))
        found = {}
        for name in ("platform-tools", "emulator", "build-tools-36.0.0", "system-image-35"):
            rel = packages[name]["path"].replace(";", "/")
            text = self.lease_ssh("cat %s/%s/source.properties" % (sdk, rel))
            match = re.search(r"Pkg\.Revision=(\S+)", text)
            found[name] = match.group(1) if match else None
        self.record("android", "package-revisions.json", json.dumps(found, indent=2, sort_keys=True))
        for name, revision in found.items():
            self.assertTrue(revision, name)
            self.assertEqual(revision.split(".")[0], packages[name]["revision"].split(".")[0].lstrip("0") or "0", name)
        self.assertEqual(self.lease_ssh("test -e %s/licenses && echo licences || echo none" % sdk).strip(), "none")        # no licenses/ folder: ours writes none
        self.answers["licenses_folder"] = "none"
        self.assertTrue(self.device_up())                                                                                    # the emulator booted from them in test 02

    # ------------------------------------------------------------------ 04 app A on the device and its backend

    def test_04_app_reaches_its_sandbox_backend_through_reverse_forwards(self):
        """Settles recipe D and the `-R` / `adb reverse` pair on the same port numbers, and `adb install` through the forwarded server (TOOLS 10 item 5)."""
        self.ensure_device()
        out = self.script(MAESTRO, "install", "--run", self.run_id, "--apk", ".live/apk/dvba.apk")[1]
        self.record("maestro", "install.txt", out)
        reverses = self.adb("reverse", "--list")[1]
        self.record("android", "reverse-list.txt", reverses)
        self.assertIn("tcp:%d" % self.backend_port, reverses)
        self.assertEqual(self.guarded("shell", "pm", "list", "packages", self.A["package"])[1].strip(), "package:%s" % self.A["package"])
        flows = self.root / "flows"
        flows.mkdir(exist_ok=True)
        (flows / "health.yaml").write_text(HEALTH_FLOW.format(package=self.A["package"], url=self.backend_url), encoding="utf-8")
        self.script(MAESTRO, "check", "--run", self.run_id, "--flow", "flows/health.yaml")
        folder = self.run_flow("flows/health.yaml", "health")                                          # "Api is Up": the app reached its backend through the reverse and the `-R`
        self.record("maestro", "test-health.txt", (folder / "run.log").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------ 05 Maestro

    def test_05_maestro_flow_with_junit_on_api_35_or_34(self):
        """Settles TOOLS 10 item 6 and the Maestro UNVERIFIED list: the device through the forwarded server, API 35, MAESTRO_<NAME> variables, the shapes of the files it writes."""
        self.ensure_app()
        last = self.run_flow("flows/health.yaml", "health")
        report = last / "report.xml"
        self.record("maestro", "report.xml", report.read_text(encoding="utf-8"))
        for name in ("manifest.json", "commands.json"):
            for found in sorted(last.rglob(name))[:1]:
                self.record("maestro", name, found.read_text(encoding="utf-8"))
        listing = "\n".join(sorted(str(p.relative_to(last)) for p in last.rglob("*") if p.is_file()))
        self.record("maestro", "folder-listing.txt", listing)
        self.answers["maestro_api"] = DEFAULT_API
        self.script(MAESTRO, "check", "--run", self.run_id, "--flow", "flows/balance.yaml")
        self.run_flow("flows/balance.yaml", "balance", role=ROLE)                                      # a role variable typed the demo account's name and password
        self.assertEqual(devstate.APIS[0], self.answers["maestro_api"])                                  # the default API is the one that works

    def latest_maestro_dir(self) -> Path:
        base = paths.run_dir(self.root, self.run_id) / "mobile" / "maestro"
        numbers = sorted(int(p.name) for p in base.iterdir() if p.name.isdigit())
        self.assertTrue(numbers, "Maestro left no folder")
        return base / str(numbers[-1])

    # ------------------------------------------------------------------ 06 Monkey

    def test_06_a_monkey_seed_is_replayed(self):
        """Settles the Monkey UNVERIFIED lines: the same seed gives the same injected events; the real wording of its output; pidof; the exit codes."""
        self.ensure_app()
        dev = devstate.load(self.root, self.run_id)
        words = monkey_cmd.monkey_args(dev.app, 1234, 60, 200)
        outputs = []
        for _ in range(2):
            self.script(DEVICE, "reset", "--run", self.run_id)
            code, out, err = self.guarded(*words, timeout=300.0)
            outputs.append((code, out, err))
        self.assertEqual([c for c, _o, _e in outputs], [0, 0], tail(outputs[0][2]))
        sending = [[line for line in o.splitlines() if line.startswith(":Sending")] for _c, o, _e in outputs]
        self.assertTrue(sending[0], "Monkey printed no :Sending line")
        self.assertEqual(sending[0], sending[1])
        injected = [re.search(r"Events injected: (\d+)", o) for _c, o, _e in outputs]
        self.assertTrue(all(injected), tail(outputs[0][1]))
        self.assertEqual(injected[0].group(1), injected[1].group(1))
        self.record("monkey", "run-output.txt", outputs[0][1][-6000:] + "\n--- stderr\n" + outputs[0][2][-1000:])
        code, out, err = self.script(MONKEY, "run", "--run", self.run_id, "--seed", "1234", "--count", "60", "--throttle", "200", timeout=900.0, ok=None)
        self.record("monkey", "run-note.txt", out + err)
        self.assertEqual(code, 0, tail(err or out))

    # ------------------------------------------------------------------ 07 static security

    def test_07_mobile_static_security(self):
        """Settles TOOLS 10 item 8: mobsfscan, MobSF offline with no route out, jadx; and the mobsfscan SARIF shape."""
        code, out, err = self.script(MOBSEC, "mobsfscan", "--run", self.run_id, ok=None)
        self.record("mobsfscan", "scan-note.json", out)
        self.assertEqual(code, 0, tail(err or out))
        code, out, err = self.script(MOBSEC, "jadx", "--run", self.run_id, "--apk", ".live/apk/dvba.apk", ok=None)
        self.record("jadx", "run-note.json", out)
        self.assertEqual(code, 0, tail(err or out))
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "ran")
        started = time.monotonic()
        code, out, err = self.script(MOBSEC, "mobsf", "--run", self.run_id, "--apk", ".live/apk/dvba.apk", timeout=3000.0, ok=None)
        self.answers["mobsf_scan_s"] = round(time.monotonic() - started, 1)
        self.record("mobsf", "run-note.json", out)
        self.assertEqual(code, 0, tail(err or out))
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["status"], "ran")

    # ------------------------------------------------------------------ 08 traffic

    def test_08_traffic_capture_openapi_and_one_matrix_cell(self):
        """Settles TOOLS 10 item 7 (system CA on API 35) and the traffic UNVERIFIED lines: the CA, the proxy, the addon, the HAR, har2openapi, the matrix."""
        self.ensure_app()
        for attempt in (1, 2, 3):                                                                       # a device that Maestro finds offline gives an empty capture: restart it and take it again
            code, out, err = self.script(TRAFFIC, "ca-install", "--run", self.run_id, timeout=900.0, ok=None)
            self.record("mitm", "ca-install.txt", out + err)
            self.assertEqual(code, 0, tail(err or out))
            code, out, err = self.script(TRAFFIC, "capture", "--run", self.run_id, "--seconds", "120", "--flow", "flows/balance.yaml", timeout=1500.0, ok=None)
            self.record("mitm", "capture.txt", out + err)
            self.answers["capture_tries"] = attempt
            if code == 0:
                break
            self.assertIn("nothing to draw an API from", err + out)
            self.restart_device()
        self.assertEqual(code, 0, tail(err or out))
        har = paths.run_dir(self.root, self.run_id) / "api" / "device.har"
        self.assertTrue(har.is_file())
        data = json.loads(har.read_text(encoding="utf-8"))
        entries = data["log"]["entries"]
        self.assertTrue(entries, "the capture holds no entry")
        self.record("har", "device.har", json.dumps(data, indent=2))
        code, out, err = self.script(TRAFFIC, "openapi", "--run", self.run_id, ok=None)
        self.record("openapi", "traffic-openapi.txt", out + err)
        self.assertEqual(code, 0, tail(err or out))
        draft = paths.run_dir(self.root, self.run_id) / "api" / "openapi-from-har.yml"
        self.record("openapi", "openapi-from-har.yml", draft.read_text(encoding="utf-8"))
        # the role matrix from that draft (the spec must lie inside the project): the demo backend addresses its objects by the token and the body, never by a path, so the draft
        # holds only collections and the matrix has no cell to run; the chain from the capture to the matrix is what is checked here
        specs = self.root / "specs"
        specs.mkdir(exist_ok=True)
        shutil.copy(str(draft), str(specs / "draft.yml"))
        code, out, err = self.script(ROLE_MATRIX, "build", "--run", self.run_id, "--spec", "specs/draft.yml", ok=None)
        self.record("openapi", "matrix-build.json", out)
        self.assertEqual(code, 0, tail(err or out))
        built = lh.last_json(out)
        self.assertEqual(built.get("cells"), 0)
        self.assertEqual(built.get("collections_left_out"), 2)
        self.answers["matrix_cells"] = built.get("cells")

    # ------------------------------------------------------------------ 09 codify

    def test_09_codify_a_maestro_regression_file(self):
        """The passing flows become the project's own tests under .maestro/deep-qa/, and the written file passes `maestro check` and runs again."""
        self.ensure_app()
        run_dir = paths.run_dir(self.root, self.run_id)
        kept = run_dir / "mobile" / "flows"
        kept.mkdir(parents=True, exist_ok=True)
        for name in ("health", "balance"):
            shutil.copy(str(self.root / "flows" / (name + ".yaml")), str(kept / (name + ".yaml")))
        # the screen is read first: uiautomator cannot run while Maestro's driver holds the device's accessibility connection, and the driver stays after a run (see the notes)
        self.guarded("shell", "am", "start", "-n", "%s/.MainActivity" % self.A["package"])
        time.sleep(6)
        code, out, err = self.script(DEVICE, "dump", "--run", self.run_id, "--screen", "main", ok=None)
        self.record("android", "dump-screen.txt", out + err)
        self.assertEqual(code, 0, tail(err or out))
        for name in ("health", "balance"):                                                   # one invocation each: a folder of two flows lost the device between them (see the notes)
            self.run_flow(".deep-qa/runs/%s/mobile/flows/%s.yaml" % (self.run_id, name), name, role=ROLE)
        for name in ("health", "balance"):
            flow = {"id": name, "surface": "android", "role": ROLE, "risk": [], "class": "mutate", "title": "the demo app: %s" % name, "status": "passed",
                    "steps": [{"node": "android:/main", "action": "view", "data": {}}], "spec": "mobile/flows/%s.yaml" % name}
            self.script(FLOWS, "add", "--run", self.run_id, "--flow", json.dumps(flow))
        code, out, err = self.script(CODIFY, "plan", "--run", self.run_id, ok=None)
        self.record("codify", "plan.json", out)
        self.assertEqual(code, 0, tail(err or out))
        self.assertEqual(sorted(f["dst"] for f in lh.last_json(out)["files"]), [".maestro/deep-qa/balance.yaml", ".maestro/deep-qa/health.yaml"])
        code, out, err = self.script(CODIFY, "write", "--run", self.run_id, "--yes", ok=None)
        self.record("codify", "write.json", out)
        self.assertEqual(code, 0, tail(err or out))
        branch = "deep-qa/%s" % self.run_id
        listed = subprocess.run(["git", "-C", str(self.root), "ls-tree", "-r", "--name-only", branch], capture_output=True, text=True, timeout=60).stdout.split()
        self.assertEqual(sorted(p for p in listed if p.startswith(".maestro/")), [".maestro/deep-qa/balance.yaml", ".maestro/deep-qa/health.yaml"])
        # the written file, taken out of the branch into a folder of the project, passes the check and runs again
        again = self.root / "codified"
        again.mkdir(exist_ok=True)
        text = subprocess.run(["git", "-C", str(self.root), "show", "%s:.maestro/deep-qa/health.yaml" % branch], capture_output=True, text=True, timeout=60).stdout
        (again / "health.yaml").write_text(text, encoding="utf-8")
        self.script(MAESTRO, "check", "--run", self.run_id, "--flow", "codified/health.yaml")
        self.run_flow("codified/health.yaml", "health")

    # ------------------------------------------------------------------ 10 App B's build

    def test_10_expo_build_path_and_apk_names(self):
        """Settles TOOLS 10 item 9 as far as the pinned SDK allows: `expo prebuild` is clean by default in the copy of the repository, the build runs on the lease with
        sdkDownload=false and no licences/ folder, and its failure (or its APK) is reported without the machine's address. Expo SDK 58 asks for pieces the lock does not
        pin (platform 37, build-tools 37.0.0, an NDK, CMake): the recorded answer is the step that fails, and the APK names stay open (see building.md)."""
        self.script(DEVICE, "down", "--run", self.run_id, ok=None)                                 # the run's device is App A's: a build of App B is a run without one
        self.script(DETECT, "--write", ok=None)
        before = sorted(p.name for p in self.root.iterdir())
        code, out, err = self.script(BUILD, "build-android-debug", "--run", self.run_id, "--app", APP_B, "--where", "lease:%s" % self.session.lease_id, timeout=4500.0, ok=None)
        self.record("android", "build-output.txt", out + err)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)                  # prebuild cleaned and regenerated android/ in the copy: the project has none
        self.assertFalse((self.root / "android").exists())
        text = out + err
        self.assertNotIn("licenses", text.split("warning:")[-1].lower().replace("no licenses/", ""))          # nothing asked for a licence before the step that failed
        if code == 0:
            build = json.loads((paths.run_dir(self.root, self.run_id) / "mobile" / "build.json").read_text(encoding="utf-8"))
            self.record("android", "build.json", json.dumps(build, indent=2, sort_keys=True))
            self.assertEqual((build["package"], build["framework"], build["sdk"]), (self.B["package"], "expo", "pinned"))
            self.answers["expo_build"] = "built"
        else:
            self.assertEqual(code, 4, tail(text))
            self.assertIn("gradle assembleDebug failed", text)                                    # npm ci and expo prebuild passed, the first step that needs the SDK failed
            self.assertRegex(text, r"NDK not configured|Failed to find target|buildTools|build-tools|platform", )
            self.answers["expo_build"] = "gradle-failed-for-a-missing-sdk-piece"

    # ------------------------------------------------------------------ 11 nothing is left

    def test_11_nothing_is_left_after_the_session(self):
        """Review Focus 1: the sweep by tag returns no machine of this run, the deadline unit is gone, and leases.json has `deleted_at`."""
        live = self.session
        if live.keep:
            self.skipTest("a development session keeps its machine (%s)" % lh.KEEP_VAR)
        self.script(DEVICE, "down", "--run", self.run_id, ok=None)
        state_word = live.delete()
        self.assertIn(state_word, ("deleted", "gone"))
        self.assertEqual(live.sweep_machines(), [])
        rec = live.record()
        self.assertTrue(rec.get("deleted_at"))
        unit = lease.unit_name(str(live.lease_id))
        self.assertFalse(lh._timer_active(unit))


def live_budget(live: lh.LeaseSession) -> float:
    import scope as scope_mod
    return float(scope_mod.load_scope(live.root / paths.STATE_DIR / "scope.yml", os.environ).lease_budget_eur)


if __name__ == "__main__":
    unittest.main()
