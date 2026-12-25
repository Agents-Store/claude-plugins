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
import shutil
import signal
import stat
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
from hopmachine import vouch_lease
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
from cmdkit import Stop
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
        self.envs = []                                   # the environment of every command and spawn
        self.ssh_config = ""                             # what `ssh -G` prints
        self.gateway_ports = False                       # the host's sshd opens the -R ports to every address
        self.no_listener = False
        self.listening = set()
        self.server = "new"                              # whether the host had an adb server before
        self.pid_line = "pid=4242"
        self.reverse_code = 0
        self.adb_version = None
        self.state = "device"
        self.on_guard = None
        self.adb_daemon_new = True                       # `adb start-server` starts a daemon (and says so) when none answered
        self.start_code = 0
        self.listing_after = 0                           # the -R ports show up in `ss` only from this call on
        self.ss_calls = 0
        self.make_pull = True
        self.pull_bytes = b"<hierarchy/>"                 # what `adb pull` leaves at its target

    # ---- the seams
    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, kw))
        self.envs.append(env)
        words = " ".join(argv)
        if argv[:2] == ["adb", "version"]:
            if self.adb_version is not None:
                return self.adb_version
            return 0, "Android Debug Bridge version 1.0.41\nVersion %s-14000000\n" % kvm.pinned_adb_revision(LOCK), ""
        if argv[:2] == ["ssh", "-G"]:
            return 0, self.ssh_config, ""
        if argv[:2] == ["adb", "start-server"]:
            return 0, ("* daemon not running; starting now at tcp:5037\n* daemon started successfully\n" if self.adb_daemon_new else ""), ""
        if argv[0] == "ssh" and argv[-1].endswith("ss -ltn"):
            self.ss_calls += 1
            address = "0.0.0.0" if self.gateway_ports else LOOP
            shown = sorted(self.listening) if self.ss_calls > self.listing_after else []
            lines = "".join("LISTEN 0 128 %s:%d 0.0.0.0:*\n" % (address, port) for port in shown) if not self.no_listener else ""
            return 0, "State Recv-Q Send-Q Local Address:Port Peer Address:Port\n" + lines, ""
        if argv[:1] == ["adb"] and "reverse" in argv and self.reverse_code:
            return self.reverse_code, "", ""
        if argv[:1] == ["emulator"] and "-accel-check" in argv:
            return self.accel, "accel\n0\nKVM is installed and usable.\naccel\n", ""
        if "sys.boot_completed" in words:
            self.polls += 1
            return (0, "1\r\n", "") if self.polls > self.boot_after else (0, "\r\n", "")
        if "get-state" in words:
            return 0, self.state + "\n", ""
        for marker, code in self.remote_codes.items():
            if marker in words:
                return code, "", "ssh: connect to host %s port 22: Connection refused (%s)" % (HOST, LOGIN)
        if argv[0] == "ssh" and "emulator -avd" in words:
            return self.start_code, "server=%s\n%s\n" % (self.server, self.pid_line) if self.pid_line else "server=%s\n" % self.server, ""
        if "qa_guard.py" in words:
            tail = argv[argv.index("--") + 1:]
            if self.on_guard is not None:
                self.on_guard(argv)
            if "pull" in tail and self.make_pull and self.guard_answer[0] == 0:
                Path(tail[-1]).write_bytes(self.pull_bytes)
            return self.guard_answer
        return 0, "", ""

    def spawn(self, argv, *, env=None, log=None):
        argv = [str(w) for w in argv]
        pid = next(self.pids)
        self.timeline.append(("spawn", argv, {"pid": pid, "log": log}))
        self.envs.append(env)
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in argv) + b"\0")
        self.alive.add(pid)
        if argv[0] == "ssh":
            self.taken.add(kvm.ADB_PORT)                          # the tunnel listens on this machine's adb port
            self.listening = {int(argv[i + 1].split(":")[1]) for i, word in enumerate(argv) if word == "-R"}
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
                    mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android/cpuinfo-vmx.txt"),          # a CPU with the flag, whatever machine the suite runs on
                    mock.patch.object(kvm, "SYSTEM", lambda: "Linux"),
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
        found = dict(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None, tunnels=[], emulator_pid=None, ports=[], snapshot=False,
                     adb_started=False)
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


# ---------------------------------------------------------------- what an earlier capture left, and the capture's CA

