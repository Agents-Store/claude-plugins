"""The live iOS run (Task 16 of plan 4): one rented Namespace Mac, one simulator, one demo app, the answers to the UNVERIFIED list of `ios-mac.md`.

One class, one lease. `setUpClass` does the free work first (the Expo repository, the demo backend image and its sandbox), registers the cleanup that destroys the instance (and a sweep by the
run's two labels that must find nothing), and only then orders the Mac, checks that it is ours (the first paid step) and prepares it. The server-side `--duration` is the backstop, never the plan:
the Mac is destroyed right after the last test. Tests run in numbered order (`unittest` sorts by name) because they share the Mac.

Run it (from the plugin folder; `nsc` on PATH, `NSC_TOKEN_FILE` naming a token file, `DEEP_QA_SSH_KEY` naming the lease key with its `.pub`):

    DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1 DEEP_QA_LIVE_MAC=namespace python3 -B -m unittest tests.live.test_live_ios -v

It skips by itself without them, and in the default suite. `DEEP_QA_LIVE_MINUTES` sets the Mac's server-side duration (default 120, at most 150: the owner's ceiling is EUR 20 of machine time per live run,
and Namespace is counted at its overage price). `DEEP_QA_LIVE_RECORD=1` also keeps the recorded outputs under `tests/fixtures/<tool>/live/` (through `record.rewrite`; a recording that still holds
the instance id or its cluster is refused). With `DEEP_QA_LIVE_LOCAL_ONLY=1` this class skips: it brings a sandbox up, and local-only mode opens no port.

The Scaleway Apple silicon live check stays pending: no Mac mini was in stock on 2026-12-12, and the tests ran on Namespace.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import android_apps as apps  # noqa: E402
import harness  # noqa: E402
import lease_harness as lh  # noqa: E402
from helpers import DEEPQA, MOBQA  # noqa: E402

import build_app  # noqa: E402
import devstate  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import macssh  # noqa: E402
import mobile_results  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402

DEVICE = MOBQA / "device.py"
MAESTRO = MOBQA / "maestro_cmd.py"
MOBSEC = MOBQA / "mobsec_cmd.py"
BUILD = MOBQA / "build_app.py"
SANDBOX = DEEPQA / "sandbox.py"
DETECT = DEEPQA / "detect.py"
LEASE_PY = DEEPQA / "lease.py"
APP_A, APP_B = "app-a", "app-b"
LIVE_ENV, LEASE_ENV, MAC_ENV = "DEEP_QA_LIVE", "DEEP_QA_LIVE_LEASE", "DEEP_QA_LIVE_MAC"
MINUTES_VAR = "DEEP_QA_LIVE_MINUTES"
DEFAULT_MINUTES, MAX_MINUTES = 120, 150
SHAPE = "6x14"
UP_TIMEOUT_S = 1200.0
BUDGET_EUR = 20.0
TOOLS_NEEDED = ("mobsf", "jadx")                         # run on this machine: the pinned MobSF image (offline) and the decompiler it asks for; the Mac needs only its JDK and Maestro
LAUNCH_FLOW = """appId: {bundle}
name: launch
---
- launchApp:
    clearState: true
- assertVisible: "Open up.*"
"""


def tail(text: str, n: int = 700) -> str:
    return (text or "").strip()[-n:]


def missing_environment(environ: Mapping[str, str]) -> List[str]:
    """Names (never values) of what a live Namespace run still needs; empty when it can start."""
    found: List[str] = []
    for name, want in ((LIVE_ENV, "1"), (LEASE_ENV, "1"), (MAC_ENV, "namespace")):
        if environ.get(name) != want:
            found.append("%s=%s" % (name, want))
    if shutil.which("nsc", path=environ.get("PATH")) is None:
        found.append("nsc on PATH")
    token = environ.get("NSC_TOKEN_FILE", "")
    if token and not os.path.isfile(token):
        found.append("NSC_TOKEN_FILE (a readable file)")
    key = environ.get(lease.SSH_KEY_VAR, "")
    if not key or not (os.path.isfile(key) and os.path.isfile(key + ".pub")):
        found.append("%s (a private key with its .pub)" % lease.SSH_KEY_VAR)
    return found


def lease_environment(environ: Mapping[str, str]) -> Dict[str, str]:
    """What `lease.py` and the tools get: the token file by path, the key path, and the little a command needs to run. No Scaleway name at all."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "DEEP_QA_TOOLS_DIR", "TMPDIR", "NSC_TOKEN_FILE", lease.SSH_KEY_VAR)
    return {name: environ[name] for name in keep if name in environ}


