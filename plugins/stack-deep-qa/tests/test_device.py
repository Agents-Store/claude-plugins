"""Plan 4 task 7: `device.py`, the Android device backends `local-kvm` and `remote-kvm`.

No test starts an emulator, opens an ssh connection or talks to an adb server: every process seam of `kvm.py` (the runner, the
detached spawner, the port check, the clock, the process table and the kill) is a fake, and `/proc` is a temporary folder. The
dry-run commands of the wrapper go through the real gate of the guard (plan 3 ruling J1), not through a fake judge. The demo host is
`203.0.113.7` and the demo login `tester`: neither may ever be printed, written to a file or put in the ledger.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import signal
import stat
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import adbtool
import common
import device
import devstate
import doctor
import kvm
import lease
import provision
import qa_guard
import sandbox
import state
import tools
from scope import draft_text

HOST = "203.0.113.7"
LOGIN = "tester"
ENV_HOST = "%s@%s" % (LOGIN, HOST)
LEASED_HOST = "203.0.113.9"
LOCK = provision.load_lock()
APP = "com.example.shop"
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}}]})
LOOP = "127.0.0.1"
SERIAL = "emulator-5554"
PORTS = {"web": {"3000": 41001}, "api": {"8080": 41002}}


def words_of(text: str):
    """The words of a remote shell line, cut at `;`, `&` and `|` as well as at white space, quotes respected."""
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|")
    lex.whitespace_split = True
    return list(lex)


def forward(local: int, remote: int = None) -> str:
    """The text of one ssh forward, built at run time as the plugin builds it (no literal loopback address with a port in a file)."""
    return "%s:%d:%s:%d" % (LOOP, local, LOOP, local if remote is None else remote)


class Fake:
    """Every seam of `kvm.py`, recording what happened in one ordered `timeline`; `proc` is a stand-in for `/proc`."""

    def __init__(self, test: unittest.TestCase, *, boot_after: int = 2, taken=(), accel: int = 0, remote_codes=None, kvm_ok: bool = True,
                 mem_gb: float = 16.0, disk_gb: float = 100.0) -> None:
        self.test = test
        self.timeline = []
        self.taken = set(taken)
        self.boot_after, self.polls = boot_after, 0
        self.accel, self.remote_codes = accel, dict(remote_codes or {})
        self.proc = make_project(test, {})
        self.kills = []
        self.alive = set()
        self.now = 1000.0
        self.pids = iter(range(5151, 5200))
        self.mem_gb, self.disk_gb, self.kvm_ok = mem_gb, disk_gb, kvm_ok
        self.guard_answer = (0, "", "")

    # ---- the seams
    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, kw))
        words = " ".join(argv)
        if argv[:2] == ["adb", "version"]:
            return 0, "Android Debug Bridge version 1.0.41\nVersion %s-14000000\n" % kvm.pinned_adb_revision(LOCK), ""
        if argv[:1] == ["emulator"] and "-accel-check" in argv:
            return self.accel, "accel\n0\nKVM is installed and usable.\naccel\n", ""
        if "sys.boot_completed" in words:
            self.polls += 1
            return (0, "1\r\n", "") if self.polls > self.boot_after else (0, "\r\n", "")
        if "get-state" in words:
            return 0, "device\n", ""
        for marker, code in self.remote_codes.items():
            if marker in words:
                return code, "", "ssh: connect to host %s port 22: Connection refused (%s)" % (HOST, LOGIN)
        if argv[0] == "ssh" and "emulator -avd" in words:
            return 0, "4242\n", ""
        if "qa_guard.py" in words:
            return self.guard_answer
        return 0, "", ""

    def spawn(self, argv, *, env=None, log=None):
        argv = [str(w) for w in argv]
        pid = next(self.pids)
        self.timeline.append(("spawn", argv, {"pid": pid}))
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in argv) + b"\0")
        self.alive.add(pid)
        if argv[0] == "ssh":
            self.taken.add(kvm.ADB_PORT)                          # the tunnel listens on this machine's adb port
        return pid

    def port_free(self, port):
        return port not in self.taken

    def kill(self, pid, sig):
        self.kills.append((pid, sig))
        self.timeline.append(("kill", pid, sig))
        self.alive.discard(pid)
        folder = self.proc / str(pid)
        if folder.is_dir() and b"ssh" in (folder / "cmdline").read_bytes()[:4]:
            self.taken.discard(kvm.ADB_PORT)
        if folder.is_dir():
            (folder / "cmdline").unlink()
            folder.rmdir()

    def sleep(self, seconds):
        self.now += seconds

    def clock(self):
        return self.now

    def host_facts(self, path):
        return self.mem_gb, self.disk_gb

    def plant(self, pid, argv):
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in argv) + b"\0")
        self.alive.add(pid)

    # ---- reading the timeline
    def runs(self):
        return [e[1] for e in self.timeline if e[0] == "run"]

    def labels(self):
        """The ordered steps of an `up`: the label of each recorded step that is one of the known kinds."""
        found = []
        for kind, argv, *_rest in self.timeline:
            text = " ".join(argv) if isinstance(argv, list) else ""
            if kind == "run" and "avdmanager create avd" in text:
                found.append("avd")
            elif kind == "run" and "emulator -avd" in text and "-accel-check" not in text:
                found.append("emulator")
            elif kind == "spawn" and argv[0] == "emulator":
                found.append("emulator")
            elif kind == "run" and "sys.boot_completed" in text and found[-1:] != ["boot"]:
                found.append("boot")
            elif kind == "spawn" and argv[0] == "ssh":
                found.append("tunnel")
            elif kind == "run" and argv[0] == "adb" and "reverse" in argv:
                found.append("reverse")
        return found


class Base(unittest.TestCase):
    BACKEND = "remote-kvm"

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_id = state.new_run(self.root, "standard")
        self.tools_dir = make_project(self, {})
        self.fake = Fake(self)
        self.write_ports(PORTS)
        self.environ = {"DEEP_QA_KVM_SSH": ENV_HOST, "DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""),
                        "HOME": str(self.tools_dir)}
        patchers = [mock.patch.object(kvm, "RUNNER", self.fake.runner),
                    mock.patch.object(kvm, "SPAWN", self.fake.spawn), mock.patch.object(kvm, "PORT_FREE", self.fake.port_free),
                    mock.patch.object(kvm, "KILL", self.fake.kill), mock.patch.object(kvm, "SLEEP", self.fake.sleep),
                    mock.patch.object(kvm, "CLOCK", self.fake.clock), mock.patch.object(kvm, "PROC_ROOT", self.fake.proc),
                    mock.patch.object(kvm, "HOST_FACTS", self.fake.host_facts),
                    mock.patch.object(kvm, "KVM_DEVICE", os.devnull),
                    mock.patch.object(common, "subprocess", LedgerAppendInProcess()),
                    mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.install_image(35)
        self.install_image(34)

    def install_image(self, api):
        entry, package = ("android-sdk", "system-image-35") if api == 35 else ("android-image-34", "system-image-34")
        provision.sdk_package_dir(entry, package, LOCK, self.environ).mkdir(parents=True, exist_ok=True)

    def write_ports(self, services):
        run = paths_run(self.root, self.run_id)
        common.write_json_atomic(run / "env.json", {"schema": sandbox.ENV_SCHEMA, "project": "demo", "compose_files": [], "services": services, "seeds": []})

    def main(self, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if environ is not None:
                with mock.patch.dict(os.environ, environ, clear=True):
                    code = device.main(["--root", str(self.root), *args])
            else:
                code = device.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def up(self, *extra, backend=None, expect=0):
        code, out, err = self.main("up", "--run", self.run_id, "--backend", backend or self.BACKEND, *extra)
        self.assertEqual(code, expect, out + err)
        return out, err

    def device(self):
        return devstate.load(self.root, self.run_id)

    def plant_device(self, **over):
        found = dict(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None, tunnels=[], emulator_pid=None, ports=[], snapshot=False)
        found.update(over)
        dev = devstate.Device(**found)
        devstate.save(self.root, self.run_id, dev)
        return dev

    def everything_written(self):
        """The text of every file the run wrote under the project and of the ledger."""
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)


def paths_run(root, run_id):
    return common.paths.run_dir(root, run_id)


# ---------------------------------------------------------------- the serial and the guarded command

class Serial(Base):
    def test_every_adb_call_names_the_serial(self):                         # Review Focus 5
        self.up()
        self.main("status", "--run", self.run_id)
        self.main("shell", "--run", self.run_id, "--", "getprop", "ro.build.version.sdk")
        self.main("dump", "--run", self.run_id)
        self.main("screenshot", "--run", self.run_id, "--out", str(paths_run(self.root, self.run_id) / "evidence/android/home.png"))
        self.main("reset", "--run", self.run_id)
        self.main("down", "--run", self.run_id)
        seen = 0
        for argv in self.fake.runs():
            if "qa_guard.py" in " ".join(argv):
                commands = [argv[argv.index("--") + 1:]]
            elif argv[0] == "adb":
                commands = [argv]
            elif argv[0] == "ssh":
                commands = [words_of(argv[-1])]
            else:
                continue
            for command in commands:
                for at, word in enumerate(command):
                    if word == "adb":
                        seen += 1
                        following = command[at + 1:at + 2]
                        self.assertIn(following, (["-s"], ["start-server"], ["version"]), command)
                        if following == ["-s"]:
                            self.assertEqual(command[at + 2], SERIAL, command)
        self.assertGreater(seen, 8)

    def test_adb_argv_always_leads_with_the_serial_and_takes_no_option_of_its_own(self):
        dev = self.plant_device()
        self.assertEqual(adbtool.adb_argv(dev, "shell", "getprop", "x"), ["adb", "-s", SERIAL, "shell", "getprop", "x"])
        for bad in (("-s", "other", "devices"), ("-H", "host", "devices"), ("-L", "tcp:1", "devices"), ()):
            with self.assertRaises(ValueError, msg=bad):
                adbtool.adb_argv(dev, *bad)

    def test_a_physical_device_serial_is_refused(self):                     # "R5CT1234567", "192.0.2.5:5555" -> exit 4
        for serial in ("R5CT1234567", "192.0.2.5:5555", "emulator-", "emulator-5554 ", "emulator-5554\n", "emulator-5554;x", "emu-5554"):
            with self.assertRaises(ValueError, msg=serial):
                adbtool.adb_argv(devstate.Device("local-kvm", serial, 35, 5037, APP, None, None, [], None), "devices")
            planted = json.loads(json.dumps({**self.plant_device().to_json(), "serial": serial}))
            devstate.write_raw(self.root, self.run_id, planted)
            before = len(self.fake.timeline)
            code, _out, err = self.main("shell", "--run", self.run_id, "--", "getprop", "x")
            self.assertEqual(code, 5, (serial, err))                                      # a damaged device.json is bad state
            self.assertEqual(len(self.fake.timeline), before, serial)                    # nothing ran
        self.assertEqual(self.main("status", "--run", self.run_id)[0], 5)

    def test_the_guarded_argv_is_the_guard_run_with_the_class_of_the_command(self):
        dev = self.plant_device()
        argv = adbtool.guarded(self.root, self.run_id, dev, ["shell", "getprop", "ro.x"], timeout=60.0)
        cut = argv.index("--")
        self.assertEqual(argv[cut + 1:], ["adb", "-s", SERIAL, "shell", "getprop", "ro.x"])
        head = argv[:cut]
        self.assertEqual(head[head.index("--target") + 1], "app:" + APP)
        self.assertEqual((head[head.index("--surface") + 1], head[head.index("--class") + 1], head[head.index("--run") + 1]), ("android", "observe", self.run_id))
        self.assertIn("run", head)
        self.assertEqual(int(head[head.index("--timeout") + 1]), 30)                         # the guard stops the tool a little before the runner does
        for args, cls in ((["shell", "pm", "clear", APP], "mutate"), (["install", "x.apk"], "mutate"), (["shell", "monkey", "-p", APP, "5"], "active-scan"),
                          (["pull", "/sdcard/a.png", "a.png"], "observe"), (["frobnicate"], "mutate")):
            argv = adbtool.guarded(self.root, self.run_id, dev, args, timeout=60.0)
            self.assertEqual(argv[argv.index("--class") + 1], cls, args)

    def test_a_package_that_is_not_a_package_cannot_become_a_target(self):
        for bad in ("com.example.shop --x", "Shop", "com", "com.example;rm", "-com.example.x", ""):
            with self.assertRaises(ValueError, msg=bad):
                devstate.Device("local-kvm", SERIAL, 35, 5037, bad, None, None, [], None)


# ---------------------------------------------------------------- remote-kvm

class RemoteUp(Base):
    def test_remote_up_refuses_when_a_local_adb_server_is_running(self):
        self.fake.taken = {5037}
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, out + err)
        self.assertIn("no local adb server may run", err)
        self.assertEqual(self.fake.timeline, [])                                              # not one command ran, not even a look at the host
        self.assertIsNone(self.device())
        self.assertNotIn(HOST, err + out)

    def test_remote_up_command_order(self):                                 # avd create -> emulator -> wait boot -> ssh -L/-R -> adb reverse
        self.up()
        self.assertEqual(self.fake.labels(), ["avd", "emulator", "boot", "tunnel", "reverse", "reverse"])
        text = {label: [" ".join(e[1]) for e in self.fake.timeline if e[0] in ("run", "spawn") and e[1] and (
            (label == "avd" and "avdmanager create avd" in " ".join(e[1])) or (label == "emulator" and "emulator -avd" in " ".join(e[1])))] for label in ("avd", "emulator")}
        avd = text["avd"][0]
        self.assertIn("avdmanager create avd -n deepqa -k 'system-images;android-35;google_apis;x86_64' -f", avd)
        stdin = [e[2].get("input") for e in self.fake.timeline if e[0] == "run" and "avdmanager create avd" in " ".join(e[1])]
        self.assertEqual(stdin, ["no\n"])                                                    # the hardware-profile prompt is answered no
        emulator = text["emulator"][0]
        self.assertIn("emulator -avd deepqa -no-window -no-audio -no-boot-anim -gpu swiftshader_indirect -accel on -port 5554", emulator)
        dev = self.device()
        self.assertEqual((dev.backend, dev.serial, dev.api, dev.adb_server, dev.app, dev.emulator_pid, dev.tunnels), ("remote-kvm", SERIAL, 35, 5037, APP, 4242, [5151]))
        self.assertEqual(dev.ssh, "DEEP_QA_KVM_SSH")
        self.assertEqual(dev.ports, [41001, 41002])

    def test_the_boot_wait_ends_with_a_clear_message_and_cleans_up(self):
        self.fake.boot_after = 10 ** 6
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("boot", err)
        self.assertIsNone(self.device())
        self.assertFalse([e for e in self.fake.timeline if e[0] == "spawn"])                  # no tunnel was opened for an emulator that never booted
        self.assertTrue(any("kill" in e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"))   # the emulator on the host was stopped
        self.assertNotIn(HOST, out + err)

    def test_a_tunnel_that_dies_at_once_is_a_failed_up_and_stops_the_emulator(self):
        original = self.fake.spawn

        def dying(argv, **kw):
            pid = original(argv, **kw)
            if argv[0] == "ssh":
                self.fake.kill(pid, signal.SIGTERM)               # ssh exited (a refused forward): ExitOnForwardFailure
            return pid
        with mock.patch.object(kvm, "SPAWN", dying):
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("tunnel", err)
        self.assertIsNone(self.device())
        self.assertTrue(any("kill" in e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"))

    def test_up_twice_is_refused(self):
        self.up()
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("already", err)

    def test_up_needs_a_host_and_names_the_two_ways_to_get_one(self):
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", environ={"PATH": os.environ["PATH"], "DEEP_QA_TOOLS_DIR": str(self.tools_dir)})
        self.assertEqual(code, 4, err)
        self.assertIn("DEEP_QA_KVM_SSH", err)
        self.assertIn("lease.py", err)
        self.assertEqual(self.fake.timeline, [])

    def test_a_host_that_starts_with_a_dash_is_refused(self):
        for bad in ("-oProxyCommand=x", "a b", "host;x", "", "a\nb"):
            self.fake.timeline.clear()
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", environ={"PATH": os.environ["PATH"], "DEEP_QA_KVM_SSH": bad,
                                                                                                       "DEEP_QA_TOOLS_DIR": str(self.tools_dir)})
            self.assertEqual(code, 4, (bad, err))
            self.assertEqual(self.fake.timeline, [], bad)

    def test_the_api_option_picks_the_image_and_the_fallback_is_34(self):
        self.up("--api", "34")
        avd = next(" ".join(e[1]) for e in self.fake.timeline if e[0] == "run" and "avdmanager create avd" in " ".join(e[1]))
        self.assertIn("system-images;android-34;google_apis;x86_64", avd)
        self.assertEqual(self.device().api, 34)
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--api", "33")
        self.assertEqual(code, 2, err)

    def test_one_android_app_in_the_scope_is_found_and_two_need_a_choice(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("targets:", "targets:\n  - id: other-app\n    kind: app\n    match: com.example.other\n    env: local\n"
                                                                    "    classes: [observe, mutate]\n    platform: android\n    backends: []\n", 1))
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 2, err)
        self.assertIn("--app", err)
        self.up("--app", "other-app")
        self.assertEqual(self.device().app, "com.example.other")

    def test_the_scope_without_an_android_app_is_refused(self):
        (self.root / ".deep-qa/scope.yml").write_text(draft_text({"project": "acme-shop", "surfaces": [{"surface": "web", "path": "web"}]}))
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("android app", err)

    def test_the_remote_preflight_names_what_the_host_lacks(self):
        for code, needle in ((11, "/dev/kvm"), (12, "emulator"), (13, "system image"), (255, "ssh access")):
            fake = Fake(self, remote_codes={"test -r /dev/kvm": code})
            with mock.patch.object(kvm, "RUNNER", fake.runner):
                code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
            self.assertEqual(code, 4, (needle, err))
            self.assertIn(needle, err)
            self.assertNotIn(HOST, err)
            self.assertNotIn(LOGIN, err)
            self.assertIsNone(self.device())


class Ports(Base):
    def test_reverse_forwards_only_published_sandbox_ports(self):           # Review Focus 2
        self.up()
        tunnel = next(e[1] for e in self.fake.timeline if e[0] == "spawn" and e[1][0] == "ssh")
        forwards = [(tunnel[i], tunnel[i + 1]) for i, word in enumerate(tunnel) if word in ("-L", "-R")]
        self.assertEqual(sorted(forwards), sorted([("-L", forward(5037)), ("-R", forward(41001)), ("-R", forward(41002))]))
        reverses = [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb" and "reverse" in e[1]]
        self.assertEqual(reverses, [["adb", "-s", SERIAL, "reverse", "tcp:41001", "tcp:41001"], ["adb", "-s", SERIAL, "reverse", "tcp:41002", "tcp:41002"]])
        self.assertNotIn("10.0.2.2", json.dumps(self.fake.timeline) + self.everything_written())      # the device never reaches the host through the emulator alias
        self.assertNotIn("0.0.0.0", " ".join(tunnel))
        self.assertNotIn("-D", tunnel)

    def test_a_run_with_no_sandbox_forwards_nothing_back(self):
        (paths_run(self.root, self.run_id) / "env.json").unlink()
        self.up()
        tunnel = next(e[1] for e in self.fake.timeline if e[0] == "spawn" and e[1][0] == "ssh")
        self.assertNotIn("-R", tunnel)
        self.assertEqual([w for w in tunnel if w == "-L"], ["-L"])
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb" and "reverse" in e[1]])
        self.assertEqual(self.device().ports, [])

    def test_a_stopped_sandbox_forwards_nothing_back(self):
        env = common.read_json(paths_run(self.root, self.run_id) / "env.json", None)
        env["stopped_at"] = "2026-12-10T10:00:00Z"
        common.write_json_atomic(paths_run(self.root, self.run_id) / "env.json", env)
        self.up()
        self.assertEqual(self.device().ports, [])

    def test_a_damaged_env_json_is_bad_state(self):
        (paths_run(self.root, self.run_id) / "env.json").write_text("{not json")
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.timeline, [])
        self.assertIsNone(self.device())


class SshOptions(Base):
    PINS = ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=accept-new", "ForwardAgent=no", "ServerAliveInterval=15")

    def ssh_commands(self):
        return [e[1] for e in self.fake.timeline if e[0] in ("run", "spawn") and e[1][0] == "ssh"]

    def check(self, argv, where):
        options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        for pin in self.PINS[:4]:
            self.assertIn(pin, options, (where, argv))
        known = [o for o in options if o.startswith("UserKnownHostsFile=")]
        self.assertEqual(len(known), 1, argv)
        self.assertNotIn(known[0].split("=", 1)[1], ("/dev/null", ""), argv)                # a private file, never the user's own and never none
        self.assertNotIn("-A", argv)
        self.assertEqual(argv[argv.index("--") - 0], "--")
        self.assertNotIn("-oProxyCommand", " ".join(argv))

    def test_ssh_options_pin_a_private_known_hosts_and_identity(self):
        self.up()
        commands = self.ssh_commands()
        self.assertGreaterEqual(len(commands), 5)
        for argv in commands:
            self.check(argv, "env host")
            self.assertEqual(argv[argv.index("--") + 1], ENV_HOST)                           # the end-of-options mark comes before the host
        tunnel = next(e[1] for e in self.fake.timeline if e[0] == "spawn")
        self.assertIn("ExitOnForwardFailure=yes", [tunnel[i + 1] for i, w in enumerate(tunnel) if w == "-o"])
        self.assertIn("ServerAliveInterval=15", [tunnel[i + 1] for i, w in enumerate(tunnel) if w == "-o"])
        self.assertIn("-N", tunnel)
        self.assertEqual(tunnel[-2:], ["--", ENV_HOST])                                       # no remote command: the forwards are all it does
        known = {w for argv in commands for w in argv if w.startswith("UserKnownHostsFile=")}
        self.assertEqual(len(known), 1)                                                       # one private file for the whole run
        path = Path(known.pop().split("=", 1)[1])
        self.assertTrue(str(path).startswith(str(self.root / ".deep-qa")), path)

    def test_the_identity_of_the_key_variable_is_used_when_it_is_set(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        self.up()
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id, environ={**self.environ, "DEEP_QA_SSH_KEY": str(key)})
        argv = self.ssh_commands()[0]
        self.assertEqual(argv[argv.index("-i") + 1], str(key))

    def test_a_leased_host_uses_the_lease_login_key_and_known_hosts(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        record = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                  "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}
        lease.save_record(self.root, record)
        environ = {**self.environ, "DEEP_QA_SSH_KEY": str(key)}
        environ.pop("DEEP_QA_KVM_SSH")
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=environ)
        self.assertEqual(code, 0, out + err)
        for argv in self.ssh_commands():
            self.check(argv, "lease")
            self.assertEqual(argv[argv.index("-i") + 1], str(key))
            self.assertEqual(argv[argv.index("-l") + 1], "ubuntu")
            self.assertEqual(argv[argv.index("--") + 1], LEASED_HOST)
            self.assertIn("UserKnownHostsFile=%s" % lease._hosts_path(self.root, "lease-one"), argv)
        dev = self.device()
        self.assertEqual((dev.ssh, dev.lease), ("lease", "lease-one"))
        written = self.everything_written()
        for secret in (LEASED_HOST, "ubuntu"):
            self.assertNotIn(secret, json.dumps(dev.to_json()))
            self.assertNotIn(secret, out + err)
        self.assertNotIn(LEASED_HOST, json.dumps(self.fake.guard_answer))
        self.assertTrue(written)

    def test_a_lease_that_is_not_this_runs_or_not_prepared_or_deleted_is_refused(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        base = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}
        for change in ({"run_id": "20261210-000000-ffff"}, {"prepared_at": None}, {"deleted_at": "2026-12-10T13:00:00Z"}, {"ip": None}):
            record = {**base, **change}
            lease.save_record(self.root, record)
            self.fake.timeline.clear()
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one",
                                        environ={**self.environ, "DEEP_QA_SSH_KEY": str(key)})
            self.assertEqual(code, 4, (change, err))
            self.assertEqual(self.fake.timeline, [], change)
            self.assertNotIn(LEASED_HOST, err)

    def test_a_lease_with_the_local_backend_is_a_usage_error(self):
        self.assertEqual(self.main("up", "--run", self.run_id, "--backend", "local-kvm", "--lease", "lease-one")[0], 2)


class Secrecy(Base):
    def test_the_ssh_host_is_never_printed(self):
        self.up()
        outputs = []
        for args in (("status", "--run", self.run_id), ("shell", "--run", self.run_id, "--", "getprop", "x"), ("dump", "--run", self.run_id), ("down", "--run", self.run_id)):
            code, out, err = self.main(*args)
            outputs.append(out + err)
        self.fake.remote_codes = {"kill": 255, "avdmanager": 255}
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        outputs.append(out + err)
        self.fake.remote_codes = {"avdmanager": 255}
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4)
        outputs.append(out + err)
        for text in outputs + [self.everything_written()]:
            self.assertNotIn(HOST, text)
            self.assertNotIn(LOGIN, text)
        self.assertNotIn(HOST, json.dumps(self.fake.guard_answer))

    def test_device_json_is_private_and_holds_no_host_and_is_not_in_the_app_model(self):
        self.up()
        path = paths_run(self.root, self.run_id) / "device.json"
        self.assertEqual(stat.S_IMODE(os.lstat(str(path)).st_mode), 0o600)
        data = json.loads(path.read_text())
        self.assertEqual(data["schema"], "deep-qa/device@1")
        self.assertEqual(sorted(data), sorted(["schema", "backend", "serial", "api", "adb_server", "app", "ssh", "lease", "tunnels", "emulator_pid", "udid", "ports", "snapshot"]))
        self.assertEqual(data["ssh"], "DEEP_QA_KVM_SSH")                                      # the name of the variable, never its value
        self.assertNotIn(HOST, path.read_text())
        self.assertFalse((self.root / ".deep-qa/app-model.json").exists())


class Down(Base):
    def test_down_kills_only_its_own_tunnels(self):                         # pid verified against /proc cmdline, the emulator stopped on the host
        self.up()
        stranger = 6000
        self.fake.plant(stranger, ["sshd", "-D"])                                    # an unrelated process
        dev = self.device()
        devstate.save(self.root, self.run_id, devstate.Device(**{**dev.__dict__, "tunnels": [stranger, 5151]}))
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual([pid for pid, _sig in self.fake.kills], [5151])               # the stranger is left alone, the verified tunnel is stopped
        self.assertIn(stranger, self.fake.alive)
        stops = [e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "kill" in e[1][-1]]
        self.assertEqual(len(stops), 1)
        self.assertIn("/proc/4242/cmdline", stops[0])                                 # the host stops the emulator only after reading its command line
        self.assertIn("-avd deepqa", stops[0])
        self.assertIsNone(self.device())
        self.assertNotIn("lease.py delete", out)                                      # the note about a rented machine is for a leased host only

    def test_down_leaves_a_process_whose_command_line_is_not_a_tunnel_of_this_plugin(self):
        self.up()
        self.fake.plant(5151, ["ssh", "-N", "-L", forward(9999), "--", "elsewhere"])   # the pid was reused by another ssh
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.fake.kills, [])

    def test_down_of_a_leased_host_says_the_machine_still_runs(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        lease.save_record(self.root, {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                                      "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"})
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}
        environ["DEEP_QA_SSH_KEY"] = str(key)
        self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=environ)
        code, out, err = self.main("down", "--run", self.run_id, environ=environ)
        self.assertEqual(code, 0, out + err)
        self.assertIn("lease.py delete --lease lease-one", out)
        self.assertNotIn(LEASED_HOST, out + err)

    def test_a_down_that_cannot_stop_the_emulator_keeps_the_record_for_a_second_try(self):
        self.up()
        self.fake.remote_codes = {"kill": 255}
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        dev = self.device()
        self.assertEqual(dev.emulator_pid, 4242)
        self.assertEqual(dev.tunnels, [])                                                    # the tunnels are gone, the emulator is what is left
        self.fake.remote_codes = {}
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        self.assertIsNone(self.device())

    def test_down_without_a_device_is_a_clear_answer(self):
        code, _out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("no device", err)


# ---------------------------------------------------------------- the app commands

class AppCommands(Base):
    def setUp(self):
        super().setUp()
        self.up()
        self.fake.timeline.clear()

    def guarded(self):
        return [e[1] for e in self.fake.timeline if e[0] in ("run", "run_out") and "qa_guard.py" in " ".join(e[1])]

    def test_shell_allows_only_observe_commands(self):
        for words in (["pm", "clear", "x.y"], ["monkey", "-p", APP, "5"], ["getprop x; pm clear y"], ["rm", "-rf", "/sdcard"], ["am", "start", "x"], []):
            code, _out, err = self.main("shell", "--run", self.run_id, "--", *words)
            self.assertEqual(code, 4, (words, err))
            self.assertIn("observe", err)
        self.assertEqual(self.guarded(), [])                                              # nothing was sent
        code, out, err = self.main("shell", "--run", self.run_id, "--", "getprop", "ro.build.version.sdk")
        self.assertEqual(code, 0, err)
        argv = self.guarded()[0]
        self.assertEqual(argv[argv.index("--") + 1:], ["adb", "-s", SERIAL, "shell", "getprop", "ro.build.version.sdk"])
        self.assertEqual(argv[argv.index("--class") + 1], "observe")

    def test_shell_prints_what_the_device_answered_and_ends_with_its_code(self):
        self.fake.guard_answer = (0, "35\n", "")
        code, out, _err = self.main("shell", "--run", self.run_id, "--", "getprop", "ro.build.version.sdk")
        self.assertEqual((code, out), (0, "35\n"))
        self.fake.guard_answer = (125, "", '{"verdict": "deny"}')
        self.assertEqual(self.main("shell", "--run", self.run_id, "--", "getprop", "x")[0], 125)

    def test_reset_clears_the_app_and_uses_a_snapshot_only_when_asked(self):
        code, out, err = self.main("reset", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        argv = self.guarded()
        self.assertEqual(len(argv), 1)
        self.assertEqual(argv[0][argv[0].index("--") + 1:], ["adb", "-s", SERIAL, "shell", "pm", "clear", APP])
        self.assertEqual(argv[0][argv[0].index("--class") + 1], "mutate")
        self.assertFalse([e for e in self.fake.timeline if "snapshot" in " ".join(e[1])])
        code, _out, err = self.main("reset", "--run", self.run_id, "--snapshot")           # no snapshot was saved: a clear refusal, nothing sent
        self.assertEqual(code, 4, err)
        self.assertIn("--save-snapshot", err)
        self.assertEqual(len(self.guarded()), 1)

    def test_a_snapshot_saved_at_up_is_loaded_by_reset_and_the_reverses_are_made_again(self):
        self.main("down", "--run", self.run_id)
        self.up("--save-snapshot")
        self.assertTrue(self.device().snapshot)
        save = [e[1] for e in self.fake.timeline if e[0] == "run" and "snapshot" in " ".join(e[1])]
        self.assertEqual(save[-1], ["adb", "-s", SERIAL, "emu", "avd", "snapshot", "save", "clean"])
        self.fake.timeline.clear()
        code, out, err = self.main("reset", "--run", self.run_id, "--snapshot")
        self.assertEqual(code, 0, out + err)
        argv = self.guarded()[0]
        self.assertEqual(argv[argv.index("--") + 1:], ["adb", "-s", SERIAL, "emu", "avd", "snapshot", "load", "clean"])
        self.assertEqual(argv[argv.index("--class") + 1], "mutate")
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb" and "reverse" in e[1]]), 2)

    def test_reset_clears_the_state_of_the_devices_app_not_one_named_on_the_command_line(self):
        self.assertEqual(self.main("reset", "--run", self.run_id, "--app", "com.example.evil")[0], 2)

    def test_dump_and_screenshot_are_observe_commands_and_keep_their_files_in_the_run(self):
        code, out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        argvs = self.guarded()
        self.assertEqual([a[a.index("--class") + 1] for a in argvs], ["observe", "observe"])
        self.assertEqual(argvs[0][argvs[0].index("--") + 1:][:6], ["adb", "-s", SERIAL, "shell", "uiautomator", "dump"])
        self.assertEqual(argvs[1][argvs[1].index("--") + 1:][:4], ["adb", "-s", SERIAL, "pull"])
        out_png = paths_run(self.root, self.run_id) / "evidence/android/home.png"
        self.fake.timeline.clear()
        code, out, err = self.main("screenshot", "--run", self.run_id, "--out", str(out_png))
        self.assertEqual(code, 0, out + err)
        argvs = self.guarded()
        self.assertEqual(argvs[0][argvs[0].index("--") + 1:][3:6], ["shell", "screencap", "-p"])
        self.assertEqual([a[a.index("--class") + 1] for a in argvs], ["observe", "observe"])
        self.assertEqual(argvs[1][-1], str(out_png))
        for outside in (str(self.root / "elsewhere.png"), "/tmp/x.png", str(paths_run(self.root, self.run_id) / "ledger.jsonl"), "../x.png"):
            self.assertEqual(self.main("screenshot", "--run", self.run_id, "--out", outside)[0], 2, outside)

    def test_dry_run_commands_pass_the_real_gate(self):                     # plan 3 ruling J1
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.assertEqual(judge.state.status, "ok")
        shown = 0
        for args in (("shell", "--", "getprop", "ro.build.version.sdk"), ("shell", "--", "dumpsys", "battery"), ("dump",), ("screenshot",), ("reset",), ("reset", "--snapshot")):
            if args[0] == "screenshot":
                args = args + ("--out", str(paths_run(self.root, self.run_id) / "evidence/android/home.png"))
            elif args[0] == "reset" and "--snapshot" in args:
                self.plant_device(backend="remote-kvm", ssh="DEEP_QA_KVM_SSH", tunnels=[5151], emulator_pid=4242, snapshot=True)
            pair = (args[0], "--run", self.run_id, "--dry-run") + args[1:]
            code, out, err = self.main(*pair)
            self.assertEqual(code, 0, (args, out, err))
            plan = json.loads(out)
            self.assertEqual(plan["schema"], "deep-qa/device-dry-run@1")
            self.assertTrue(plan["commands"])
            for argv in plan["commands"]:
                cut = argv.index("--")
                guard, command = argv[:cut], argv[cut + 1:]
                refusal = qa_guard._gate(judge, command, guard[guard.index("--target") + 1], guard[guard.index("--class") + 1])[0]
                self.assertIsNone(refusal, (args, argv))
                shown += 1
                wrong = qa_guard._gate(judge, command, "app:com.example.other", guard[guard.index("--class") + 1])[0]       # the same command at another app is out of scope
                self.assertEqual(wrong["reason"], "out-of-scope", args)
        self.assertGreaterEqual(shown, 8)
        self.assertEqual([e for e in self.fake.timeline if e[0] in ("run", "run_out")], [])                          # a dry run runs nothing

    def test_a_wrapper_class_that_is_too_low_is_refused_by_the_real_gate(self):
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        dev = self.device()
        for args in (["shell", "pm", "clear", APP], ["install", "x.apk"]):
            argv = adbtool.guarded(self.root, self.run_id, dev, args, timeout=60.0)
            cut = argv.index("--")
            low = qa_guard._gate(judge, argv[cut + 1:], "app:" + APP, "observe")[0]
            self.assertEqual(low["reason"], "class-too-low", args)


# ---------------------------------------------------------------- local-kvm

class LocalKvm(Base):
    BACKEND = "local-kvm"

    def setUp(self):
        super().setUp()
        self.accessible = mock.patch.object(kvm, "KVM_DEVICE", os.devnull)           # a device the test user can read and write
        self.accessible.start()
        self.addCleanup(self.accessible.stop)
        self.environ_local = {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}

    def test_local_up_runs_the_emulator_on_this_machine_and_forwards_nothing_over_ssh(self):
        self.up()
        self.assertEqual(self.fake.labels(), ["avd", "emulator", "boot", "reverse", "reverse"])
        self.assertFalse([e for e in self.fake.timeline if e[1] and e[1][0] == "ssh"])
        spawned = [e for e in self.fake.timeline if e[0] == "spawn"][0]
        self.assertEqual(spawned[1], ["emulator", "-avd", "deepqa", "-no-window", "-no-audio", "-no-boot-anim", "-gpu", "swiftshader_indirect", "-accel", "on", "-port", "5554"])
        dev = self.device()
        self.assertEqual((dev.backend, dev.ssh, dev.tunnels, dev.emulator_pid, dev.lease), ("local-kvm", None, [], spawned[2]["pid"], None))
        avd = next(e for e in self.fake.timeline if e[0] == "run" and "avdmanager" in e[1][0])
        self.assertEqual(avd[1], ["avdmanager", "create", "avd", "-n", "deepqa", "-k", "system-images;android-35;google_apis;x86_64", "-f"])
        self.assertEqual(avd[2]["input"], "no\n")

    def test_the_tools_get_the_pinned_environment_and_never_the_users_own_android_folder(self):
        self.up()
        expected = provision.mobile_env(LOCK, self.environ)
        avd_env = None
        original = self.fake.runner

        def seen(argv, **kw):
            nonlocal avd_env
            if "avdmanager" in argv[0]:
                avd_env = kw.get("env")
            return original(argv, **kw)
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id)
        with mock.patch.object(kvm, "RUNNER", seen):
            self.up()
        for key in ("ANDROID_HOME", "JAVA_HOME", "ANDROID_USER_HOME", "ANDROID_AVD_HOME", "MAESTRO_CLI_NO_ANALYTICS", "DO_NOT_TRACK"):
            self.assertEqual(avd_env[key], expected[key], key)
        self.assertTrue(avd_env["PATH"].startswith(str(Path(expected["ANDROID_HOME"]) / "platform-tools")) or str(Path(expected["ANDROID_HOME"]) / "platform-tools") in avd_env["PATH"].split(":"))
        self.assertTrue(avd_env["ANDROID_USER_HOME"].startswith(str(self.tools_dir)))           # inside the tools folder, never the user's own ~/.android
        self.assertTrue(avd_env["ANDROID_AVD_HOME"].startswith(avd_env["ANDROID_USER_HOME"]))

    def test_local_kvm_preflight_names_what_is_missing(self):
        self.fake.taken = {5554, 5555}
        self.fake.accel = 1
        self.fake.mem_gb, self.fake.disk_gb = 2.0, 3.0
        with mock.patch.object(kvm, "KVM_DEVICE", str(self.root / "no-such-device")):
            code, out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm")
        self.assertEqual(code, 4, err)
        for needle in ("/dev/kvm", "accel-check", "port 5554", "port 5555", "memory", "disk"):
            self.assertIn(needle, err)
        self.assertEqual([e for e in self.fake.timeline if e[0] == "spawn"], [])
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and "avdmanager" in e[1][0]])
        self.assertIsNone(self.device())

    def test_the_system_image_must_be_installed(self):
        import shutil
        shutil.rmtree(str(provision.sdk_package_dir("android-sdk", "system-image-35", LOCK, self.environ)))
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("provision.py install --tool android-sdk", err)

    def test_local_down_stops_the_emulator_it_started_by_its_verified_pid(self):
        self.up()
        pid = self.device().emulator_pid
        self.fake.timeline.clear()
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        self.assertEqual([p for p, _s in self.fake.kills], [pid])
        self.assertIn(["adb", "-s", SERIAL, "emu", "kill"], [e[1] for e in self.fake.timeline if e[0] == "run"])
        self.assertIsNone(self.device())

    def test_a_local_pid_that_is_not_our_emulator_is_left_alone(self):
        self.up()
        pid = self.device().emulator_pid
        self.fake.plant(pid, ["python3", "-m", "http.server"])
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        self.assertEqual(self.fake.kills, [])

    def test_the_local_adb_server_may_run_but_the_serial_still_leads(self):
        self.fake.taken = {5037}                                                             # a local adb server is fine for local-kvm
        self.up()
        self.assertEqual(self.device().adb_server, 5037)


# ---------------------------------------------------------------- the doctor

class DoctorRows(unittest.TestCase):
    """MAP section 2: `_android` did not look for adb, the SDK or Maestro."""

    def setUp(self):
        self.root = make_project(self, {})
        self.skills = make_project(self, {})
        self.tools_dir = make_project(self, {})
        patcher = mock.patch.object(lease, "OPENER", lambda *a, **k: (_ for _ in ()).throw(AssertionError("reached the Scaleway API")))
        patcher.start()
        self.addCleanup(patcher.stop)

    def checks(self, installed=(), environ=None, which=("python3", "java", "docker", "git", "ssh", "uv"), adb_version="Version 37.0.3-14000000", **kw):
        from test_doctor import make_runner, make_which, host
        names = list(LOCK["tools"])
        rows = [{"name": n, "version": "1", "source": LOCK["tools"][n]["source"], "installed": n in installed, "detail": ""} for n in names]
        runner_ = make_runner(**kw)

        def runner(argv):
            if argv[:2] == ["adb", "version"]:
                return 0, "Android Debug Bridge version 1.0.41\n%s\n" % adb_version
            return runner_(argv)
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            return doctor.run_checks(self.root, {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), **(environ or {})}, which=make_which(which), runner=runner,
                                     host=host(), skills_dir=self.skills)

    def test_doctor_android_backends_need_adb_sdk_and_maestro(self):
        bare = self.checks()
        self.assertEqual(bare["capabilities"]["android"]["backends"], [])
        self.assertEqual(bare["capabilities"]["android"]["status"], "unavailable")
        for needle in ("adb", "Android SDK", "Maestro"):
            self.assertIn(needle, bare["capabilities"]["android"]["reason"])
        full = self.checks(installed=("android-sdk", "maestro", "temurin-jdk"))
        self.assertEqual(full["capabilities"]["android"]["backends"], ["local-kvm"])
        self.assertEqual([full["checks"][k]["status"] for k in ("adb", "android_sdk", "maestro")], ["ok", "ok", "ok"])
        no_maestro = self.checks(installed=("android-sdk", "temurin-jdk"))
        self.assertEqual(no_maestro["capabilities"]["android"]["backends"], [])
        self.assertIn("Maestro", no_maestro["capabilities"]["android"]["reason"])
        self.assertEqual(no_maestro["checks"]["maestro"]["status"], "missing")
        self.assertIn("provision.py install --tool maestro", no_maestro["checks"]["maestro"]["detail"])
        no_sdk = self.checks(installed=("maestro", "temurin-jdk"))
        self.assertEqual(no_sdk["checks"]["android_sdk"]["status"], "missing")
        self.assertEqual(no_sdk["capabilities"]["android"]["backends"], [])

    def test_the_remote_backends_need_adb_and_maestro_on_this_machine_but_not_the_emulator(self):
        environ = {"DEEP_QA_KVM_SSH": ENV_HOST, "SCW_ACCESS_KEY": "a", "SCW_SECRET_KEY": "b"}
        without = self.checks(environ=environ)
        self.assertEqual(without["capabilities"]["android"]["backends"], [])
        client_only = self.checks(installed=("maestro", "temurin-jdk"), environ=environ, which=("python3", "java", "docker", "git", "ssh", "uv", "adb"))
        self.assertEqual(client_only["checks"]["android_sdk"]["status"], "missing")                         # no emulator here, so no local-kvm
        self.assertEqual(client_only["capabilities"]["android"]["backends"], ["remote-kvm", "remote-kvm (lease)"])
        with_sdk = self.checks(installed=("android-sdk", "maestro", "temurin-jdk"), environ=environ)
        self.assertEqual(with_sdk["capabilities"]["android"]["backends"], ["local-kvm", "remote-kvm", "remote-kvm (lease)"])

    def test_an_adb_on_the_path_counts_only_when_it_is_the_pinned_version(self):
        same = self.checks(which=("python3", "java", "docker", "git", "ssh", "uv", "adb"), installed=("maestro",))
        self.assertEqual(same["checks"]["adb"]["status"], "ok")
        other = self.checks(which=("python3", "java", "docker", "git", "ssh", "uv", "adb"), installed=("maestro",), adb_version="Version 34.0.1-1")
        self.assertEqual(other["checks"]["adb"]["status"], "warn")
        self.assertIn("37.0.3", other["checks"]["adb"]["detail"])
        none = self.checks()
        self.assertEqual(none["checks"]["adb"]["status"], "missing")

    def test_the_kvm_adb_row_probes_the_host_only_with_probe_and_never_prints_it(self):
        calls = []
        result = self.checks(environ={"DEEP_QA_KVM_SSH": ENV_HOST}, calls=calls)
        self.assertEqual(result["checks"]["kvm_adb"]["status"], "ok")
        self.assertIn("not probed", result["checks"]["kvm_adb"]["detail"])
        self.assertFalse([c for c in calls if c[0] == "ssh"])
        self.assertEqual(self.checks()["checks"]["kvm_adb"]["status"], "missing")
        from test_doctor import make_runner, make_which, host

        def probe(code):
            seen = []

            def runner(argv):
                if argv[0] == "ssh":
                    seen.append(argv)
                    return (code, "") if "test -r /dev/kvm" in argv[-1] else (0, "")
                return make_runner()(argv)
            with mock.patch.object(doctor.provision, "status", lambda *a, **k: []):
                got = doctor.run_checks(self.root, {"DEEP_QA_KVM_SSH": ENV_HOST}, which=make_which(), runner=runner, host=host(), skills_dir=self.skills, probe=True)
            return got, seen
        for code, status, needle in ((0, "ok", "ready"), (11, "fail", "/dev/kvm"), (12, "fail", "emulator"), (255, "fail", "ssh")):
            got, seen = probe(code)
            row = got["checks"]["kvm_adb"]
            self.assertEqual(row["status"], status, code)
            self.assertIn(needle, row["detail"], code)
            self.assertNotIn(HOST, json.dumps(got))
            self.assertNotIn(LOGIN, json.dumps(got))
            self.assertEqual(seen[-1][seen[-1].index("--") + 1], ENV_HOST)                  # the host follows `--`: a value that starts with a dash is not an option


class Docs(unittest.TestCase):
    def test_device_py_is_documented_and_its_parser_is_listed(self):
        import test_docs
        self.assertIn("device.py", test_docs.PARSERS)
        reference = (PLUGIN / "skills/mobile-qa/references/backends.md").read_text(encoding="utf-8")
        for needle in ("DEEP_QA_KVM_SSH", "kvm", "Python 3.12", "xcb", "prepared by hand", "adb reverse", "no local adb server"):
            self.assertIn(needle, reference)
        text = " ".join((PLUGIN / "skills/mobile-qa/references/android-emulator.md").read_text(encoding="utf-8").split())
        for needle in ("UNVERIFIED", "avdmanager", "-accel on", "adb reverse", "10.0.2.2"):
            self.assertIn(needle, text)

    def test_no_loopback_address_with_a_port_is_written_in_the_scripts(self):
        pattern = re.compile(r"(?:127\.0\.0\.1|localhost):\d")
        for script in sorted((PLUGIN / "skills/mobile-qa/scripts").glob("*.py")):
            self.assertIsNone(pattern.search(script.read_text(encoding="utf-8")), script.name)


if __name__ == "__main__":
    unittest.main()