class Stale(Base):
    def guarded_adb(self):
        """The words after `adb -s SERIAL` of every guarded adb command, in order."""
        return [e[1][e[1].index("--") + 4:] for e in self.fake.timeline if e[0] == "run" and "qa_guard.py" in " ".join(e[1][:3]) and "--" in e[1]]

    def test_up_clears_a_proxy_and_the_reverses_a_persisted_device_kept_before_it_makes_its_own(self):
        for backend in ("remote-kvm", "local-kvm"):
            with self.subTest(backend):
                self.fake.timeline.clear()
                with mock.patch.object(kvm, "KVM_DEVICE", os.devnull):
                    self.up(backend=backend)
                self.assertEqual(self.guarded_adb(), [["shell", "settings", "put", "global", "http_proxy", ":0"], ["reverse", "--remove-all"]])
                cleared = max(i for i, e in enumerate(self.fake.timeline) if e[0] == "run" and e[1][0] != "ssh" and "qa_guard.py" in " ".join(e[1][:3]))
                own = [i for i, e in enumerate(self.fake.timeline) if e[0] == "run" and e[1][:2] == ["adb", "-s"] and "reverse" in e[1]]
                self.assertTrue(own)
                self.assertLess(cleared, min(own))                                    # the run's own reverses come after the clearing
                self.main("down", "--run", self.run_id)

    def test_the_real_gate_takes_the_clearing_commands_of_up_and_the_recovery(self):                       # plan 3 ruling J1
        """The judge is built as `qa_guard run` builds it, with the run id: without one the `scope-unconfirmed` question is never asked."""
        dev = self.plant_device()
        commands = (["shell", "settings", "put", "global", "http_proxy", ":0"], ["reverse", "--remove-all"], ["reverse", "--list"], ["reverse", "--remove", "tcp:40999"])
        unconfirmed = qa_guard.Judge(self.root, qa_guard.load_state(self.root), self.run_id, None)
        self.assertEqual(unconfirmed.state.status, "ok")
        for args in commands:
            argv = adbtool.guarded(self.root, self.run_id, dev, args, timeout=60.0)
            cut = argv.index("--")
            refusal = qa_guard._gate(unconfirmed, argv[cut + 1:], "app:" + APP, "mutate")[0]
            self.assertIsNotNone(refusal, args)                                                      # the scope is not confirmed: the gate asks, it does not allow
            self.assertEqual(refusal["reason"], "scope-unconfirmed", args)
        confirm_scope(self.root, self.run_id)
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), self.run_id, None)         # a new judge: the confirmation is read once per judge
        for args in commands:
            argv = adbtool.guarded(self.root, self.run_id, dev, args, timeout=60.0)
            cut = argv.index("--")
            cls = argv[argv.index("--class") + 1]
            self.assertEqual(cls, "mutate", args)                                                   # the guard's own class: `reverse --list` is not read as `observe`
            self.assertIsNone(qa_guard._gate(judge, argv[cut + 1:], "app:" + APP, cls)[0], args)
            self.assertEqual(qa_guard._gate(judge, argv[cut + 1:], "app:com.example.other", cls)[0]["reason"], "out-of-scope", args)
            self.assertEqual(qa_guard._gate(judge, argv[cut + 1:], "app:" + APP, "observe")[0]["reason"], "class-too-low", args)

    def test_a_device_that_will_not_clear_a_stale_setting_is_not_used_and_its_emulator_is_stopped(self):
        self.fake.guard_answer = (1, "", "")
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("earlier run", err)
        self.assertIsNone(self.device())
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1]])       # the emulator on the host is stopped again

    def kill_a_capture(self, token="a1b2c3d4e5f6", port=40999):
        marker = paths_run(self.root, self.run_id).joinpath(*devstate.MARKER_PARTS)
        marker.parent.mkdir(parents=True, exist_ok=True)
        common.write_json_atomic(marker, {"token": token, "port": port, "remote": self.BACKEND == "remote-kvm"})
        ca = paths_run(self.root, self.run_id).joinpath(*devstate.CA_PARTS)
        ca.mkdir(parents=True, exist_ok=True)
        (ca / "mitmproxy-ca.pem").write_text("demo-key-material\n", encoding="utf-8")
        return marker, ca

    def test_down_of_a_run_with_a_killed_capture_undoes_it_first_on_both_sides_and_removes_the_ca(self):
        self.up()
        marker, ca = self.kill_a_capture()
        self.fake.timeline.clear()
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.guarded_adb()[0], ["shell", "settings", "put", "global", "http_proxy", ":0"])
        removals = [e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "rm -rf" in e[1][-1] and "traffic-a1b2c3d4e5f6" in e[1][-1]]
        self.assertEqual(len(removals), 1)                                                # the host's private folder of the killed capture
        first_stop = min(i for i, e in enumerate(self.fake.timeline) if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1])
        self.assertLess(self.fake.timeline.index(next(e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "rm -rf" in e[1][-1])), first_stop)       # before the emulator stops
        self.assertFalse(marker.exists())
        self.assertFalse(ca.exists())
        self.assertIsNone(self.device())

    def test_down_that_cannot_undo_a_killed_capture_keeps_the_device_record_and_exits_4(self):
        self.up()
        marker, ca = self.kill_a_capture()
        self.fake.guard_answer = (1, "", "")                                              # the device does not take `settings put`
        code, _out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("could not be undone", err)
        self.assertIsNotNone(self.device())                                               # so that `down` can be run again
        self.assertTrue(marker.exists())
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1]])
        self.fake.guard_answer = (0, "", "")
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        self.assertIsNone(self.device())

    def test_a_ca_that_cannot_be_removed_keeps_the_device_record_and_exits_4(self):
        self.up()
        with mock.patch.object(devstate, "forget_authority", lambda root, run_id: False):
            code, _out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 4)
        self.assertIn("CA could not be removed", err)
        self.assertIsNotNone(self.device())
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)

    def test_the_ca_is_never_followed_through_a_link_at_any_component(self):
        run = paths_run(self.root, self.run_id)
        elsewhere = make_project(self, {"ca/keep.pem": "KEEP", "traffic/ca/keep.pem": "KEEP", "mobile/traffic/ca/keep.pem": "KEEP"})
        cases = (("ca", run / "mobile" / "traffic", "ca", elsewhere / "ca"), ("traffic", run / "mobile", "traffic", elsewhere / "traffic"), ("mobile", run, "mobile", elsewhere / "mobile"))
        for what, parent, name, target in cases:
            with self.subTest(what):
                for leftover in (run / "mobile",):
                    if leftover.is_symlink():
                        leftover.unlink()
                    else:
                        shutil.rmtree(str(leftover), ignore_errors=True)
                parent.mkdir(parents=True, exist_ok=True)
                os.symlink(str(target), str(parent / name))
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertTrue(devstate.forget_authority(self.root, self.run_id))
                self.assertFalse(os.path.lexists(str(parent / name)))                       # the link is gone
                self.assertTrue(any(target.rglob("keep.pem")), what)                         # and what it pointed at is not touched
                self.assertIn("is a link", err.getvalue())
        shutil.rmtree(str(run / "mobile"), ignore_errors=True)
        self.assertTrue(devstate.forget_authority(self.root, self.run_id))                   # nothing there: nothing left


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
                    if word == "adb" and (at == 0 or command[at - 1] in (";", "&", "&&", "|", "||", "then", "else", "do", "if")):          # a command word, not an argument of pgrep
                        seen += 1
                        following = command[at + 1:at + 2]
                        self.assertIn(following, (["-s"], ["start-server"], ["kill-server"], ["version"]), command)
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
    PINS = ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=accept-new", "ForwardAgent=no", "HashKnownHosts=yes", "ServerAliveInterval=15")

    def ssh_commands(self):
        return [e[1] for e in self.fake.timeline if e[0] in ("run", "spawn") and e[1][0] == "ssh"]

    def check(self, argv, where):
        options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        for pin in self.PINS[:5]:
            self.assertIn(pin, options, (where, argv))
        known = [o for o in options if o.startswith("UserKnownHostsFile=")]
        self.assertEqual(len(known), 1, argv)
        self.assertNotIn(known[0].split("=", 1)[1], ("/dev/null", ""), argv)                # a private file, never the user's own and never none
        for pin in ("ControlMaster=no", "ControlPath=none", "ControlPersist=no"):          # a multiplexing master would own the forwards in a process nobody tracks
            self.assertIn(pin, options, (where, argv))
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
        vouch_lease(self.root, record, environ)                                       # the key file of the state home vouches for the address of the record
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

    def test_a_planted_lease_record_is_refused_before_any_ssh_command_runs(self):
        """rr-lease L1: `leases.json` is the project's and the app under test may write it, so the host of an emulator takes its address and login from the lease's key file in the state home, as `remote.py` does."""
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        planted = "198.51.100.77"
        record = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                  "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}
        environ["DEEP_QA_SSH_KEY"] = str(key)
        for how, wanted in (("no key file", "has no key file in the state home"), ("another address", "is not the one its key file in the state home vouches for"),
                            ("another login", "is not the one its key file in the state home vouches for")):
            with self.subTest(how):
                vouched = vouch_lease(self.root, record, environ)
                if how == "no key file":
                    vouched.unlink()
                lease.save_record(self.root, {**record, "ip": planted if how == "another address" else LEASED_HOST, "ssh_user": "mallory" if how == "another login" else "ubuntu"})
                self.fake.timeline.clear()
                code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=environ)
                self.assertEqual(code, 4, err)
                self.assertIn("refused", err)
                self.assertIn(wanted, err)
                self.assertEqual(self.fake.timeline, [], how)                                 # nothing ran: no ssh, no spawn
                for secret in (planted, LEASED_HOST, "mallory"):
                    self.assertNotIn(secret, out + err)
                self.assertIsNone(self.device())

    def test_a_lease_without_a_usable_key_address_or_login_is_a_stop_and_not_a_traceback(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        record = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                  "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}
        no_key = {k: v for k, v in self.environ.items() if k not in ("DEEP_QA_KVM_SSH", "DEEP_QA_SSH_KEY")}
        with_key = {**no_key, "DEEP_QA_SSH_KEY": str(key)}
        for what, change, environ, expect in (("no key", {}, no_key, 4), ("a key that starts with a dash", {}, {**no_key, "DEEP_QA_SSH_KEY": "-oProxyCommand=x"}, 4),
                                              ("a login that is not one", {"ssh_user": "Bad User"}, with_key, 5), ("an address that is not one", {"ip": "not-an-address"}, with_key, 5)):
            lease.save_record(self.root, {**record, **change})
            self.fake.timeline.clear()
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=environ)
            self.assertEqual(code, expect, (what, err))
            self.assertNotIn("Traceback", err)
            self.assertEqual(self.fake.timeline, [], what)
        lease.save_record(self.root, record)                                          # a device that is up, whose key is gone when `down` runs
        vouch_lease(self.root, record, with_key)
        self.assertEqual(self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=with_key)[0], 0)
        code, _out, err = self.main("down", "--run", self.run_id, environ=no_key)
        self.assertEqual(code, 4)
        self.assertNotIn("Traceback", err)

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

    def test_device_json_is_private_from_the_first_byte(self):
        modes = []
        real = os.replace

        def watch(src, dst, *a, **k):
            modes.append(stat.S_IMODE(os.lstat(str(src)).st_mode))
            return real(src, dst, *a, **k)
        with mock.patch.object(common.os, "replace", watch):
            self.plant_device()
        self.assertEqual(modes, [0o600])                                                      # the file that is renamed into place was never wider

    def test_device_json_is_private_and_holds_no_host_and_is_not_in_the_app_model(self):
        self.up()
        path = paths_run(self.root, self.run_id) / "device.json"
        self.assertEqual(stat.S_IMODE(os.lstat(str(path)).st_mode), 0o600)
        data = json.loads(path.read_text())
        self.assertEqual(data["schema"], "deep-qa/device@1")
        self.assertEqual(sorted(data), sorted(["schema", "backend", "serial", "api", "adb_server", "app", "ssh", "lease", "tunnels", "emulator_pid", "udid", "ports", "snapshot",
                                               "adb_started"]))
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
        self.assertIn("for p in 4242;", stops[0])
        self.assertIn("/proc/$p/cmdline", stops[0])                                   # the host stops the emulator only after reading its command line
        self.assertIn("-avd deepqa", stops[0])
        self.assertIsNone(self.device())
        self.assertNotIn("lease.py delete", out)                                      # the note about a rented machine is for a leased host only

    def test_down_leaves_a_process_whose_command_line_is_not_a_tunnel_of_this_plugin(self):
        self.up()
        self.fake.plant(5151, ["ssh", "-N", "-L", forward(9999), "--", "elsewhere"])   # the pid was reused by another ssh
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.fake.kills, [])

    def test_down_removes_the_capture_ca_with_its_key(self):
        self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        folder = self.root / ".deep-qa" / "runs" / self.run_id / "mobile" / "traffic" / "ca"
        folder.mkdir(parents=True)
        (folder / "mitmproxy-ca.pem").write_text("demo-key-material\n", encoding="utf-8")
        self.assertEqual(devstate.CA_PARTS, ("mobile", "traffic", "ca"))
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertFalse(folder.exists())
        self.assertFalse(devstate.forget_authority(self.root, self.run_id) is False)         # nothing to remove is nothing left

    def test_down_says_it_does_not_delete_the_lease_and_how_to_delete_it(self):                 # plan 6 pilot gap: "still runs and is billed" read as a fault when the run deletes the machine anyway
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        lease.save_record(self.root, {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                                      "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"})
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}
        environ["DEEP_QA_SSH_KEY"] = str(key)
        vouch_lease(self.root, {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu"}, environ)
        self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ=environ)
        code, out, err = self.main("down", "--run", self.run_id, environ=environ)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.splitlines()[0], "device stopped")
        self.assertIn("down does not delete the leased machine lease-one: it is billed until it is deleted (lease.py delete --lease lease-one)", out)
        self.assertNotIn("still runs", out + err)                                           # a statement that is true whether or not a later step deletes the machine
        self.assertNotIn(LEASED_HOST, out + err)
        self.up()                                                                           # a device with no lease says neither
        code, out, err = self.main("down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out, "device stopped\n")
        self.assertNotIn("does not delete", out + err)
        self.assertNotIn("lease.py delete", out + err)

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

    def test_the_emulator_gets_4_gb_and_6_cores_by_default_and_the_options_change_them(self):          # Task 14, round 3: 0 lost runs in 10 with them, 9 failed in 10 without (loss-rates.json)
        import json as _json
        rates = _json.loads((FIXTURES / "maestro/live/loss-rates.json").read_text(encoding="utf-8"))["candidates"]
        failed = lambda name: sum(1 for o in rates[name]["outcomes"] if not o["passed"])
        self.assertEqual((failed("baseline"), failed("memory 4096 MB and 6 cores")), (9, 0))
        self.assertEqual(rates["memory 4096 MB and 6 cores"]["flags"], ["--memory-mb", "4096", "--cores", "6"])
        self.assertEqual((kvm.DEFAULT_MEMORY_MB, kvm.DEFAULT_CORES), (4096, 6))
        flags = kvm.emulator_flags()
        self.assertEqual(flags[flags.index("-gpu") + 1], "swiftshader_indirect")                       # the renderer stays: another one did not help
        self.assertEqual(flags[-4:], ("-memory", "4096", "-cores", "6"))
        self.assertEqual(kvm.emulator_flags(available_cores=2)[-2:], ("-cores", "2"))                   # a machine with fewer cores gives what it has
        self.assertEqual(kvm.emulator_flags(available_cores=64)[-2:], ("-cores", "6"))
        flags = kvm.emulator_flags("swangle_indirect", 2048, 3)
        self.assertEqual(flags[flags.index("-gpu") + 1], "swangle_indirect")
        self.assertEqual(flags[-4:], ("-memory", "2048", "-cores", "3"))
        for bad in (("host", None, None), (None, 100, None), (None, None, 0), (None, True, None), (None, None, 99)):
            with self.assertRaises(kvm.Stop, msg=bad):
                kvm.emulator_flags(*bad)
        self.main("down", "--run", self.run_id)
        self.fake.timeline.clear()
        self.up()
        started = next(" ".join(argv) for kind, argv, *_r in self.fake.timeline if kind == "run" and "emulator -avd" in " ".join(argv))
        self.assertIn("-memory 4096 -cores 6", started)
        self.main("down", "--run", self.run_id)
        self.fake.timeline.clear()
        self.up("--gpu", "swangle_indirect", "--memory-mb", "8192", "--cores", "8")
        started = next(" ".join(argv) for kind, argv, *_r in self.fake.timeline if kind == "run" and "emulator -avd" in " ".join(argv))
        self.assertIn("-gpu swangle_indirect", started)
        self.assertIn("-memory 8192 -cores 8", started)
        self.main("down", "--run", self.run_id)
        self.fake.timeline.clear()
        self.up("--memory-mb", "10", expect=2)                                                    # refused before the host is touched
        self.assertEqual(self.fake.timeline, [])

    def test_a_snapshot_on_a_remote_device_is_refused_before_anything_starts(self):               # Task 14: the live run, `adb emu avd snapshot list` -> could not connect to TCP port 5554
        recorded = (FIXTURES / "android/live/emu-snapshot-list.txt").read_text(encoding="utf-8")
        self.assertIn("could not connect to TCP port 5554", recorded)
        self.main("down", "--run", self.run_id)
        self.fake.timeline.clear()
        out, err = self.up("--save-snapshot", backend="remote-kvm", expect=2)
        self.assertIn("local-kvm", err)
        self.assertEqual(self.fake.timeline, [])                                                    # no ssh, no spawn, no avdmanager
        self.assertIsNone(self.device())

    def test_a_snapshot_saved_at_up_is_loaded_by_reset_and_the_reverses_are_made_again(self):
        self.main("down", "--run", self.run_id)
        self.up("--save-snapshot", backend="local-kvm")                                          # only here: on a remote host `adb emu` does not reach the console (Task 14)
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
        self.assertRegex(argvs[1][-1], r"/evidence/android/\.screen-[0-9a-f]{12}\.tmp$")
        self.assertTrue(out_png.is_file())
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

    def test_local_up_gives_the_emulator_the_cores_this_machine_has_when_fewer_than_six(self):
        with mock.patch.object(os, "cpu_count", lambda: 2):
            self.up()
        spawned = [e for e in self.fake.timeline if e[0] == "spawn"][0]
        self.assertEqual(spawned[1][-4:], ["-memory", "4096", "-cores", "2"])

    def test_local_up_runs_the_emulator_on_this_machine_and_forwards_nothing_over_ssh(self):
        with mock.patch.object(os, "cpu_count", lambda: 24):
            self.up()
        self.assertEqual(self.fake.labels(), ["avd", "emulator", "boot", "reverse", "reverse"])
        self.assertFalse([e for e in self.fake.timeline if e[1] and e[1][0] == "ssh"])
        spawned = [e for e in self.fake.timeline if e[0] == "spawn"][0]
        self.assertEqual(spawned[1], ["emulator", "-avd", "deepqa", "-no-window", "-no-audio", "-no-boot-anim", "-gpu", "swiftshader_indirect", "-accel", "on", "-port", "5554", "-memory", "4096", "-cores", "6"])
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
        self.fake.timeline.clear()
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        self.assertEqual(self.fake.kills, [])
        self.assertNotIn(["adb", "-s", SERIAL, "emu", "kill"], [e[1] for e in self.fake.timeline if e[0] == "run"])      # not even its console

    def test_the_local_adb_server_may_run_but_the_serial_still_leads(self):
        self.fake.taken = {5037}                                                             # a local adb server is fine for local-kvm
        self.up()
        self.assertEqual(self.device().adb_server, 5037)

    def status(self):
        code, out, err = self.main("status", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_status_says_whether_the_emulator_process_is_alive(self):                         # plan 6, B7 scope addition: remote.md says a login that ends the emulator makes `status` report it as not up
        self.up()
        pid = self.device().emulator_pid
        info = self.status()
        self.assertIs(info["emulator_alive"], True)
        self.assertEqual(info["adb_state"], "device")
        self.fake.kill(pid, signal.SIGTERM)                                                  # the login ended: the process is gone and adb answers nothing
        self.fake.state = ""
        info = self.status()
        self.assertIs(info["emulator_alive"], False)
        self.assertEqual(info["adb_state"], "unknown")
        self.assertEqual(info["emulator_pid"], pid)                                          # the record is not rewritten by a status
        self.assertEqual(self.device().emulator_pid, pid)

    def test_a_recorded_pid_that_is_another_program_or_another_users_process_is_not_our_emulator(self):
        self.up()
        pid = self.device().emulator_pid
        self.fake.plant(pid, ["python3", "-m", "http.server"])
        self.assertIs(self.status()["emulator_alive"], False)
        self.fake.plant(pid, ["emulator", "-avd", kvm.AVD_NAME, "-no-window"])
        self.assertIs(self.status()["emulator_alive"], True)
        other = os.geteuid() + 1
        with mock.patch.object(os, "geteuid", lambda: other):                                # the process is not owned by the user that asks
            self.assertIs(self.status()["emulator_alive"], False)
        self.assertEqual(self.fake.kills, [])                                                # a status sends no signal

    def test_status_of_a_remote_device_does_not_claim_anything_about_a_process_it_cannot_see(self):
        self.up(backend="remote-kvm")                                                       # the emulator's pid is on the host
        self.assertNotIn("emulator_alive", self.status())


# ---------------------------------------------------------------- plan 6, B4: the preflight that starts nothing

class Preflight(Base):
    """`device.py preflight --backend local-kvm [--api N]` runs `kvm.local_preflight` and nothing else: `ok`, or every missing part. `local_preflight` names the virtualization flag."""
    BACKEND = "local-kvm"

    def preflight(self, *extra):
        return self.main("preflight", "--backend", "local-kvm", *extra, environ={k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"})

    def spawned_or_started(self):
        return [e for e in self.fake.timeline if e[0] in ("spawn", "kill") or (e[0] == "run" and e[1][0] != "emulator")]

    def test_device_preflight_lists_every_missing_part_and_starts_no_process(self):
        self.fake.taken = {5554, 5555}
        self.fake.accel = 1
        self.fake.mem_gb, self.fake.disk_gb = 2.0, 3.0
        shutil.rmtree(str(provision.sdk_package_dir("android-sdk", "system-image-35", LOCK, self.environ)))
        with mock.patch.object(kvm, "KVM_DEVICE", str(self.root / "no-such-device")), mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android/cpuinfo-no-virtualization.txt"):
            code, out, err = self.preflight()
        self.assertEqual(code, 4, err)
        self.assertEqual(out, "")
        for needle in ("no `vmx`/`svm` flag", "/dev/kvm", "accel-check", "port 5554", "port 5555", "memory", "disk", "system image of API 35"):
            self.assertIn(needle, err)                                                     # every part, not only the first
        self.assertEqual(self.spawned_or_started(), [], "nothing is started, stopped or created")
        self.assertEqual([e[1] for e in self.fake.timeline if e[0] == "run"], [["emulator", "-accel-check"]], "the only process is the emulator's own acceleration check")
        self.assertIsNone(self.device(), "no device record, no run needed")
        self.assertFalse((paths_run(self.root, self.run_id) / "device").exists())

    def test_device_preflight_prints_ok_and_takes_the_api_level(self):
        code, out, err = self.preflight()
        self.assertEqual((code, out.strip()), (0, "ok"), err)
        shutil.rmtree(str(provision.sdk_package_dir("android-image-34", "system-image-34", LOCK, self.environ)))
        code, _out, err = self.preflight("--api", "34")
        self.assertEqual(code, 4, err)
        self.assertIn("system image of API 34", err)
        self.assertIn("android-image-34", err)
        code, _out, err = self.preflight("--api", "33")
        self.assertEqual(code, 2, err)                                                      # not one of the APIs the plugin has an image for
        self.assertEqual(self.spawned_or_started(), [])

    def test_device_preflight_is_for_local_kvm_and_needs_no_run(self):
        code, _out, err = self.main("preflight", "--backend", "remote-kvm")
        self.assertEqual(code, 2, err)
        code, _out, err = self.main("preflight")
        self.assertEqual(code, 2, err)
        self.assertEqual(self.fake.timeline, [])

    def test_local_preflight_names_a_missing_virtualization_flag_and_is_not_applicable_off_linux(self):
        env = kvm.local_env(LOCK, self.environ)
        for name, expected in (("cpuinfo-vmx.txt", "vmx"), ("cpuinfo-svm.txt", "svm"), ("cpuinfo-no-virtualization.txt", "missing"), ("cpuinfo-arm.txt", "n/a"), ("no-such-file.txt", "n/a")):
            with mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android" / name):
                self.assertEqual(kvm.virtualization(), expected, name)
                if expected == "missing":
                    with self.assertRaises(Stop) as caught:
                        kvm.local_preflight(35, LOCK, self.environ, env, self.root)
                    self.assertEqual(caught.exception.code, 4)
                    self.assertIn("no `vmx`/`svm` flag", caught.exception.message)
                    self.assertIn("this CPU cannot run the emulator", caught.exception.message)
                else:
                    kvm.local_preflight(35, LOCK, self.environ, env, self.root)             # no problem is named: a flag, or a machine whose flags are not read
        with mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android/cpuinfo-no-virtualization.txt"), mock.patch.object(kvm, "SYSTEM", lambda: "Darwin"):
            self.assertEqual(kvm.virtualization(), "n/a")                                   # off Linux the file is not even read
            kvm.local_preflight(35, LOCK, self.environ, env, self.root)


# ---------------------------------------------------------------- fix round 1

class Files(Base):
    """What may land in a file: the tunnel's output goes nowhere, the known-hosts file holds hashed names, the ssh configuration of the user adds no forward."""

    def test_the_tunnels_ssh_output_goes_nowhere(self):
        self.up()
        tunnel = next(e for e in self.fake.timeline if e[0] == "spawn" and e[1][0] == "ssh")
        self.assertIsNone(tunnel[2]["log"])
        self.assertFalse(list((paths_run(self.root, self.run_id) / "device").glob("*.log")))      # no tunnel.log, whatever its mode

    def test_every_ssh_call_hashes_the_known_hosts_it_writes(self):
        self.up()
        calls = [e[1] for e in self.fake.timeline if e[1] and e[1][0] == "ssh"]
        self.assertGreaterEqual(len(calls), 6)
        for argv in calls:
            self.assertIn("HashKnownHosts=yes", argv)
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        lease.save_record(self.root, {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                                      "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"})
        self.main("down", "--run", self.run_id)
        self.fake.timeline.clear()
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}
        vouch_lease(self.root, {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "ip": LEASED_HOST, "ssh_user": "ubuntu"}, {**environ, "DEEP_QA_SSH_KEY": str(key)})
        self.assertEqual(self.main("up", "--run", self.run_id, "--backend", "remote-kvm", "--lease", "lease-one", environ={**environ, "DEEP_QA_SSH_KEY": str(key)})[0], 0)
        for argv in [e[1] for e in self.fake.timeline if e[1] and e[1][0] == "ssh"]:
            self.assertIn("HashKnownHosts=yes", argv)
            self.assertNotIn("-G", argv)                                  # a lease ignores the user's configuration (-F), so it is not read

    def test_a_forward_or_a_local_command_in_the_users_ssh_configuration_is_refused_by_name(self):
        for line, name in (("localforward 8080 elsewhere:80", "LocalForward"), ("remoteforward 9000 elsewhere:9000", "RemoteForward"),
                           ("dynamicforward 1080", "DynamicForward"), ("localcommand echo hi", "LocalCommand"), ("permitlocalcommand yes", "PermitLocalCommand")):
            self.fake.timeline.clear()
            self.fake.ssh_config = "hostname %s\nuser %s\n%s\n" % (HOST, LOGIN, line)
            code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
            self.assertEqual(code, 4, (line, err))
            self.assertIn(name, err)
            self.assertNotIn(HOST, out + err)
            self.assertNotIn(LOGIN, out + err)
            self.assertFalse([e for e in self.fake.timeline if e[0] == "spawn" or "avdmanager" in " ".join(e[1])], line)     # refused before the AVD and the tunnel
            self.assertIsNone(self.device())

    def test_a_proxy_a_default_and_an_off_setting_are_the_users_own_connectivity(self):
        self.fake.ssh_config = ("hostname %s\nproxyjump jump.example.test\nproxycommand none\nlocalforward none\npermitlocalcommand no\nlocalcommand none\n" % HOST)
        self.up()
        self.fake.timeline.clear()
        self.fake.ssh_config = "hostname %s\n" % HOST
        self.main("down", "--run", self.run_id)
        self.up()

    def test_an_ssh_configuration_that_cannot_be_read_stops_the_run(self):
        original = self.fake.runner

        def refuse(argv, **kw):
            if list(argv[:2]) == ["ssh", "-G"]:
                return 255, "", "ssh: could not resolve hostname %s" % HOST
            return original(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", refuse):
            code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertNotIn(HOST, out + err)

    def test_command_only_ssh_calls_clear_every_forward_and_the_tunnel_does_not(self):
        self.up()
        commands = [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and e[1][1] != "-G"]
        self.assertGreaterEqual(len(commands), 4)
        for argv in commands:
            self.assertIn("ClearAllForwardings=yes", argv)
        tunnel = next(e[1] for e in self.fake.timeline if e[0] == "spawn")
        self.assertNotIn("ClearAllForwardings=yes", tunnel)


class GatewayPorts(Base):
    def test_a_reverse_port_that_listens_beyond_loopback_tears_the_tunnel_down(self):
        self.fake.gateway_ports = True
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("GatewayPorts", err)
        self.assertIsNone(self.device())
        self.assertIn(5151, [pid for pid, _sig in self.fake.kills])                      # the tunnel
        self.assertTrue(any("emu kill" in e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"))     # and the emulator on the host
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb" and "reverse" in e[1]])      # no reverse was made
        self.assertNotIn(HOST, out + err)

    def test_a_reverse_port_that_does_not_listen_is_refused_too(self):
        self.fake.no_listener = True
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("not listening", err)

    def test_a_remote_forward_that_comes_up_a_little_after_the_local_one_is_waited_for(self):
        self.fake.listing_after = 3                                                     # ssh opens -L first and asks for the -R forwards afterwards
        before = self.fake.now
        self.up()
        self.assertEqual(self.fake.ss_calls, 4)
        self.assertGreaterEqual(self.fake.now - before, 3 * kvm.LISTEN_POLL_S)
        self.assertLess(self.fake.now - before, kvm.BOOT_TIMEOUT_S)

    def test_a_port_that_never_appears_ends_the_wait_in_about_ten_seconds(self):
        self.fake.no_listener = True
        before = self.fake.now
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("not listening", err)
        self.assertGreaterEqual(self.fake.ss_calls, 10)
        self.assertLess(self.fake.ss_calls, 14)
        self.assertIsNone(self.device())

    def test_a_listener_beyond_loopback_fails_on_first_sight_without_waiting(self):
        self.fake.gateway_ports = True
        self.fake.listing_after = 0
        before = self.fake.now
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("GatewayPorts", err)
        self.assertEqual(self.fake.ss_calls, 1)
        self.assertLess(self.fake.now - before, kvm.BOOT_TIMEOUT_S)                    # no listener poll slept (only the boot poll did)

    def test_a_wide_listener_is_refused_even_while_another_port_has_not_appeared(self):
        listings = iter(["LISTEN 0 128 %s:41001 0.0.0.0:*\n" % LOOP, "LISTEN 0 128 %s:41001 0.0.0.0:*\nLISTEN 0 128 %s:41002 0.0.0.0:*\n" % (LOOP, "0.0.0.0")])
        original = self.fake.runner

        def staged(argv, **kw):
            if argv[0] == "ssh" and argv[-1].endswith("ss -ltn"):
                self.fake.timeline.append(("run", list(argv), kw))
                return 0, "State Recv-Q Send-Q Local Address:Port Peer\n" + next(listings), ""
            return original(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", staged):
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("port 41002 listens beyond", err)

    def test_the_listeners_are_read_once_and_only_when_ports_are_forwarded(self):
        self.up()
        self.assertEqual(len([e for e in self.fake.timeline if e[0] == "run" and e[1][-1].endswith("ss -ltn")]), 1)
        self.main("down", "--run", self.run_id)
        (paths_run(self.root, self.run_id) / "env.json").unlink()
        self.fake.timeline.clear()
        self.up()
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and e[1][-1].endswith("ss -ltn")])


class Cleanup(Base):
    def stopped_the_host(self):
        return any("emu kill" in e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh")

    def test_an_adb_client_of_another_version_stops_before_anything_starts(self):
        for answer in ((0, "Android Debug Bridge version 1.0.41\nVersion 34.0.1-1\n", ""), (127, "", ""), (0, "garbage", "")):
            self.fake.adb_version = answer
            self.fake.timeline.clear()
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
            self.assertEqual(code, 4, (answer, err))
            self.assertIn("--packages platform-tools", err)
            self.assertEqual([e for e in self.fake.timeline if e[0] == "spawn" or (e[0] == "run" and e[1][0] == "ssh")], [])
            self.assertIsNone(self.device())

    def test_a_failed_adb_reverse_after_the_tunnel_cleans_up_both(self):
        self.fake.reverse_code = 1
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("adb reverse", err)
        self.assertIsNone(self.device())
        self.assertIn(5151, [pid for pid, _sig in self.fake.kills])
        self.assertTrue(self.stopped_the_host())

    def test_a_device_that_is_not_online_through_the_tunnel_cleans_up_both(self):
        self.fake.state = "offline"
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        self.assertIn("offline", err)
        self.assertIsNone(self.device())
        self.assertIn(5151, [pid for pid, _sig in self.fake.kills])
        self.assertTrue(self.stopped_the_host())

    def test_a_start_whose_answer_cannot_be_read_still_runs_and_is_stopped_by_name(self):
        self.fake.pid_line = ""
        self.up()
        self.assertIsNone(self.device().emulator_pid)
        self.fake.timeline.clear()
        self.assertEqual(self.main("down", "--run", self.run_id)[0], 0)
        script = next(e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1])
        self.assertIn("pgrep -u", script)
        self.assertIn("-avd deepqa", script)
        self.assertIn("grep -q -E", script)                                        # each process found by name is still checked before it is signalled

    def test_a_failed_up_after_an_unreadable_start_stops_the_emulator_by_name(self):
        self.fake.pid_line = ""
        self.fake.boot_after = 10 ** 6
        code, _out, _err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4)
        self.assertTrue(any("pgrep -u" in e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh"))

    def test_the_remote_stop_reads_the_process_and_its_program_before_the_console_and_before_kill(self):
        self.up()
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id)
        script = next(e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "kill" in e[1][-1])
        self.assertLess(script.index("grep -q -E"), script.index("emu kill"))
        self.assertLess(script.index("emu kill"), script.index("then kill $p"))
        self.assertIn("emulator[A-Za-z0-9_.-]*|qemu-system-", script)                  # the program name, not only the AVD name

    def test_a_host_without_pgrep_is_never_credited_with_a_server_it_cannot_prove_it_started(self):
        self.fake.server = "unknown"
        self.up()
        self.assertFalse(self.device().adb_started)
        start = next(e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "nohup emulator" in e[1][-1])
        self.assertIn("command -v pgrep", start)
        self.assertIn("server=unknown", start)
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id)
        stop = next(e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1])
        self.assertNotIn("kill-server", stop)

    def test_the_server_probe_credits_new_only_on_the_proven_answer_of_pgrep(self):                  # final fix wave C5: a pgrep that fails is not "no adb server"
        import shutil
        import subprocess
        import tempfile
        sh = shutil.which("sh")
        if sh is None:
            self.skipTest("no sh")
        for code, expect in ((0, "server=old"), (1, "server=new"), (2, "server=unknown"), (3, "server=unknown"), (127, "server=unknown"), (139, "server=unknown")):
            with tempfile.TemporaryDirectory() as folder:
                fake = Path(folder) / "pgrep"
                fake.write_text("#!/bin/sh\nexit %d\n" % code)
                fake.chmod(0o755)
                done = subprocess.run([sh, "-c", kvm.SERVER_PROBE], env={"PATH": folder + ":/usr/bin:/bin"}, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.stdout.strip(), expect, (code, done.stderr))
        with tempfile.TemporaryDirectory() as folder:                                              # no pgrep at all
            done = subprocess.run([sh, "-c", "command() { return 1; }; " + kvm.SERVER_PROBE], env={"PATH": folder}, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.stdout.strip(), "server=unknown")

    def test_a_start_that_fails_after_it_started_the_hosts_server_still_stops_that_server(self):
        self.fake.start_code = 255                                                       # the answer is complete, the ssh call still ends badly
        self.fake.server = "new"
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "remote-kvm")
        self.assertEqual(code, 4, err)
        stops = [e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1]]
        self.assertEqual(len(stops), 1)
        self.assertIn("for p in 4242;", stops[0])
        self.assertIn("adb kill-server", stops[0])

    def test_the_hosts_adb_server_is_stopped_only_when_up_started_it(self):
        for server, expect in (("new", True), ("old", False)):
            self.fake.server = server
            self.up()
            self.fake.timeline.clear()
            self.main("down", "--run", self.run_id)
            stop = next(e[1][-1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "ssh" and "emu kill" in e[1][-1])
            self.assertEqual("adb kill-server" in stop, expect, server)
        self.assertFalse([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb"])                # never a local adb call for the host's server


class LocalCleanup(Base):
    BACKEND = "local-kvm"

    def test_a_local_boot_that_never_ends_stops_the_emulator_it_started(self):
        self.fake.boot_after = 10 ** 6
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm")
        self.assertEqual(code, 4, err)
        self.assertIsNone(self.device())
        spawned = next(e for e in self.fake.timeline if e[0] == "spawn")
        self.assertEqual([pid for pid, _s in self.fake.kills], [spawned[2]["pid"]])
        self.assertIn(["adb", "-s", SERIAL, "emu", "kill"], [e[1] for e in self.fake.timeline if e[0] == "run"])

    def test_a_failed_reverse_stops_the_local_emulator_too(self):
        self.fake.reverse_code = 1
        code, _out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm")
        self.assertEqual(code, 4, err)
        self.assertIsNone(self.device())
        self.assertEqual(len(self.fake.kills), 1)

    def test_the_adb_server_is_stopped_only_when_up_started_it(self):
        self.up()
        self.assertTrue(self.device().adb_started)                                       # nothing listened on the adb port before
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id)
        self.assertIn(["adb", "kill-server"], [e[1] for e in self.fake.timeline if e[0] == "run"])
        self.fake.adb_daemon_new = False                                                 # the user's own adb server answered: `adb start-server` printed nothing
        self.up()
        self.assertFalse(self.device().adb_started)
        self.fake.timeline.clear()
        self.main("down", "--run", self.run_id)
        self.assertNotIn(["adb", "kill-server"], [e[1] for e in self.fake.timeline if e[0] == "run"])

    def test_the_local_server_counts_as_started_only_when_adb_says_it_started_a_daemon(self):
        for says, expect in ((True, True), (False, False)):
            self.fake.adb_daemon_new = says
            self.fake.taken = set()                                                      # whatever the port looked like earlier, adb's own answer decides
            self.up()
            self.assertEqual(self.device().adb_started, expect)
            self.fake.timeline.clear()
            self.main("down", "--run", self.run_id)
            self.assertEqual(["adb", "kill-server"] in [e[1] for e in self.fake.timeline if e[0] == "run"], expect)
        self.fake.adb_daemon_new = False
        self.fake.taken = {5037}                                                         # a busy port is not proof of anything either way
        self.up()
        self.assertFalse(self.device().adb_started)

    def test_a_server_started_by_up_is_stopped_when_the_emulator_cannot_even_be_spawned(self):
        with mock.patch.object(kvm, "SPAWN", side_effect=Stop(4, "cannot start")):
            code, _out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm")
        self.assertEqual(code, 4, err)
        runs = [e[1] for e in self.fake.timeline if e[0] == "run"]
        self.assertIn(["adb", "kill-server"], runs)
        self.assertNotIn(["adb", "-s", SERIAL, "emu", "kill"], runs)                    # no pid proves any console to be ours
        self.assertIsNone(self.device())

    def test_the_serial_of_the_record_is_the_one_every_infrastructure_call_uses(self):
        dev = self.plant_device(serial="emulator-5556", emulator_pid=None, ports=[41001])
        self.fake.timeline.clear()
        self.main("status", "--run", self.run_id)
        self.main("down", "--run", self.run_id)
        adb = [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb"]
        self.assertTrue(adb)
        for argv in adb:
            self.assertEqual(argv[1:3], ["-s", "emulator-5556"], argv)
        self.assertEqual(dev.serial, "emulator-5556")

    def test_a_snapshot_reset_uses_the_serial_of_the_record(self):
        self.plant_device(serial="emulator-5556", snapshot=True, ports=[41001])
        self.assertEqual(self.main("reset", "--run", self.run_id, "--snapshot")[0], 0)
        for argv in [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb"]:
            self.assertEqual(argv[1:3], ["-s", "emulator-5556"], argv)
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][0] == "adb" and "reverse" in e[1]])

    def test_the_adb_environment_of_the_user_never_reaches_a_command(self):
        hostile = {"ANDROID_ADB_SERVER_PORT": "5999", "ANDROID_ADB_SERVER_ADDRESS": "192.0.2.9", "ADB_SERVER_SOCKET": "tcp:192.0.2.9:5037", "ANDROID_SERIAL": "R5CT1234567"}
        code, out, err = self.main("up", "--run", self.run_id, "--backend", "local-kvm", environ={**self.environ_local_env(), **hostile})
        self.assertEqual(code, 0, out + err)
        self.main("shell", "--run", self.run_id, "--", "getprop", "x", environ={**self.environ_local_env(), **hostile})
        seen = [env for env in self.fake.envs if env is not None]
        self.assertGreater(len(seen), 5)
        for env in seen:
            for name in hostile:
                self.assertNotIn(name, env)
        self.assertNotIn("ANDROID_SERIAL", kvm.local_env(LOCK, {**self.environ_local_env(), **hostile}))

    def environ_local_env(self):
        return {k: v for k, v in self.environ.items() if k != "DEEP_QA_KVM_SSH"}

    def test_the_path_adb_serves_a_machine_with_no_sdk_at_all(self):
        empty = make_project(self, {})
        environ = {"DEEP_QA_TOOLS_DIR": str(empty), "PATH": "/usr/bin:/bin", "HOME": str(empty)}
        env = kvm.local_env(LOCK, environ)                                                # mobile_env needs no installed SDK, only the pinned layout
        self.assertTrue(env["PATH"].endswith(":/usr/bin:/bin"))
        self.assertFalse(Path(env["ANDROID_HOME"]).exists())
        kvm.check_adb(LOCK, env)                                                          # the fake answers `adb version` with the pinned revision: PATH adb is accepted


def app_model_nodes(root):
    import app_model
    return app_model.load(root)["nodes"]


class Evidence(Base):
    def setUp(self):
        super().setUp()
        self.up()
        self.fake.timeline.clear()

    def guarded_steps(self):
        return [e[1][e[1].index("--") + 1:] for e in self.fake.timeline if e[0] == "run" and "qa_guard.py" in " ".join(e[1])]

    def test_dump_uses_a_name_nobody_can_guess_and_removes_it_afterwards(self):
        names = []
        for _ in range(2):
            self.fake.timeline.clear()
            self.assertEqual(self.main("dump", "--run", self.run_id)[0], 0)
            steps = self.guarded_steps()
            remote = steps[0][-1]
            self.assertRegex(remote, r"^/sdcard/deepqa-window-[0-9a-f]{12}\.xml$")
            self.assertEqual(steps[1][3:5], ["pull", remote])
            self.assertRegex(steps[1][-1], r"/evidence/android/\.ui-dump-[0-9a-f]{12}\.tmp$")          # a new name nothing could be waiting at
            self.assertTrue((paths_run(self.root, self.run_id) / "evidence/android/ui-dump.xml").is_file())
            self.assertFalse(list((paths_run(self.root, self.run_id) / "evidence/android").glob(".*.tmp")))
            names.append(remote)
            removal = [e[1] for e in self.fake.timeline if e[0] == "run" and e[1][:3] == ["adb", "-s", SERIAL] and e[1][3:6] == ["shell", "rm", "-f"]]
            self.assertEqual(removal, [["adb", "-s", SERIAL, "shell", "rm", "-f", remote]])
        self.assertNotEqual(names[0], names[1])

    # ---- `dump --screen`: the hierarchy goes into the app model by a function call

    def test_dump_with_a_screen_feeds_the_app_model_by_a_function_call_and_keeps_the_guarantees(self):
        import app_model
        self.fake.pull_bytes = (FIXTURES / "android/uiautomator-dump.xml").read_bytes()
        calls = []
        real = app_model.import_hierarchy

        def spy(root, text, screen):
            calls.append((root, screen, "alice-demo-user-name" in text))
            return real(root, text, screen)
        with mock.patch.object(app_model, "import_hierarchy", spy):
            code, out, err = self.main("dump", "--run", self.run_id, "--screen", "Login")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out), {"added": 2, "updated": 0, "skipped": 0})          # the counts, not the hierarchy
        self.assertEqual(calls, [(self.root.resolve(), "Login", True)])                      # the text reached the importer, which drops the values
        steps = self.guarded_steps()
        self.assertEqual([a[a.index("--class") + 1] for a in [e[1] for e in self.fake.timeline if e[0] == "run" and "qa_guard.py" in " ".join(e[1])]], ["observe", "observe"])
        remote = steps[0][-1]
        self.assertRegex(remote, r"^/sdcard/deepqa-window-[0-9a-f]{12}\.xml$")
        self.assertRegex(steps[1][-1], r"/evidence/android/\.ui-dump-[0-9a-f]{12}\.tmp$")
        self.assertIn(["adb", "-s", SERIAL, "shell", "rm", "-f", remote], [e[1] for e in self.fake.timeline if e[0] == "run"])   # the device file is removed
        self.assertFalse([e for e in self.fake.timeline if "app_model" in " ".join(map(str, e[1]))])                  # no shell-out to app_model.py
        nodes = app_model.load(self.root)["nodes"]
        self.assertEqual(sorted(nodes), ["android:/Login", "android:/Login#form"])
        stored = (self.root / ".deep-qa/app-model.json").read_text()
        for value in ("alice-demo-user-name", "Pw-demo-ZZ-4471-secret", "Welcome back", "Sign in"):
            self.assertNotIn(value, stored + out + err)

    # ---- a dump holds what was typed on the screen: masked by value before it lands, and not kept after an import

    TYPED = ("alice-demo-user-name", "Pw-demo-ZZ-4471-secret")

    def with_role(self):
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(SCOPE.replace("roles: []", "roles:\n  - name: alice\n    username: ${DEEP_QA_ALICE_USER}\n    password: ${DEEP_QA_ALICE_PASSWORD}"))
        patch = mock.patch.dict(os.environ, {"DEEP_QA_ALICE_USER": self.TYPED[0], "DEEP_QA_ALICE_PASSWORD": self.TYPED[1]})
        patch.start()
        self.addCleanup(patch.stop)
        self.fake.pull_bytes = (FIXTURES / "android/uiautomator-dump.xml").read_bytes()
        self.assertTrue(all(value.encode() in self.fake.pull_bytes for value in self.TYPED))
        return paths_run(self.root, self.run_id) / "evidence/android"

    def test_a_dump_is_masked_by_the_scope_values_before_it_gets_its_name(self):
        folder = self.with_role()
        at_adoption = []
        real = device._adopt

        def spy(temp, final):
            at_adoption.append(Path(temp).read_bytes())
            return real(temp, final)
        with mock.patch.object(device, "_adopt", spy):
            code, out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(at_adoption), 1)
        for value in self.TYPED:
            self.assertNotIn(value.encode(), at_adoption[0])                                  # masked on the temporary name already
            self.assertNotIn(value, out + err)
            self.assertNotIn(value.encode(), (folder / "ui-dump.xml").read_bytes())
        self.assertIn("com.example.shop:id/username", (folder / "ui-dump.xml").read_text())      # only the values went, the structure stays
        self.assertEqual(list(folder.glob(".*.tmp")), [])

    def test_dump_with_a_screen_leaves_no_raw_file_after_a_successful_import(self):
        folder = self.with_role()
        code, out, err = self.main("dump", "--run", self.run_id, "--screen", "Login")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"added": 2, "updated": 0, "skipped": 0})
        self.assertFalse((folder / "ui-dump.xml").exists())
        self.assertEqual(list(folder.glob("*")) + list(folder.glob(".*")), [])
        remote = self.guarded_steps()[0][-1]
        self.assertIn(["adb", "-s", SERIAL, "shell", "rm", "-f", remote], [e[1] for e in self.fake.timeline if e[0] == "run"])
        self.assertIn("android:/Login", app_model_nodes(self.root))

    def test_a_failed_import_removes_the_device_file_and_leaves_only_a_masked_local_dump(self):
        folder = self.with_role()
        self.fake.pull_bytes = b'<manifest package="com.example.shop"><node text="Pw-demo-ZZ-4471-secret"/></manifest>'      # XML the model refuses: not a hierarchy
        code, out, err = self.main("dump", "--run", self.run_id, "--screen", "Login")
        self.assertEqual(code, 5, err)
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])
        kept = (folder / "ui-dump.xml").read_bytes()
        self.assertNotIn(self.TYPED[1].encode(), kept)
        self.assertIn(b"manifest", kept)

    ESCAPED = ('P&ss"w', "<a>b'c", "Pässwörd-ü-42")

    def with_escaped_roles(self):
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(SCOPE.replace("roles: []", "roles:\n  - name: alice\n    password: ${DEEP_QA_ALICE_PASSWORD}\n    token: ${DEEP_QA_ALICE_TOKEN}\n"
                                       "  - name: bob\n    password: ${DEEP_QA_BOB_PASSWORD}"))      # credential fields: a plain user name is no longer hidden by value
        patch = mock.patch.dict(os.environ, {"DEEP_QA_ALICE_PASSWORD": self.ESCAPED[0], "DEEP_QA_ALICE_TOKEN": self.ESCAPED[1], "DEEP_QA_BOB_PASSWORD": self.ESCAPED[2]})
        patch.start()
        self.addCleanup(patch.stop)
        node = ('<node index="0" text="%s" resource-id="com.example.shop:id/user" class="android.widget.EditText" content-desc="%s" password="false" bounds="[0,0][1,1]"/>')
        import xml.sax.saxutils as saxutils
        attr = lambda v: saxutils.escape(v, {'"': "&quot;"})        # what uiautomator writes into a double-quoted attribute
        self.fake.pull_bytes = ('<?xml version=\'1.0\' encoding=\'UTF-8\' standalone=\'yes\' ?><hierarchy rotation="0">' + node % (attr(self.ESCAPED[0]), attr(self.ESCAPED[1]))
                                + "<node class=\"android.widget.TextView\" resource-id=\"com.example.shop:id/note\">%s then %s</node>" % (saxutils.escape(self.ESCAPED[1]), self.ESCAPED[2])
                                + node % (attr(self.ESCAPED[2]), "plain") + "</hierarchy>").encode("utf-8")
        return paths_run(self.root, self.run_id) / "evidence/android"

    def assert_no_spelling(self, data, label):
        import xml.sax.saxutils as saxutils
        spellings = set()
        for value in self.ESCAPED:
            spellings |= {value, saxutils.escape(value), saxutils.quoteattr(value)[1:-1], saxutils.escape(value, {'"': "&quot;", "'": "&#39;"}),
                          saxutils.escape(value, {"'": "&apos;"})}
        for spelling in spellings:
            self.assertNotIn(spelling.encode("utf-8") if isinstance(data, bytes) else spelling, data, "%s: %r" % (label, spelling))

    def test_values_with_xml_special_characters_or_non_ascii_letters_are_masked_in_the_kept_dump_and_in_the_output(self):
        folder = self.with_escaped_roles()
        self.assertIn(b"P&amp;ss&quot;w", self.fake.pull_bytes)                                   # the dump spells the first value escaped
        code, out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        kept = (folder / "ui-dump.xml").read_bytes()
        self.assert_no_spelling(kept, "the kept file")
        self.assert_no_spelling(out + err, "the output")
        self.assertIn(b"com.example.shop:id/user", kept)
        self.assertIn(b"***", kept)
        import xml.etree.ElementTree as ET
        ET.fromstring(kept.decode("utf-8").split("?>", 1)[1])                                     # still well-formed XML after the rewrite
        self.assertEqual(list(folder.glob(".*")), [])

    def test_a_failed_import_keeps_a_dump_with_no_escaped_value_in_it(self):
        folder = self.with_escaped_roles()
        self.fake.pull_bytes = self.fake.pull_bytes.replace(b"<hierarchy", b"<manifest").replace(b"</hierarchy>", b"</manifest>")      # parses, but is no hierarchy
        code, out, err = self.main("dump", "--run", self.run_id, "--screen", "Login")
        self.assertEqual(code, 5, err)
        self.assert_no_spelling((folder / "ui-dump.xml").read_bytes(), "the kept file")
        self.assert_no_spelling((out + err).encode("utf-8"), "the output")

    def test_a_dump_that_cannot_be_parsed_leaves_no_file_and_the_device_file_goes(self):
        folder = self.with_role()
        for bad in (b"<hierarchy><node text='Pw-demo-ZZ-4471-secret'", b'<!DOCTYPE a [<!ENTITY x "y">]><hierarchy/>', b"", b"not xml at all Pw-demo-ZZ-4471-secret"):
            self.fake.timeline.clear()
            self.fake.pull_bytes = bad
            code, out, err = self.main("dump", "--run", self.run_id)
            self.assertEqual(code, 4, (bad, err))
            self.assertIn("could not be masked", err)
            self.assertEqual(sorted(p.name for p in folder.glob("*")) + sorted(p.name for p in folder.glob(".*")), [], bad)
            self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])
            self.assertNotIn("Pw-demo-ZZ-4471-secret", out + err)

    def test_a_skipped_outcome_is_a_refusal_too(self):
        folder = self.with_role()
        for outcome in ("skipped", "failed", "removed"):
            with mock.patch.object(device.secrets_scrub, "scrub_file", return_value=(outcome, "")):
                code, _out, err = self.main("dump", "--run", self.run_id)
            self.assertEqual(code, 4, (outcome, err))
            self.assertFalse((folder / "ui-dump.xml").exists(), outcome)
        victim = make_project(self, {"victim.xml": "<hierarchy/>"}) / "victim.xml"             # the pull left a link where the file should be: skipped by the scrub, refused here
        self.fake.make_pull = False

        def plant(argv):
            if "pull" in argv:
                Path(argv[-1]).symlink_to(victim)
        self.fake.on_guard = plant
        code, _out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertEqual(victim.read_text(), "<hierarchy/>")
        self.assertFalse((folder / "ui-dump.xml").exists())
        self.assertEqual(sorted(p.name for p in folder.glob(".*")), [])

    def test_a_dump_that_cannot_be_masked_is_not_kept(self):
        folder = self.with_role()
        with mock.patch.object(device.secrets_scrub, "scrub_file", return_value=("removed", "could not be rewritten")):
            code, _out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("could not be masked", err)
        self.assertFalse((folder / "ui-dump.xml").exists())
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])

    def test_dump_with_a_screen_judges_the_name_before_it_touches_the_device(self):
        for screen in ("", "../x", "a b", "1x", "Login#form"):
            self.fake.timeline.clear()
            self.assertEqual(self.main("dump", "--run", self.run_id, "--screen", screen)[0], 2, screen)
            self.assertEqual([e for e in self.fake.timeline if e[0] == "run"], [], screen)

    def test_a_hierarchy_the_model_refuses_is_exit_five_and_the_device_file_is_still_removed(self):
        self.fake.pull_bytes = b'<manifest package="com.example.shop"/>'
        code, out, err = self.main("dump", "--run", self.run_id, "--screen", "Login")
        self.assertEqual(code, 5, err)
        self.assertNotIn("Traceback", err)
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])
        self.assertFalse((self.root / ".deep-qa/app-model.json").exists())
        self.fake.pull_bytes = b"<hierarchy/>"
        (self.root / ".deep-qa/app-model.json").write_text("{not json")
        self.assertEqual(self.main("dump", "--run", self.run_id, "--screen", "Login")[0], 5)       # a damaged model is a bad state, not a usage error

    def test_a_failed_step_still_removes_the_device_file(self):
        self.fake.guard_answer = (125, "", "{}")
        self.assertEqual(self.main("dump", "--run", self.run_id)[0], 125)
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])

    def test_screenshot_removes_its_device_file_too(self):
        out = paths_run(self.root, self.run_id) / "evidence/android/home.png"
        self.assertEqual(self.main("screenshot", "--run", self.run_id, "--out", str(out))[0], 0)
        remote = self.guarded_steps()[0][-1]
        self.assertRegex(remote, r"^/sdcard/deepqa-screen-[0-9a-f]{12}\.png$")
        self.assertIn(["adb", "-s", SERIAL, "shell", "rm", "-f", remote], [e[1] for e in self.fake.timeline if e[0] == "run"])

    def test_a_link_at_the_local_name_is_replaced_and_never_written_through(self):
        folder = paths_run(self.root, self.run_id) / "evidence/android"
        folder.mkdir(parents=True, exist_ok=True)
        victim = make_project(self, {"victim.txt": "keep"}) / "victim.txt"
        link = folder / "ui-dump.xml"
        link.symlink_to(victim)
        code, out, _err = self.main("dump", "--run", self.run_id)
        self.assertEqual((code, out), (0, "<hierarchy/>"))
        self.assertEqual(victim.read_text(), "keep")
        self.assertFalse(link.is_symlink())                                              # the rename replaced the link itself
        shot = folder / "home.png"
        shot.symlink_to(victim)                                                          # a link at --out is refused by the path check already
        self.assertEqual(self.main("screenshot", "--run", self.run_id, "--out", str(shot))[0], 2)

    def test_a_link_planted_while_adb_pulls_is_replaced_too(self):
        folder = paths_run(self.root, self.run_id) / "evidence/android"
        folder.mkdir(parents=True, exist_ok=True)
        secret = make_project(self, {"secret.txt": "SECRET-OUTSIDE"}) / "secret.txt"

        def plant(argv):
            if "pull" in argv:
                link = folder / "ui-dump.xml"
                if not link.is_symlink():
                    link.symlink_to(secret)
        self.fake.on_guard = plant
        code, out, _err = self.main("dump", "--run", self.run_id)
        self.assertEqual((code, out), (0, "<hierarchy/>"))
        self.assertNotIn("SECRET-OUTSIDE", out)
        self.assertEqual(secret.read_text(), "SECRET-OUTSIDE")

    def test_a_pull_that_leaves_nothing_and_a_read_that_fails_are_not_success(self):
        self.fake.make_pull = False
        code, _out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("not dumped", err)
        out = paths_run(self.root, self.run_id) / "evidence/android/home.png"
        self.assertEqual(self.main("screenshot", "--run", self.run_id, "--out", str(out))[0], 4)
        self.assertFalse(out.exists())
        self.assertTrue([e for e in self.fake.timeline if e[0] == "run" and e[1][3:6] == ["shell", "rm", "-f"]])       # the device file is removed anyway
        self.fake.make_pull = True
        with mock.patch.object(device, "_read_plain", return_value=None):
            code, _out, err = self.main("dump", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("could not be read", err)

    def test_screenshot_is_pulled_to_a_temporary_name_and_renamed(self):
        out = paths_run(self.root, self.run_id) / "evidence/android/home.png"
        self.assertEqual(self.main("screenshot", "--run", self.run_id, "--out", str(out))[0], 0)
        pull = self.guarded_steps()[1]
        self.assertRegex(pull[-1], r"/evidence/android/\.screen-[0-9a-f]{12}\.tmp$")
        self.assertTrue(out.is_file())
        self.assertEqual(list(out.parent.glob(".*.tmp")), [])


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

    def test_a_platform_tools_only_install_is_the_pinned_adb_and_enough_for_the_remote_backends(self):
        env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        entry = LOCK["tools"]["android-sdk"]
        directory = provision.install_dir("android-sdk", LOCK, env)
        directory.mkdir(parents=True)
        provision._write_marker(directory, "android-sdk", entry, licences="android-sdk-license", licence_sha256=entry["licence_sha256"], packages="")
        tools_folder = provision.sdk_package_dir("android-sdk", "platform-tools", LOCK, env)
        tools_folder.mkdir(parents=True)
        (tools_folder / "source.properties").write_text("Pkg.Revision=%s\n" % kvm.pinned_adb_revision(LOCK))
        result = self.checks(installed=("maestro", "temurin-jdk"), environ={"DEEP_QA_KVM_SSH": ENV_HOST})            # no `adb` on PATH either
        self.assertEqual(result["checks"]["adb"]["status"], "ok")
        self.assertIn("platform-tools only", result["checks"]["adb"]["detail"])
        self.assertEqual(result["checks"]["android_sdk"]["status"], "missing")
        self.assertEqual(result["capabilities"]["android"]["backends"], ["remote-kvm"])                             # no emulator here, so not local-kvm
        (tools_folder / "source.properties").write_text("Pkg.Revision=1.0.0\n")                                      # another revision is not the pin
        self.assertEqual(self.checks(installed=("maestro", "temurin-jdk"))["checks"]["adb"]["status"], "missing")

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
        for needle in ("DEEP_QA_KVM_SSH", "kvm", "Python 3.12", "xcb", "prepared by hand", "adb reverse", "no local adb server", "--packages platform-tools",
                       "GatewayPorts", "LocalForward", "ProxyJump", "hashed", "ClearAllForwardings", "iproute2", "procps", "pgrep", "ControlMaster", "ControlPersist"):
            self.assertIn(needle, reference)
        text = " ".join((PLUGIN / "skills/mobile-qa/references/android-emulator.md").read_text(encoding="utf-8").split())
        for needle in ("UNVERIFIED", "avdmanager", "-accel on", "adb reverse", "10.0.2.2", "exit 5", "ss -ltn", "ssh -G", "adb_started"):
            self.assertIn(needle, text)

    def test_no_loopback_address_with_a_port_is_written_in_the_scripts(self):
        pattern = re.compile(r"(?:127\.0\.0\.1|localhost):\d")
        for script in sorted((PLUGIN / "skills/mobile-qa/scripts").glob("*.py")):
            self.assertIsNone(pattern.search(script.read_text(encoding="utf-8")), script.name)


if __name__ == "__main__":
    unittest.main()