class NsSession:
    """A temporary project with a run and, once `create` has run, one rented Namespace Mac of that run. Only instances that carry this run's two labels are ever acted on."""

    def __init__(self, root: Path, run_id: str, environ: Mapping[str, str]) -> None:
        self.root, self.run_id = root, run_id
        self.environ = dict(environ)
        self.lease_id: Optional[str] = None
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.deleted = False
        self.created_at_iso = ""

    def _run(self, argv: Sequence[str], timeout: float, extra_env: Optional[Mapping[str, str]] = None) -> Tuple[int, str, str]:
        env = lease_environment(self.environ)
        env.update(extra_env or {})
        done = subprocess.run(list(argv), env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout, done.stderr

    def lease_cmd(self, *args: str, timeout: float = 600.0) -> Tuple[int, str, str]:
        return self._run([sys.executable, "-B", str(LEASE_PY), "--root", str(self.root), *args], timeout)

    def script(self, path: Path, *args: str, timeout: float = 900.0, extra_env: Optional[Mapping[str, str]] = None) -> Tuple[int, str, str]:
        return self._run([sys.executable, "-B", str(path), "--root", str(self.root), *args], timeout, extra_env)

    def nsc(self, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
        return self._run(["nsc", *args], timeout)

    def records(self) -> List[dict]:
        try:
            data = json.loads(lease.leases_file(self.root).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def record(self) -> dict:
        for rec in self.records():
            if rec.get("run_id") == self.run_id and (self.lease_id is None or rec.get("id") == self.lease_id):
                return rec
        return {}

    def create(self, minutes: int) -> dict:
        self.started_at = time.time()
        self.created_at_iso = lease.iso(self.started_at)
        code, out, err = self.lease_cmd("create", "--kind", "namespace-macos", "--run", self.run_id, "--shape", SHAPE, "--minutes", str(minutes), "--yes", timeout=1200.0)
        created = lh.last_json(out)
        if code != 0 or not created.get("lease"):
            raise AssertionError("lease.py create failed (exit %d): %s" % (code, tail(err or out)))
        self.lease_id = str(created["lease"])
        return created

    def prepare(self) -> dict:
        code, out, err = self.lease_cmd("prepare", "--run", self.run_id, "--lease", str(self.lease_id), "--surface", "ios", timeout=3 * 3600.0)
        if code != 0:
            raise AssertionError("lease.py prepare failed (exit %d): %s" % (code, tail(err or out)))
        return lh.last_json(out)

    def ssh(self, command: str, timeout: float = 300.0) -> Tuple[int, str, str]:
        """One command on the Mac through the lease's own hop. Its text is the Mac's: use it, never print or commit it unrewritten."""
        argv = lease.lease_argv(self.root, self.record(), lease_environment(self.environ), command)
        return self._run(argv, timeout)

    def forbidden_values(self) -> List[str]:
        rec = self.record()
        return [str(v) for v in (rec.get("server_id"), rec.get("cluster")) if v]

    def run_instances(self) -> List[dict]:
        """This run's instances at Namespace (both labels), by `nsc list`. Stop (AssertionError) when the list cannot be read."""
        code, out, err = self.nsc("list", "--all", "--label", "app=deep-qa", "--label", "%s=%s" % (lease.NS_RUN_LABEL, self.run_id), "-o", "json")
        if code != 0:
            raise AssertionError("nsc list failed (exit %d): %s" % (code, tail(err, 200)))
        return lease.ns_items(lease._ns_json(out))

    def all_ours(self) -> str:
        """The text `nsc list --all --label app=deep-qa -o json` prints: it must show nothing at the end."""
        code, out, err = self.nsc("list", "--all", "--label", "app=deep-qa", "-o", "json")
        if code != 0:
            raise AssertionError("nsc list failed (exit %d): %s" % (code, tail(err, 200)))
        return out.strip()

    def delete(self) -> str:
        state_word = "none"
        if self.lease_id is not None:
            code, out, err = self.lease_cmd("delete", "--lease", self.lease_id, timeout=900.0)
            state_word = str(lh.last_json(out).get("state", "unknown")) if code == 0 else "failed"
            if code != 0:
                sys.stderr.write("[ios-live] delete --lease exited %d: %s\n" % (code, lh.rewrite_recorded(self, tail(err or out, 200))))
        if self.ended_at is None:
            self.ended_at = time.time()
        if state_word != "failed":
            self.deleted = True
        return state_word

    def cleanup(self) -> None:
        """Registered before the order. Delete the lease, then a sweep by the run's two labels, then a look that must find nothing of this run."""
        failure: Optional[str] = None
        try:
            self.delete()
        except BaseException as exc:                              # whatever failed, the sweep below still looks
            failure = "delete raised %s" % type(exc).__name__
        self.lease_cmd("sweep", "--kind", "namespace-macos", "--run", self.run_id, "--delete", timeout=900.0)
        if self.ended_at is None:
            self.ended_at = time.time()
        left = self.run_instances()
        if left:
            raise AssertionError("an instance of this run is still there after the delete and the sweep")
        if failure:
            raise AssertionError(failure)


class IosLive(unittest.TestCase):
    session: NsSession
    answers: Dict[str, Any]

    # ------------------------------------------------------------------ the set-up: free work first, then the Mac

    @classmethod
    def setUpClass(cls) -> None:
        harness.require_ports(cls)                         # local-only mode opens no port: this class brings a sandbox up, so it does not run there
        gaps = missing_environment(os.environ)
        if gaps:
            raise unittest.SkipTest("a live Namespace run needs: %s" % ", ".join(gaps))
        cls.pins = apps.targets()
        cls.A, cls.B = cls.pins["app_a"], cls.pins["app_b_ios"]
        cls.bundle = cls.B["package"]
        cls.answers = {}
        cls.minutes = min(MAX_MINUTES, int(os.environ.get(MINUTES_VAR) or DEFAULT_MINUTES))
        cls.root = Path(tempfile.mkdtemp(prefix="deep-qa-ios-"))
        cls.addClassCleanup(shutil.rmtree, str(cls.root), True)           # first registered, last run: the project outlives the delete
        os.chmod(str(cls.root), 0o755)
        import state
        state.init_state(cls.root)
        cls.run_id = state.new_run(cls.root, "standard")
        cls.session = NsSession(cls.root, cls.run_id, os.environ)
        cls.work = Path(tempfile.mkdtemp(prefix="deep-qa-ios-dl-"))
        cls.addClassCleanup(shutil.rmtree, str(cls.work), True)
        cls.addClassCleanup(cls.session.cleanup)                          # BEFORE the order: a failed set-up that already ordered a Mac still destroys it (LIFO: it runs before the folders go)
        cls.addClassCleanup(cls.save_answers)
        cls.addClassCleanup(cls.local_cleanup)                            # registered last, so it runs first: the device and the sandbox stop, then the Mac goes
        cls.need_tools()
        cls.prepare_backend()
        cls.make_expo_repo()
        cls.sandbox_up()
        started = time.monotonic()
        cls.answers["create"] = cls.session.create(cls.minutes)
        cls.answers["create_s"] = round(time.monotonic() - started, 1)
        cls.answers["ours"] = cls.verify_ours()                           # the first paid step: is the Mac ours, by both labels?
        started = time.monotonic()
        cls.answers["prepare"] = cls.session.prepare()
        cls.answers["prepare_s"] = round(time.monotonic() - started, 1)

    @classmethod
    def need_tools(cls) -> None:
        missing = []
        lock = provision.load_lock()
        for name in TOOLS_NEEDED:
            entry = lock["tools"][name]
            try:
                if entry["source"] == "docker":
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
    def verify_ours(cls) -> Dict[str, Any]:
        """Read only: `nsc list` with both labels holds the created instance, and the labels it prints are this run's (`lease.ns_find`)."""
        live = cls.session
        rec = live.record()
        found, item = lease.ns_find(str(rec["server_id"]), cls.run_id, lease_environment(live.environ))
        if found != "ours":
            raise AssertionError("the created instance is not listed with both labels of this run (%s)" % found)
        listed = [lease.ns_item_id(i) for i in live.run_instances()]
        if rec["server_id"] not in listed:
            raise AssertionError("nsc list with both labels does not find the created instance")
        return {"labels": lease.ns_labels(item or {}), "listed": True, "cluster_first_label_shape": bool(re.fullmatch(r"[a-z0-9-]{2,40}", str(rec.get("cluster"))))}

    @classmethod
    def tool_path(cls) -> str:
        try:
            return str(provision.release_path("node", provision.load_lock(), os.environ) / "bin") + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            return os.environ.get("PATH", "")

    @classmethod
    def prepare_backend(cls) -> None:
        """The demo backend of App A (its source at the pinned commit, one image built here, its base images by digest): the sandbox that the Mac's simulator reaches through the nested `-R`."""
        a = cls.A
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
        code, _o, err = harness.docker(*apps.build_argv(cls.run_id, cls.tag, backend)[1:], timeout=1800.0)
        if code != 0:
            raise AssertionError("the backend image did not build: %s" % tail(err))
        database = cls.root / "dvba" / "database"
        database.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(backend / "database" / "schema+data.sql"), str(database / "schema+data.sql"))
        (cls.root / "compose.yml").write_text(apps.compose_text(cls.tag, a["backend_images"]["mysql"], "dvba/database", cls.db_password, a["source"]["port"]), encoding="utf-8")

    @classmethod
    def make_expo_repo(cls) -> None:
        """App B: the pinned template, the exact pinned expo, one lockfile, an iOS bundle identifier, one commit, in the project folder (no code of the project runs: `--ignore-scripts`)."""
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
        appjson.write_text(apps.patch_expo_app_json(appjson.read_text(), b["package"], "demo-expo-app", ios_bundle=b["package"]), encoding="utf-8")
        if (root / "gitignore").exists():
            (root / "gitignore").rename(root / ".gitignore")
        code, _out, err = provision.run_command(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"], env=env, cwd=str(root), timeout=900.0)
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
        live = cls.session
        done = live.script(SANDBOX, "up", "--run", cls.run_id, "--compose", "compose.yml", timeout=1200.0)
        if done[0] != 0:
            raise AssertionError("sandbox up failed (exit %d): %s" % (done[0], tail(done[2])))
        env = json.loads((paths.run_dir(cls.root, cls.run_id) / "env.json").read_text(encoding="utf-8"))
        cls.backend_port = int(env["services"]["api"][str(cls.A["source"]["port"])])
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:                                 # the demo backend answers on this machine's loopback address
            import urllib.request
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open("http://%s:%d/api/health/check" % (harness.LOOPBACK, cls.backend_port), timeout=10) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            time.sleep(5)
        else:
            raise AssertionError("the demo backend did not answer in time")
        text = lh.scope_text(budget=BUDGET_EUR, apps=[(APP_B, cls.bundle)], backend_port=cls.backend_port).replace("platform: android", "platform: ios")
        lh.write_scope(cls.root, cls.run_id, text)
        subprocess.run([sys.executable, "-B", str(DETECT), "--root", str(cls.root), "--write"], check=False, capture_output=True, timeout=120)

    @classmethod
    def save_answers(cls) -> None:
        """What the run counted, as one recording: the answers without an id, a host or a login. A run of a few tests keeps what an earlier full run recorded for the others."""
        live = cls.session
        try:
            if live.started_at is not None:
                ended = live.ended_at or time.time()
                cls.answers["session"] = {"started_at": lease.iso(live.started_at), "ended_at": lease.iso(ended), "minutes_used": max(1, math.ceil((ended - live.started_at) / 60.0)),
                                          "shape": SHAPE, "duration_minutes": cls.minutes}
            merged: Dict[str, Any] = {}
            old = lh.FIXTURES / "ios" / "live" / "answers.json"
            if old.is_file():
                merged.update(json.loads(old.read_text(encoding="utf-8")))
            merged.update(cls.answers)
            text = json.dumps(merged, indent=2, sort_keys=True, default=str)
            copy_to = os.environ.get("DEEP_QA_LIVE_ANSWERS_TO")
            if copy_to:                                                       # a private copy for the person who reads the run: the same text that is recorded (rewritten)
                Path(copy_to).write_text(lh.rewrite_recorded(live, text), encoding="utf-8")
            lh.record_output(live, "ios", "answers.json", text)
        except Exception as exc:
            sys.stderr.write("[answers] not recorded: %s\n" % type(exc).__name__)

    @classmethod
    def local_cleanup(cls) -> None:
        """Stop the device and the sandbox of this run and remove what carries its label: only this run's objects."""
        live = cls.session
        for argv in ((DEVICE, "down", "--run", cls.run_id), (SANDBOX, "down", "--run", cls.run_id)):
            try:
                live.script(*argv, timeout=300.0)
            except Exception:
                pass
        try:
            sandbox.remove_tool_containers(cls.root, cls.run_id)
        except Exception:
            pass
        left = harness.labelled_objects(cls.run_id)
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
            raise AssertionError("%s %s exited %d: %s" % (path.name, args[0] if args else "", code, lh.rewrite_recorded(self.session, tail(err or out))))
        return code, out, err

    def record(self, tool: str, name: str, text: str) -> None:
        """A recording that is refused (the Mac's id or cluster still in it) is said and skipped: it never fails the test that settles the item."""
        try:
            lh.record_output(self.session, tool, name, text)
        except AssertionError as exc:
            sys.stderr.write("[record] %s/%s refused: %s\n" % (tool, name, exc))

    def mac(self, script: str, timeout: float = 300.0) -> Tuple[int, str]:
        """A script on the Mac (`/bin/bash -s`, the text on standard input) through the lease's hop, as the plugin does it; the output is the Mac's."""
        dev = devstate.load(self.root, self.run_id)
        host, config = macssh.mac_of(self.root, self.run_id, dev, lease_environment(self.session.environ))
        return macssh.remote_script(host, script, lease_environment(self.session.environ), timeout, config)

    def device_up(self) -> bool:
        return devstate.load(self.root, self.run_id) is not None

    def ensure_device(self) -> None:
        if self.device_up():
            return
        self.script(DEVICE, "up", "--run", self.run_id, "--backend", "mac-ssh", "--lease", str(self.session.lease_id), "--app", APP_B, timeout=UP_TIMEOUT_S)

    # ------------------------------------------------------------------ 01 prepare and boot

    def test_01_mac_prepare_and_simulator_boot(self):
        """Settles: the gateway steps (sshd on, key, `nc -z`), `prepare-macos.sh` with `sudo -n` and the runtime skip, the pinned JDK and Maestro on darwin-arm64, `simctl boot`/`bootstatus -b`, the nested `-R`."""
        live = self.session
        rec = live.record()
        self.assertTrue(rec.get("prepared_at"))
        self.assertEqual(rec["kind"], "namespace-macos")
        self.assertEqual(rec["labels"], {"app": "deep-qa", lease.NS_RUN_LABEL: self.run_id})
        for verb, args in (("describe", ("describe", str(rec["server_id"]), "-o", "json")), ("list", ("list", "--all", "--label", "app=deep-qa", "--label", "%s=%s" % (lease.NS_RUN_LABEL, self.run_id), "-o", "json"))):
            code, out, _err = live.nsc(*args)
            self.record("namespace", "%s.json" % verb, out)                                  # the shapes the parser reads (recorded rewritten: the id and the cluster become demo values)
        started = time.monotonic()
        code, out, err = self.script(DEVICE, "up", "--run", self.run_id, "--backend", "mac-ssh", "--lease", str(live.lease_id), "--app", APP_B, timeout=UP_TIMEOUT_S, ok=None)
        self.answers["device_up_s"] = round(time.monotonic() - started, 1)
        self.answers["device_up_exit"] = code
        self.record("ios", "device-up.json", out)
        self.assertEqual(code, 0, lh.rewrite_recorded(live, tail(err or out)))
        dev = devstate.load(self.root, self.run_id)
        self.assertEqual((dev.backend, dev.serial), ("mac-ssh", None))
        facts = self.mac("sw_vers -productVersion; uname -m; xcodebuild -version < /dev/null | head -n 2; xcrun simctl list runtimes available < /dev/null | head -n 8; id -un | wc -l\n")[1]
        self.record("ios", "mac-facts.txt", facts)
        self.answers["mac"] = {"os": facts.splitlines()[0] if facts else "", "arch": facts.splitlines()[1] if len(facts.splitlines()) > 1 else ""}
        code, out = self.mac("curl -s -o /dev/null -w '%%{http_code}' --max-time 10 http://127.0.0.1:%d/api/health/check < /dev/null\n" % self.backend_port)
        self.answers["nested_R_reaches_the_sandbox"] = out.strip()
        self.assertEqual(out.strip(), "200")                                              # the Mac's loopback port is the sandbox's, through the `-R` of the inner hop

    # ------------------------------------------------------------------ 02 build, install, Maestro

    def test_02_ios_build_install_and_maestro_flow_over_ssh(self):
        """Settles spec section 14 and TOOLS 8.5: does `maestro test` work over ssh with no GUI session? The exact error is recorded when it does not, and nothing more is built for it."""
        self.ensure_device()
        started = time.monotonic()
        code, out, err = self.script(BUILD, "build-ios-simulator", "--run", self.run_id, "--where", "mac:%s" % self.session.lease_id, timeout=4500.0, ok=None)
        self.answers["ios_build_s"] = round(time.monotonic() - started, 1)
        self.answers["ios_build_exit"] = code
        text = out + err
        self.record("ios", "build-output.txt", text)
        self.assertEqual(code, 0, lh.rewrite_recorded(self.session, tail(text, 1500)))
        build = json.loads((paths.run_dir(self.root, self.run_id) / "mobile" / "ios-build.json").read_text(encoding="utf-8"))
        self.record("ios", "ios-build.json", json.dumps(build, indent=2, sort_keys=True))
        self.assertEqual(build["bundle_id"] if "bundle_id" in build else build.get("package"), self.bundle)
        self.assertTrue((paths.run_dir(self.root, self.run_id) / "mobile" / "app.ipa").is_file())
        self.script(MAESTRO, "install", "--run", self.run_id)
        flows = self.root / "flows"
        flows.mkdir(exist_ok=True)
        (flows / "launch.yaml").write_text(LAUNCH_FLOW.format(bundle=self.bundle), encoding="utf-8")
        self.script(MAESTRO, "check", "--run", self.run_id, "--flow", "flows/launch.yaml")
        started = time.monotonic()
        code, out, err = self.script(MAESTRO, "test", "--run", self.run_id, "--flow", "flows/launch.yaml", "--where", "mac", timeout=1800.0, ok=None)
        self.answers["maestro_run_s"] = round(time.monotonic() - started, 1)
        base = paths.run_dir(self.root, self.run_id) / "mobile" / "maestro"
        folders = sorted((int(p.name) for p in base.iterdir() if p.name.isdigit()), reverse=True) if base.is_dir() else []
        passed = False
        if folders:
            report = base / str(folders[0]) / "report.xml"
            try:
                passed = "launch" in mobile_results.passed_flows(report)
            except (ValueError, OSError):
                passed = False
            if report.is_file():
                self.record("maestro", "report-ios.xml", report.read_text(encoding="utf-8"))
        self.answers["maestro_over_ssh"] = {"exit": code, "passed": passed, "output_tail": lh.rewrite_recorded(self.session, tail(err + "\n" + out, 1500))}
        self.record("maestro", "ios-run-output.txt", err + "\n" + out)
        self.answers["xcodebuild_test"] = "not reached: the demo app has no test target"
        shot = paths.run_dir(self.root, self.run_id) / "evidence" / "ios" / "live.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        self.script(DEVICE, "screenshot", "--run", self.run_id, "--out", str(shot), ok=None)
        self.answers["screenshot_png"] = shot.is_file() and shot.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        keep = os.environ.get("DEEP_QA_LIVE_ARTIFACTS_TO")
        if keep:                                                              # a private copy for the person who reads the run (the simulator's screen, Maestro's folder): never committed
            Path(keep).mkdir(parents=True, exist_ok=True)
            if shot.is_file():
                shutil.copy(str(shot), str(Path(keep) / "screen.png"))
            if folders:
                shutil.copytree(str(base / str(folders[0])), str(Path(keep) / "maestro"), dirs_exist_ok=True)

    # ------------------------------------------------------------------ 03 static iOS

    def test_03_static_ios_on_an_ipa(self):
        """Settles: MobSF (offline, pinned by digest, at most 4 CPUs and 8 GB) takes the simulator build's `.ipa`, fetched from the Mac."""
        ipa = paths.run_dir(self.root, self.run_id) / "mobile" / "app.ipa"
        if not ipa.is_file():
            self.skipTest("test 02 made no .ipa")
        started = time.monotonic()
        code, out, err = self.script(MOBSEC, "mobsf", "--run", self.run_id, "--ipa", str(ipa.relative_to(self.root)), timeout=3000.0, ok=None)
        self.answers["mobsf_ipa_s"] = round(time.monotonic() - started, 1)
        self.answers["mobsf_ipa_exit"] = code
        self.record("mobsf", "ipa-run-note.json", out)
        self.answers["mobsf_ipa"] = lh.rewrite_recorded(self.session, tail(out if code == 0 else (err or out), 600))
        self.assertEqual(code, 0, lh.rewrite_recorded(self.session, tail(err or out)))

    # ------------------------------------------------------------------ 04 simctl create

    def test_04_simctl_create_is_unverified_and_unused(self):
        """`simctl create` stays unused: the Mac's existing iPhones are what `up` takes, and the plugin's closed list of subcommands has no `create`."""
        self.assertNotIn("create", macssh.SIMCTL_SUBCOMMANDS if hasattr(macssh, "SIMCTL_SUBCOMMANDS") else ())
        with self.assertRaises(Exception):
            macssh.simctl_argv("create", "x")
        out = self.mac("xcrun simctl list devices available -j < /dev/null\n")[1]
        sims = macssh.parse_devices(out) if out else []
        self.answers["existing_iphones"] = len([s for s in sims if s.name.startswith("iPhone")])
        self.assertGreater(self.answers["existing_iphones"], 0)

    # ------------------------------------------------------------------ 05 the end

    def test_05_the_mac_is_deleted_and_nothing_is_left(self):
        live = self.session
        self.script(DEVICE, "down", "--run", self.run_id, ok=None)
        state_word = live.delete()
        self.assertIn(state_word, ("deleted", "gone"))
        self.assertEqual(live.run_instances(), [])
        self.assertTrue(live.record().get("deleted_at"))
        shown = live.all_ours()
        self.assertIn(shown, ("", "null", "[]"))                                          # nsc list --all --label app=deep-qa -o json prints nothing
        self.answers["nothing_left"] = True


if __name__ == "__main__":
    unittest.main()
