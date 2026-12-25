"""Plan 4 task 15: the iOS simulator over ssh (`macssh.py`, `device.py up --backend mac-ssh`), the simulator build, Maestro on the Mac, static iOS and the darwin pins.

No test rents or reaches a Mac, runs ssh, xcodebuild, simctl or Maestro, or downloads anything: every process seam (`kvm.RUNNER`, `kvm.SPAWN`, `build_app.PIPE`, `build_app.FETCH`,
`maestro_cmd.RUN`) is a fake whose answers follow the fixtures of `tests/fixtures/ios` and ruling 3 of the task (a Mac of 2026-12-12: zsh is the login shell, Xcode 26.1.1, iOS runtimes
26.0 to 26.2). The demo Mac is `tester@mac.example.test`, the leased one `203.0.113.9` with the login `builder`; neither may be printed, written to a file of the run or put in the ledger.
The commands of the wrappers go through the real gate of the guard (plan 3 ruling J1), not through a fake judge.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import app_model
import build_app
import remote
import common
import devstate
import device
import doctor
import kvm
import lease
import macssh
import maestro_cmd
import mobile_results
import mobsec_cmd
import provision
import qa_guard
import secrets_scrub
import state
import tools
from cmdkit import Stop
from hopmachine import ADDRESS as DOCKER_ADDRESS, LOGIN as DOCKER_LOGIN, DockerHost, HOP_FIXTURES, vouch_lease
from scope import draft_text

BUNDLE = "com.example.shop"
OTHER = "com.example.other"
MAC = "tester@mac.example.test"
LEASED = "203.0.113.9"
LEASE_LOGIN = "builder"
LOCK = provision.load_lock()
FIXTURES_IOS = FIXTURES / "ios"
DEVICES_TEXT = (FIXTURES_IOS / "simctl-devices.json").read_text(encoding="utf-8")
SHOWSDKS_TEXT = (FIXTURES_IOS / "xcodebuild-showsdks.txt").read_text(encoding="utf-8")
CHOSEN = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"          # iPhone 17 Pro of iOS 26.2: the newest runtime, an iPhone, shut down, not the booted "iPhone 17"
BOOTED = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
USER_VALUE = "alice-demo-user-name"
SECRET_VALUE = "Pw-demo-ZZ-4471-secret"
ROLE_ENV = {"DEEP_QA_ALICE_USER": USER_VALUE, "DEEP_QA_ALICE_PASSWORD": SECRET_VALUE}
PORTS = {"web": {"3000": 41001}, "api": {"8080": 41002}}
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "ios", "path": "apps/mobile", "ids": {"ios": BUNDLE}}]}).replace(
    "roles: []", "roles:\n  - name: alice\n    username: ${DEEP_QA_ALICE_USER}\n    password: ${DEEP_QA_ALICE_PASSWORD}") + (
    "  - id: shop-staging\n    kind: host\n    match: shop.example.test\n    env: staging\n    classes: [observe, mutate]\n")
SURFACES = {"surfaces": [{"surface": "ios", "framework": "expo", "path": ".", "ids": {"ios": BUNDLE}}]}


def make_ipa(bundle=BUNDLE, app="Shop.app", binary=True, extra=()):
    """The bytes of an `.ipa`: `Payload/<App>.app/Info.plist` (a binary plist, as Xcode writes it) and a binary."""
    import plistlib
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Payload/%s/Info.plist" % app, plistlib.dumps({"CFBundleIdentifier": bundle, "CFBundleName": "Shop"}, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML))
        archive.writestr("Payload/%s/Shop" % app, b"\xcf\xfa\xed\xfe")
        for name in extra:
            archive.writestr(name, b"x")
    return buffer.getvalue()


def make_tar(files, extra=None):
    """A tar of `files` (name -> bytes); `extra` adds raw members (`tarfile.TarInfo`, data)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
        for info, data in (extra or []):
            bundle.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def unwrap(remote):
    """The words of a remote command `/bin/sh -c '<line>'`, as `/bin/sh` reads the line; `None` for any other form."""
    try:
        outer = shlex.split(remote)
        if outer[:2] != ["/bin/sh", "-c"] or len(outer) != 3:
            return None
        return shlex.split(outer[2])
    except ValueError:
        return None


LOCKFILE_NAMES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")


def unwrap_step_words(script):
    """The words of the build command of a step script of the fake Mac (the part after `env -i HOME=... PATH=... NAME=VALUE ...`), from `xcodebuild` on."""
    line = [part for part in script.splitlines() if "env -i" in part][0]
    words = shlex.split(line)
    return words[words.index("xcodebuild"):words.index(">")]                 # the redirections of the log follow the command


class Mac:
    """Every seam of the Mac in one place, recording what happened in one ordered `timeline`; `proc` is a stand-in for `/proc`."""

    def __init__(self, test: unittest.TestCase, devices_text: str = DEVICES_TEXT) -> None:
        self.test = test
        self.timeline = []
        self.devices_text = devices_text
        self.booted = set()
        self.codes = {}                          # a marker in a remote line -> its exit code
        self.unreachable = False                 # True: every ssh call fails with 255
        self.listening = set()
        self.gateway = False
        self.no_listener = False
        self.proc = make_project(test, {})
        self.alive = set()
        self.pids = iter(range(7171, 7200))
        self.now = 1000.0
        self.plutil = BUNDLE
        self.sdks = SHOWSDKS_TEXT
        self.apps = ["Shop.app"]
        self.listing = ["Shop.xcodeproj", "Shop.xcworkspace", "Pods.xcworkspace"]
        self.ipa = make_ipa()
        self.sha = None                          # what the Mac says the .ipa's checksum is (None: the right one)
        self.podfile = False
        self.no_manager = False
        self.package_json = "{}"                             # what `git show HEAD:./package.json` answers
        self.lock_folder = None                  # the folder (relative to the repository) that holds those lockfiles; None: whichever folder is asked
        self.committed_locks = {"package-lock.json": "{}"}   # the lockfiles the commit that is built holds: file name -> text (the git of this fake answers `cat-file` and `show` for them)
        self.facts = "xcode=1\nnode=1\npod=1\nflutter=0\nfree_kb=%d\n" % (50 * 1024 ** 2)
        self.step_codes = {}                     # a marker in a step script -> its exit code
        self.step_tail = ""
        self.guard_answer = (0, "", "")
        self.maestro_tar = None                  # what the Mac's run folder holds when it is fetched (a tar)
        self.png = b"\x89PNG demo"
        self.fetch_code = 0
        self.stdin_of = []                       # every text that went to a remote command's standard input
        self.removed = []
        self.guarded = []                        # every command line that went through the guard

    # ---- the seams
    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, dict(kw)))
        if "qa_guard.py" in " ".join(argv[:3]):
            self.guarded.append(argv)
            return self.guard_answer
        if argv[:2] == ["ssh", "-G"]:
            return 0, "", ""
        if argv[0] == "ssh":
            return self.ssh(argv, kw.get("input"))
        if argv[0] == "git":
            spec = argv[-1]
            name = spec.rsplit("/", 1)[-1]
            held = name in self.committed_locks and self.lock_folder in (None, posixpath.dirname(spec.split("HEAD:./", 1)[-1]) or ".")
            if "cat-file" in argv and name in LOCKFILE_NAMES:
                return (0, "", "") if held else (128, "", "fatal: path does not exist")
            if "show" in argv and name in LOCKFILE_NAMES:
                return (0, self.committed_locks[name], "") if held else (128, "", "fatal: path does not exist")
            if "show" in argv and name == "package.json":
                return 0, self.package_json, ""
            return 0, "", ""
        return 0, "", ""

    def ssh(self, argv, stdin):
        if self.unreachable:                                             # a Mac that does not answer any ssh call at all (ssh says 255)
            return 255, "", "ssh: connect to host %s port 22: Operation timed out" % LEASED
        remote = argv[-1]
        if stdin is not None:
            self.stdin_of.append(stdin)
        if remote == "/bin/bash -s":
            return self.script(stdin or "")
        words = unwrap(remote)
        if words is None:
            return 0, "", ""
        for marker, code in self.codes.items():
            if marker in " ".join(words):
                return code, "", "ssh: connect to host %s port 22: Connection refused (%s)" % (LEASED, LEASE_LOGIN)
        line = " ".join(words)
        if words[:2] == ["xcrun", "simctl"]:
            return self.simctl(words[2:])
        if words[:1] == ["netstat"]:
            address = "*" if self.gateway else "127.0.0.1"
            lines = "".join("tcp4       0      0  %s.%d         *.*                    LISTEN\n" % (address, port) for port in sorted(self.listening)) if not self.no_listener else ""
            return 0, "Active Internet connections (including servers)\nProto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n" + lines, ""
        if words[:2] == ["xcodebuild", "-showsdks"]:
            return 0, self.sdks, ""
        if words[:1] == ["plutil"]:
            return 0, self.plutil + "\n", ""
        if "rm" in words[:1] or line.startswith("umask"):
            self.removed.append(line)
        return 0, "", ""

    def simctl(self, args):
        if args[:3] == ["list", "devices", "available"]:
            data = json.loads(self.devices_text)
            for devices in data["devices"].values():
                for item in devices:
                    if item["udid"] in self.booted:
                        item["state"] = "Booted"
            return 0, json.dumps(data), ""
        if args[0] == "boot":
            self.booted.add(args[1])
        if args[0] == "shutdown":
            self.booted.discard(args[1])
        return 0, "", ""

    def script(self, text):
        for marker, code in self.codes.items():
            if marker in text:
                return code, "", ""
        if text.startswith('test -x '):                                  # is the pinned package manager on the Mac
            return (1 if self.no_manager else 0), "", ""
        if text.startswith('test -f "$HOME"/'):
            return (0 if self.podfile else 1), "", ""
        if "xcodebuild -version" in text:
            return 0, self.facts, ""
        if "plutil -extract" in text:
            return 0, self.plutil + "\n", ""
        if "ls -1" in text:
            return 0, "".join(name + "\n" for name in self.listing), ""
        if "for f in *.app" in text:
            return 0, "".join(name + "\n" for name in self.apps), ""
        if "shasum -a 256" in text:
            return 0, "%s  %s\n" % (self.sha or hashlib.sha256(self.ipa).hexdigest(), build_app.IPA_FILE), ""
        if "flutter --suppress-analytics" in text:
            return 0, json.dumps({"frameworkVersion": "3.99.0"}) + "\n", ""
        if text.startswith("D=\"$HOME\"/deepqa-build"):                # a build step
            for marker, code in self.step_codes.items():
                if marker in text:
                    return code, self.step_tail, ""
            return 0, "", ""
        if "rm -rf" in text:
            self.removed.append(text)
        return 0, "", ""

    def spawn(self, argv, *, env=None, log=None):
        argv = [str(w) for w in argv]
        pid = next(self.pids)
        self.timeline.append(("spawn", argv, {"pid": pid, "log": log}))
        folder = self.proc / str(pid)
        folder.mkdir()
        (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in argv) + b"\0")
        self.alive.add(pid)
        if argv[0] == "ssh":
            self.listening = {int(argv[i + 1].split(":")[1]) for i, word in enumerate(argv) if word == "-R"}
        return pid

    def kill(self, pid, sig):
        self.timeline.append(("kill", pid, sig))
        self.alive.discard(pid)
        folder = self.proc / str(pid)
        if folder.is_dir():
            (folder / "cmdline").unlink()
            folder.rmdir()
        self.listening = set()

    def port_free(self, port):
        return True

    def sleep(self, seconds):
        self.now += seconds

    def clock(self):
        return self.now

    def pipe(self, producer, consumer, env, cwd, timeout):
        self.timeline.append(("pipe", [str(w) for w in producer], [str(w) for w in consumer]))
        return 0, ""

    def fetch(self, argv, dest, env, timeout):
        argv = [str(w) for w in argv]
        self.timeline.append(("fetch", argv))
        if self.fetch_code:
            return self.fetch_code
        words = unwrap(argv[-1]) or []
        if words[:1] == ["head"] and words[-1].endswith(build_app.IPA_FILE):
            data = self.ipa
        elif words[:1] == ["head"]:
            data = self.png
        elif words[:2] == ["tar", "-c"]:
            data = self.maestro_tar if self.maestro_tar is not None else make_tar({})
        else:
            data = b""
        Path(dest).write_bytes(data)
        return 0

    # ---- reading the timeline
    def runs(self):
        return [e[1] for e in self.timeline if e[0] == "run"]

    def remotes(self):
        """The remote command word lists of every ssh call that ran as `/bin/sh -c`, in order; a call through the guard is read from what follows its `--`."""
        found = []
        for argv in self.runs():
            if "qa_guard.py" in " ".join(argv[:3]):
                argv = argv[argv.index("--") + 1:]
            if argv[0] == "ssh":
                words = unwrap(argv[-1])
                if words is not None:
                    found.append(words)
        return found

    def simctl_calls(self):
        return [words[2:] for words in self.remotes() if words[:2] == ["xcrun", "simctl"]]


class Base(unittest.TestCase):
    ENV_HOST = MAC
    MAC_CLASS = Mac
    EXTRA_ENVIRON = {}

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, ".deep-qa/cache/surfaces.json": json.dumps(SURFACES), "flows/login.yaml": "# a flow\n"})
        self.run_id = state.new_run(self.root, "standard")
        self.run_dir = common.paths.run_dir(self.root, self.run_id)
        self.tools_dir = make_project(self, {})
        self.home = make_project(self, {})
        self.mac = self.MAC_CLASS(self)
        self.write_ports(PORTS)
        self.environ = {"DEEP_QA_MAC_SSH": self.ENV_HOST, "DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""), "HOME": str(self.home),
                        "TMPDIR": str(self.home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "SCW_SECRET_KEY": "scw-demo-secret-value", **ROLE_ENV, **self.EXTRA_ENVIRON}
        patchers = [mock.patch.object(kvm, "RUNNER", self.mac.runner), mock.patch.object(build_app, "RUNNER", self.mac.runner),
                    mock.patch.object(kvm, "SPAWN", self.mac.spawn), mock.patch.object(kvm, "KILL", self.mac.kill), mock.patch.object(kvm, "PORT_FREE", self.mac.port_free),
                    mock.patch.object(kvm, "SLEEP", self.mac.sleep), mock.patch.object(kvm, "CLOCK", self.mac.clock), mock.patch.object(kvm, "PROC_ROOT", self.mac.proc),
                    mock.patch.object(build_app, "PIPE", self.mac.pipe), mock.patch.object(build_app, "FETCH", self.mac.fetch),
                    mock.patch.object(build_app, "CLOCK", self.mac.clock),
                    mock.patch.object(common, "subprocess", LedgerAppendInProcess()), mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_ports(self, services):
        import sandbox
        common.write_json_atomic(self.run_dir / "env.json", {"schema": sandbox.ENV_SCHEMA, "project": "demo", "compose_files": [], "services": services, "seeds": []})

    def call(self, module, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if environ is not None:
                with mock.patch.dict(os.environ, environ, clear=True):
                    code = module.main(["--root", str(self.root), *args])
            else:
                code = module.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def up(self, *extra, expect=0, environ=None):
        code, out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", *extra, environ=environ)
        self.assertEqual(code, expect, out + err)
        return out, err

    def device(self):
        return devstate.load(self.root, self.run_id)

    def plant_device(self, **over):
        found = dict(backend="mac-ssh", serial=None, api=26, adb_server=None, app=BUNDLE, ssh="DEEP_QA_MAC_SSH", lease=None, tunnels=[], emulator_pid=None, udid=CHOSEN, ports=[],
                     snapshot=False, adb_started=False)
        found.update(over)
        dev = devstate.Device(**found)
        devstate.save(self.root, self.run_id, dev)
        return dev

    def everything_written(self):
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)


# ---------------------------------------------------------------- the remote forms

class RemoteForms(unittest.TestCase):
    """Ruling 2: the Mac's login shell is zsh, where an unquoted `$VAR` is not split into words. Nothing relies on word splitting."""

    HARD = ["printf", "%s|", "a b", "$HOME", "=ls", "*", "it's", "x;y", "~", "a\tb", "", "$(id)", "`id`", "\\", '"q"', "{a,b}", "!x", "#c"]

    def test_a_command_is_one_quoted_sh_c_word(self):
        self.assertEqual(macssh.sh_command(["xcrun", "simctl", "list", "devices", "available", "-j"]), "/bin/sh -c 'xcrun simctl list devices available -j'")
        for argv in (self.HARD, ["echo", "plain"], ["xcrun", "simctl", "launch", CHOSEN, BUNDLE]):
            remote = macssh.sh_command(argv)
            outer = shlex.split(remote)
            self.assertEqual(len(outer), 3, remote)                          # the login shell sees /bin/sh, -c and one string, and nothing of its own to expand
            self.assertEqual(outer[:2], ["/bin/sh", "-c"])
            self.assertEqual(shlex.split(outer[2]), argv)                     # and /bin/sh gets back exactly the words

    def test_a_script_of_several_lines_goes_on_stdin_as_bash_s(self):
        self.assertEqual(macssh.script_command(), "/bin/bash -s")
        self.assertEqual(macssh.BASH_STDIN, "/bin/bash -s")
        calls = []

        def runner(argv, *, env=None, cwd=None, timeout=None, **kw):
            calls.append((list(argv), kw))
            return 0, "out", ""
        host = kvm.Host("DEEP_QA_MAC_SSH", None, ["-o", "BatchMode=yes"], MAC)
        with mock.patch.object(kvm, "RUNNER", runner):
            self.assertEqual(macssh.remote_script(host, "set -e\nX='a b'\nfor w in $X; do echo $w; done\n", {"PATH": "/usr/bin"}), (0, "out"))
        argv, kw = calls[0]
        self.assertEqual(argv[-1], "/bin/bash -s")                            # the text is not part of the command line
        self.assertEqual(kw["input"], "set -e\nX='a b'\nfor w in $X; do echo $w; done\n")
        self.assertNotIn("echo $w", " ".join(argv))
        self.assertEqual(argv[argv.index("--") + 1], MAC)                     # the target only after `--`

    def test_the_form_survives_a_real_shell_with_the_hostile_words(self):
        expected = "a b|$HOME|=ls|*|it's|x;y|~|a\tb||$(id)|`id`|\\|\"q\"|{a,b}|!x|#c|"
        shells = [name for name in ("bash", "zsh") if shutil.which(name)]
        self.assertTrue(shells)
        for shell in shells:
            with self.subTest(shell):
                done = subprocess.run([shell, "-c", macssh.sh_command(self.HARD)], capture_output=True, text=True, timeout=30, cwd="/")
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, expected, ""))

    def test_the_forms_refuse_what_cannot_be_one_line(self):
        for bad in (["echo", "a\nb"], ["echo", "a\x00b"], []):
            with self.assertRaises(ValueError):
                macssh.sh_line(bad)

    def test_the_login_is_never_on_a_command_line_a_path_is_relative_to_the_home(self):
        self.assertNotIn("/" + "Users" + "/", macssh.sh_command(["xcrun", "simctl", "install", CHOSEN, macssh.FOLDER % "20261203-120000-abcd" + "/Shop.app"]))


class Sudo(unittest.TestCase):
    PASSWORD = "Sudo-demo-pw-3319"

    def run_sudo(self, environ):
        calls = []

        def runner(argv, *, env=None, cwd=None, timeout=None, **kw):
            calls.append((list(argv), dict(env or {}), kw))
            return 0, "done", ""
        host = kvm.Host("DEEP_QA_MAC_SSH", None, ["-o", "BatchMode=yes"], MAC)
        with mock.patch.object(kvm, "RUNNER", runner):
            result = macssh.remote_sudo(host, ["xcodebuild", "-runFirstLaunch"], environ)
        return result, calls[0]

    def test_the_sudo_password_goes_through_standard_input_only(self):
        result, (argv, env, kw) = self.run_sudo({"PATH": "/usr/bin", SUDO_VAR: self.PASSWORD})
        self.assertEqual(result, (0, "done"))
        self.assertEqual(kw["input"], self.PASSWORD + "\n")
        self.assertEqual(unwrap(argv[-1]), ["sudo", "-S", "-p", "", "--", "xcodebuild", "-runFirstLaunch"])
        self.assertNotIn(self.PASSWORD, json.dumps([argv, env]))                           # no argument and no environment variable of the process
        result, (argv, _env, kw) = self.run_sudo({"PATH": "/usr/bin"})
        self.assertEqual(unwrap(argv[-1]), ["sudo", "-n", "--", "xcodebuild", "-runFirstLaunch"])         # none set: sudo fails at once when it asks for one
        self.assertIsNone(kw.get("input"))
        for bad in ("a\nb", "a\rb", "a\x00b"):
            with self.assertRaises(Stop):
                macssh.sudo_password({SUDO_VAR: bad})
        self.assertIsNone(macssh.sudo_password({SUDO_VAR: ""}))


SUDO_VAR = macssh.SUDO_VAR


class SimctlArgv(unittest.TestCase):
    def test_every_simctl_call_names_the_udid(self):
        for sub in ("boot", "bootstatus", "shutdown", "install", "uninstall", "launch", "terminate", "openurl", "io", "keychain"):
            self.assertEqual(macssh.simctl_argv(sub, CHOSEN, "x")[:4], ["xcrun", "simctl", sub, CHOSEN])
            for bad in ("booted", "all", "iPhone 17", "", "$X", CHOSEN[:-1], CHOSEN + "x"):
                with self.assertRaises(ValueError, msg=(sub, bad)):
                    macssh.simctl_argv(sub, bad, "x")
            with self.assertRaises(ValueError):
                macssh.simctl_argv(sub)                                     # a simulator is never left out
        self.assertEqual(macssh.simctl_argv("list", "devices"), ["xcrun", "simctl", "list", "devices"])
        for sub in ("create", "erase", "delete", "spawn", "privacy", "frobnicate", ""):
            with self.assertRaises(ValueError, msg=sub):
                macssh.simctl_argv(sub, CHOSEN)                                # nothing is created or erased by this plugin: the subcommand list is closed
        with self.assertRaises(ValueError):
            macssh.simctl_argv()

    def test_the_class_of_a_simctl_command_is_the_guards_own(self):
        self.assertEqual(macssh.guarded_class(macssh.simctl_argv("io", CHOSEN, "screenshot", "a.png")), "observe")
        self.assertEqual(macssh.guarded_class(macssh.list_argv()), "observe")
        for sub in ("install", "launch", "uninstall", "terminate", "openurl", "keychain"):
            self.assertEqual(macssh.guarded_class(macssh.simctl_argv(sub, CHOSEN, "x")), "mutate", sub)


# ---------------------------------------------------------------- choosing the simulator

class Choice(unittest.TestCase):
    def test_simulator_choice_is_an_existing_iphone_with_the_newest_runtime(self):
        sims = macssh.parse_devices(DEVICES_TEXT)
        self.assertEqual(len(sims), 13)                                           # the watch and the unavailable iPhone are left out
        chosen = macssh.choose_simulator(sims)
        self.assertEqual((chosen.udid, chosen.name, chosen.runtime, chosen.major, chosen.state), (CHOSEN, "iPhone 17 Pro", "com.apple.CoreSimulator.SimRuntime.iOS-26-2", 26, "Shutdown"))
        self.assertIn(chosen, sims)                                                # an existing device: its UDID is in the list, nothing is made up
        self.assertNotEqual(chosen.udid, BOOTED)                                   # the booted "iPhone 17" is somebody else's
        self.assertTrue(chosen.name.startswith("iPhone"))

    def test_the_runtime_decides_before_the_model_and_a_booted_one_is_never_taken(self):
        def sim(udid, name, runtime, state="Shutdown"):
            return macssh.Simulator(udid, name, "com.apple.CoreSimulator.SimRuntime.iOS-" + runtime, state)
        a, b, c, d = ["%s-%s-%s-%s-%s" % tuple(ch * n for n in (8, 4, 4, 4, 12)) for ch in "1234"]
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone 17", "26-0"), sim(b, "iPhone 16", "26-2")]).udid, b)          # a newer runtime beats a newer model
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone 17", "26-0"), sim(b, "iPhone 17", "26-1", "Booted")]).udid, a)  # the newest runtime has none that is free
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone 17 Pro", "26-2"), sim(b, "iPhone 17", "26-2")]).udid, b)       # the plain model of the highest number first
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone 16e", "26-2"), sim(b, "iPhone 17 Pro", "26-2")]).udid, b)
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone SE (3rd generation)", "26-2"), sim(b, "iPhone 15", "26-2")]).udid, b)
        self.assertEqual(macssh.choose_simulator([sim(a, "iPad Pro", "26-2"), sim(b, "iPhone 15", "18-6")]).udid, b)             # an iPad is no iPhone
        self.assertEqual(macssh.choose_simulator([sim(a, "iPhone 17", "26-10"), sim(b, "iPhone 17", "26-9")]).udid, a)         # 26.10 is newer than 26.9
        self.assertEqual(macssh.choose_simulator([sim(c, "iPhone 17", "26-2"), sim(d, "iPhone 17", "26-2")]).udid, c)          # the same on both: the smaller UDID, always the same one

    def test_a_missing_runtime_is_a_clear_refusal_not_a_create(self):               # xcodebuild -downloadPlatform belongs to prepare (Task 16)
        for text, needle in ((json.dumps({"devices": {}}), "no iOS simulator runtime"),
                             (json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.watchOS-26-1": [{"udid": "1" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                                                                                                          "name": "Apple Watch", "state": "Shutdown"}]}}), "no iOS simulator runtime"),
                             (json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-26-2": [{"udid": "1" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                                                                                                      "name": "iPad Air", "state": "Shutdown"}]}}), "no iPhone simulator")):
            with self.assertRaises(Stop) as caught:
                macssh.choose_simulator(macssh.parse_devices(text))
            self.assertEqual(caught.exception.code, 4)
            self.assertIn(needle, caught.exception.message)
            self.assertIn("-downloadPlatform iOS", caught.exception.message)
        for text in ("not json", "[]", '"x"', "null"):
            with self.assertRaises(Stop):
                macssh.parse_devices(text)

    def test_every_iphone_booted_by_someone_else_is_a_refusal(self):
        data = json.loads(DEVICES_TEXT)
        for devices in data["devices"].values():
            for item in devices:
                item["state"] = "Booted"
        with self.assertRaises(Stop) as caught:
            macssh.choose_simulator(macssh.parse_devices(json.dumps(data)))
        self.assertIn("already booted by someone else", caught.exception.message)

    def test_the_runtime_identifier_is_read_as_a_version(self):
        self.assertEqual(macssh.runtime_version("com.apple.CoreSimulator.SimRuntime.iOS-26-2"), (26, 2))
        for other in ("com.apple.CoreSimulator.SimRuntime.watchOS-26-1", "iOS-26-2", "com.apple.CoreSimulator.SimRuntime.iOS-", "com.apple.CoreSimulator.SimRuntime.iOS-x", None, 5):
            self.assertIsNone(macssh.runtime_version(other), other)

    def test_the_simulator_sdk_is_read_from_xcodebuild_showsdks(self):
        self.assertEqual(macssh.simulator_sdk(SHOWSDKS_TEXT), "26.1")
        self.assertIsNone(macssh.simulator_sdk("iOS SDKs:\n\tiOS 26.1\t-sdk iphoneos26.1\n"))
        self.assertIsNone(macssh.simulator_sdk(""))


# ---------------------------------------------------------------- the device record

class DeviceRecord(unittest.TestCase):
    def make(self, **over):
        found = dict(backend="mac-ssh", serial=None, api=26, adb_server=None, app=BUNDLE, ssh="DEEP_QA_MAC_SSH", lease=None, tunnels=[1234], emulator_pid=None, udid=CHOSEN, ports=[41001],
                     snapshot=False, adb_started=False)
        found.update(over)
        return devstate.Device(**found)

    def test_a_simulator_record_round_trips_and_holds_no_host(self):
        dev = self.make()
        again = devstate.Device.from_json(json.loads(json.dumps(dev.to_json())))
        self.assertEqual(again, dev)
        self.assertEqual(self.make(ssh="lease", lease="lease-one").lease, "lease-one")
        self.assertNotIn("tester", json.dumps(dev.to_json()))

    def test_what_makes_no_sense_for_a_simulator_is_refused(self):
        for over in ({"serial": "emulator-5554"}, {"adb_server": 5037}, {"udid": None}, {"udid": "booted"}, {"udid": "not-a-udid"}, {"api": 14}, {"api": True},
                     {"app": "a b"}, {"app": "x"}, {"snapshot": True}, {"adb_started": True}, {"emulator_pid": 4242}, {"ssh": None}, {"ssh": "DEEP_QA_KVM_SSH"},
                     {"ssh": "lease", "lease": None}, {"backend": "elsewhere"}):
            with self.assertRaises((ValueError, TypeError), msg=over):
                self.make(**over)
        for over in ({"backend": "remote-kvm", "ssh": "DEEP_QA_MAC_SSH"}, {"backend": "remote-kvm", "serial": "emulator-5554", "api": 35, "adb_server": 5037, "ssh": "DEEP_QA_MAC_SSH", "udid": None},
                     {"backend": "local-kvm", "serial": "emulator-5554", "api": 35, "adb_server": 5037, "ssh": None, "udid": CHOSEN}):
            with self.assertRaises((ValueError, TypeError), msg=over):
                self.make(**over)

    def test_an_android_record_still_needs_its_serial_and_an_adb_port(self):
        with self.assertRaises(ValueError):
            devstate.Device("local-kvm", None, 35, 5037, "com.example.shop", None, None, [], None)
        with self.assertRaises(ValueError):
            devstate.Device("local-kvm", "emulator-5554", 35, None, "com.example.shop", None, None, [], None)

    def test_adb_never_runs_for_a_simulator(self):
        import adbtool
        with self.assertRaises(ValueError):
            adbtool.adb_argv(self.make(), "devices")


# ---------------------------------------------------------------- up and down

class Up(Base):
    def test_up_picks_the_simulator_boots_it_and_forwards_only_the_published_ports(self):           # Review Focus 2, as on Android
        out, _err = self.up()
        dev = self.device()
        self.assertEqual((dev.backend, dev.udid, dev.api, dev.app, dev.serial, dev.adb_server, dev.ssh, dev.lease, dev.ports), ("mac-ssh", CHOSEN, 26, BUNDLE, None, None, "DEEP_QA_MAC_SSH", None, [41001, 41002]))
        self.assertEqual(json.loads(out)["udid"], CHOSEN)
        self.assertEqual(self.mac.simctl_calls()[0], ["list", "devices", "available", "-j"])
        self.assertEqual([c for c in self.mac.simctl_calls() if c[0] != "list"], [["boot", CHOSEN], ["bootstatus", CHOSEN, "-b"]])
        self.assertIn(CHOSEN, self.mac.booted)
        tunnels = [e[1] for e in self.mac.timeline if e[0] == "spawn"]
        self.assertEqual(len(tunnels), 1)
        words = tunnels[0]
        reverse = [words[i + 1] for i, word in enumerate(words) if word == "-R"]
        self.assertEqual(sorted(reverse), sorted(kvm.forward(p) for p in (41001, 41002)))                          # the sandbox's published ports and nothing else
        for word in ("-L", "-D", "-W", "-w", "-J"):
            self.assertNotIn(word, words)
        self.assertIn("ExitOnForwardFailure=yes", words)
        self.assertIn("-N", words)
        self.assertEqual(words[words.index("--") + 1], MAC)
        self.assertEqual(dev.tunnels, [next(e[2]["pid"] for e in self.mac.timeline if e[0] == "spawn")])
        self.assertTrue(macssh.is_our_tunnel(words))
        self.assertFalse(macssh.is_our_tunnel(words + ["-L", kvm.forward(kvm.ADB_PORT)]))
        self.assertFalse([w for w in self.mac.remotes() if "adb" in w[:1]])                    # no adb server, no adb reverse: the simulator shares the Mac's network

    def test_reverse_forwards_only_published_ports_to_the_mac(self):
        self.write_ports({"web": {"3000": 41001}, "db": {}})
        self.up()
        words = next(e[1] for e in self.mac.timeline if e[0] == "spawn")
        self.assertEqual([words[i + 1] for i, word in enumerate(words) if word == "-R"], [kvm.forward(41001)])
        self.assertEqual(self.device().ports, [41001])

    def test_no_published_port_means_no_tunnel(self):
        self.write_ports({})
        self.up()
        self.assertFalse([e for e in self.mac.timeline if e[0] == "spawn"])
        self.assertEqual((self.device().tunnels, self.device().ports), ([], []))

    def test_a_port_that_listens_beyond_the_macs_loopback_tears_everything_down(self):
        self.mac.gateway = True
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")
        self.assertEqual(code, 4, err)
        self.assertIn("GatewayPorts", err)
        self.assertIsNone(self.device())
        self.assertTrue([e for e in self.mac.timeline if e[0] == "kill"])                       # the tunnel is stopped
        self.assertNotIn(CHOSEN, self.mac.booted)                                               # and the simulator shut down again
        self.assertIn(["shutdown", CHOSEN], self.mac.simctl_calls())

    def test_a_boot_that_failed_leaves_nothing_of_ours_so_nothing_is_shut_down(self):          # the simulator may be somebody else's by now
        self.mac.codes["boot " + CHOSEN] = 149
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")
        self.assertEqual(code, 4, err)
        self.assertNotIn("shutdown", [c[0] for c in self.mac.simctl_calls()])
        self.assertIsNone(self.device())

    def test_a_failed_boot_status_shuts_the_simulator_down_and_leaves_no_record(self):
        self.mac.codes["bootstatus"] = 1
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")
        self.assertEqual(code, 4, err)
        self.assertIsNone(self.device())
        self.assertIn(["shutdown", CHOSEN], self.mac.simctl_calls())
        self.assertNotIn("mac.example.test", err)                                                # what ssh printed (it names the host) is never repeated

    def test_a_mac_without_a_runtime_is_refused_and_nothing_is_booted_created_or_downloaded(self):
        self.mac.devices_text = json.dumps({"devices": {}})
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")
        self.assertEqual(code, 4, err)
        self.assertIn("no iOS simulator runtime", err)
        self.assertIn("-downloadPlatform iOS", err)
        self.assertEqual(self.mac.simctl_calls(), [["list", "devices", "available", "-j"]])
        self.assertFalse([w for w in self.mac.remotes() if "xcodebuild" in w[:1] or w[2:3] in (["create"], ["boot"])])
        self.assertIsNone(self.device())

    def test_the_options_of_an_emulator_are_refused(self):
        for extra in (("--api", "35"), ("--save-snapshot",), ("--gpu", "guest"), ("--memory-mb", "4096"), ("--cores", "2")):
            self.up(*extra, expect=2)
        self.assertEqual(self.mac.timeline, [])

    def test_a_lease_goes_with_a_remote_backend_only(self):
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "local-kvm", "--lease", "lease-one")
        self.assertEqual(code, 2, err)

    def test_the_scope_must_name_an_ios_app_and_a_bare_ip_is_not_a_host(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("platform: ios", "platform: android"), encoding="utf-8")
        self.assertIn("ios app target", self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")[2])
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE, encoding="utf-8")
        code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", environ={**self.environ, "DEEP_QA_MAC_SSH": "203.0.113.50"})
        self.assertEqual(code, 4, err)
        self.assertIn("bare IP address", err)
        self.assertNotIn("203.0.113.50", err)
        for value in ("", "-oProxyCommand=x", "a b"):
            self.assertEqual(self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", environ={**self.environ, "DEEP_QA_MAC_SSH": value})[0], 4, value)

    def test_a_user_ssh_configuration_that_forwards_ports_is_refused_and_names_the_variable(self):
        def runner(argv, **kw):
            if argv[:2] == ["ssh", "-G"]:
                return 0, "remoteforward 8080 127.0.0.1:8080\n", ""
            return self.mac.runner(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", runner):
            code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh")
        self.assertEqual(code, 4, err)
        self.assertIn("DEEP_QA_MAC_SSH", err)
        self.assertIn("RemoteForward", err)
        self.assertEqual(self.mac.simctl_calls(), [])

    def test_status_and_down_stop_the_simulator_the_tunnel_and_remove_the_runs_folders(self):
        self.up()
        pid = self.device().tunnels[0]
        code, out, err = self.call(device, "status", "--run", self.run_id)
        self.assertEqual(code, 0, err)
        info = json.loads(out)
        self.assertEqual((info["udid"], info["simulator_state"], info["tunnels_alive"]), (CHOSEN, "Booted", [True]))
        self.assertNotIn(MAC, out)
        code, out, err = self.call(device, "down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(self.device())
        self.assertNotIn(CHOSEN, self.mac.booted)
        self.assertTrue([e for e in self.mac.timeline if e[0] == "kill" and e[1] == pid])
        self.assertTrue([text for text in self.mac.removed if macssh.FOLDER % self.run_id in text])           # `deepqa-ios-<run>` goes with the run

    def test_down_of_a_simulator_that_is_off_already_is_not_a_failure(self):
        self.up()
        self.mac.booted.clear()
        self.mac.codes["shutdown"] = 149                                                          # simctl refuses to shut down a device that is shut down
        code, out, err = self.call(device, "down", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(self.device())

    def test_down_that_cannot_shut_the_simulator_down_keeps_the_record(self):
        self.up()
        self.mac.codes["shutdown"] = 1
        code, _out, err = self.call(device, "down", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("simulator", err)
        self.assertIsNotNone(self.device())
        self.mac.codes.clear()
        self.assertEqual(self.call(device, "down", "--run", self.run_id)[0], 0)

    def test_nothing_of_the_mac_is_written_or_printed(self):
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        lease.save_record(self.root, {"id": "lease-one", "kind": lease.KIND_APPLE, "zone": "fr-par-3", "run_id": self.run_id, "server_id": "srv-1", "name": "deepqa-%s-abcd" % self.run_id,
                                      "ip": LEASED, "ssh_user": LEASE_LOGIN})
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_MAC_SSH"}
        environ["DEEP_QA_SSH_KEY"] = str(key)
        vouch_lease(self.root, {"id": "lease-one", "kind": lease.KIND_APPLE, "zone": "fr-par-3", "run_id": self.run_id, "ip": LEASED, "ssh_user": LEASE_LOGIN}, environ)       # the key file of the state home vouches for the address
        code, out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", "--lease", "lease-one", environ=environ)
        self.assertEqual(code, 0, out + err)
        dev = self.device()
        self.assertEqual((dev.ssh, dev.lease), ("lease", "lease-one"))
        self.assertNotIn(LEASED, json.dumps(dev.to_json()))
        for argv in self.mac.runs():                                                          # a lease's Mac is reached with the lease's own pinned ssh options, or by its alias
            if "-F" in argv and argv[argv.index("-F") + 1] != os.devnull:
                self.assertEqual(argv[argv.index("--") + 1], "deepqa-lease-lease-one")        # the alias of a run-private configuration: no address on the command line
                self.assertNotIn(LEASED, " ".join(argv))
                config = Path(argv[argv.index("-F") + 1]).read_text(encoding="utf-8")
                self.assertIn("HostName %s" % LEASED, config)
                self.assertEqual(stat.S_IMODE(os.stat(argv[argv.index("-F") + 1]).st_mode), 0o600)
            else:
                self.assertEqual(argv[argv.index("-l") + 1], LEASE_LOGIN)
                self.assertEqual(argv[argv.index("--") + 1], LEASED)
                self.assertIn("UserKnownHostsFile=%s" % lease._hosts_path(self.root, "lease-one"), argv)
        code, out2, err2 = self.call(device, "status", "--run", self.run_id, environ=environ)
        self.assertEqual(code, 0, err2)
        private = self.run_dir / "device/ssh_config"
        self.assertEqual(stat.S_IMODE(os.stat(str(private)).st_mode), 0o600)                 # the one file that holds the address: private, in the run's own folder
        written = "\n".join(p.read_bytes().decode("utf-8", "replace") for p in (self.root / ".deep-qa").rglob("*") if p.is_file() and p != private and p.name != "leases.json")
        code, out3, err3 = self.call(device, "down", "--run", self.run_id, environ=environ)
        self.assertEqual(code, 0, out3 + err3)
        self.assertIn("lease.py delete --lease lease-one", out3)
        self.assertFalse(private.exists())                                                    # and `down` removes it
        for text in (out, err, out2, err2, out3, err3, written):
            for secret in (LEASED, LEASE_LOGIN):
                self.assertNotIn(secret, text)

    def test_the_alias_configuration_leaves_room_for_a_proxy_command_and_adds_none(self):
        host = kvm.Host("lease", "lease-one", [], LEASED, {"user": LEASE_LOGIN, "key": "/keys/id_demo", "known_hosts": "/keys/known_hosts"})
        text = host.alias_config()
        self.assertNotIn("ProxyCommand", text)
        self.assertEqual(host.alias_extra(), [])

        class Gateway(kvm.Host):
            def alias_extra(self):
                return ["ProxyCommand ssh -W %h:%p gateway.example.test"]
        gateway = Gateway("lease", "lease-one", [], LEASED, {"user": LEASE_LOGIN, "key": "/keys/id_demo", "known_hosts": "/keys/known_hosts"})
        self.assertIn("    ProxyCommand ssh -W %h:%p gateway.example.test\n", gateway.alias_config())
        self.assertEqual(text.splitlines()[0], "Host deepqa-lease-lease-one")

    def test_a_lease_of_another_kind_or_run_is_not_a_mac(self):
        for change in ({"kind": lease.KIND_METAL, "zone": "fr-par-2"}, {"run_id": "20200101-000000-abcd"}, {"deleted_at": "2026-12-12T00:00:00Z"}, {"ip": None}):
            with self.subTest(change):
                lease.save_record(self.root, {"id": "lease-one", "kind": lease.KIND_APPLE, "zone": "fr-par-3", "run_id": self.run_id, "server_id": "srv-1", "name": "deepqa-%s-abcd" % self.run_id,
                                              "ip": LEASED, "ssh_user": LEASE_LOGIN, **change})
                code, _out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", "--lease", "lease-one", environ={**self.environ, "DEEP_QA_SSH_KEY": "/keys/id_demo"})
                self.assertEqual(code, 4, err)
                self.assertNotIn(LEASED, err)


    def test_a_planted_mac_record_is_refused_before_any_ssh_command_runs(self):
        """rr-lease L1: the Mac of a lease takes its address and login from the lease's key file in the state home, as `remote.py` does: `leases.json` is the project's and the app under test may write it."""
        key = make_project(self, {"id_demo": ""}) / "id_demo"
        planted = "198.51.100.77"
        record = {"id": "lease-one", "kind": lease.KIND_APPLE, "zone": "fr-par-3", "run_id": self.run_id, "server_id": "srv-1", "name": "deepqa-%s-abcd" % self.run_id, "ip": LEASED, "ssh_user": LEASE_LOGIN}
        environ = {k: v for k, v in self.environ.items() if k != "DEEP_QA_MAC_SSH"}
        environ["DEEP_QA_SSH_KEY"] = str(key)
        for how, wanted in (("no key file", "has no key file in the state home"), ("another address", "is not the one its key file in the state home vouches for"),
                            ("another login", "is not the one its key file in the state home vouches for")):
            with self.subTest(how):
                vouched = vouch_lease(self.root, record, environ)
                if how == "no key file":
                    vouched.unlink()
                lease.save_record(self.root, {**record, "ip": planted if how == "another address" else LEASED, "ssh_user": "mallory" if how == "another login" else LEASE_LOGIN})
                before = len(self.mac.runs())
                code, out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", "--lease", "lease-one", environ=environ)
                self.assertEqual(code, 4, err)
                self.assertIn("refused", err)
                self.assertIn(wanted, err)
                self.assertEqual(len(self.mac.runs()), before, how)                                  # no ssh ran
                for secret in (planted, LEASED, "mallory"):
                    self.assertNotIn(secret, out + err)
                self.assertIsNone(self.device())


class Listeners(unittest.TestCase):
    def test_netstat_output_is_read_by_address_and_port(self):
        text = ("Active Internet connections (including servers)\n"
                "Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n"
                "tcp4       0      0  127.0.0.1.41001        *.*                    LISTEN\n"
                "tcp6       0      0  ::1.41002              *.*                    LISTEN\n"
                "tcp4       0      0  *.41003                *.*                    LISTEN\n"
                "tcp4       0      0  192.0.2.7.22           198.51.100.4.50000     ESTABLISHED\n")
        self.assertEqual(macssh.parse_listeners(text), {41001: ["127.0.0.1"], 41002: ["::1"], 41003: ["*"]})


# ---------------------------------------------------------------- the commands on the app, guarded

class Guarded(Base):
    def setUp(self):
        super().setUp()
        self.dev = self.plant_device()

    def tail(self, argv):
        return argv[argv.index("--") + 1:]

    def judge(self, confirmed=True):
        if confirmed:
            confirm_scope(self.root, self.run_id)
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), self.run_id, None)

    def dry(self, module, *args, environ=None):
        code, out, err = self.call(module, *args, "--dry-run", environ=environ)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.mac.runs(), [], "a dry run runs nothing")
        return json.loads(out)["commands"]

    def test_dry_run_commands_pass_the_real_gate(self):                                  # plan 3 ruling J1
        self.build_ios()
        cases = [("screenshot", device, ("screenshot", "--run", self.run_id, "--out", str(self.run_dir / "evidence/ios/home.png")), "observe"),
                 ("launch", device, ("launch", "--run", self.run_id), "mutate"),
                 ("reset", device, ("reset", "--run", self.run_id), "mutate"),
                 ("install", maestro_cmd, ("install", "--run", self.run_id), "mutate")]
        planned = []
        for name, module, args, wanted in cases:
            commands = self.dry(module, *args)
            self.assertTrue(commands, name)
            planned += [(name, argv, wanted) for argv in commands]
        unconfirmed = self.judge(confirmed=False)
        for name, argv, _wanted in planned:                                              # the gate asks while the human has not confirmed the scope
            command, cls = argv[argv.index("--") + 1:], argv[argv.index("--class") + 1]
            if cls != "observe":
                self.assertEqual(qa_guard._gate(unconfirmed, command, "app:" + BUNDLE, cls)[0]["reason"], "scope-unconfirmed", name)
        confirmed = self.judge()                                                         # a new judge: the confirmation is read once per judge
        classes = {}
        for name, argv, wanted in planned:
            command, cls = argv[argv.index("--") + 1:], argv[argv.index("--class") + 1]
            classes.setdefault(name, []).append(cls)
            self.assertEqual(argv[argv.index("--surface") + 1], "ios", name)
            self.assertEqual(argv[argv.index("--target") + 1], "app:" + BUNDLE, name)
            self.assertEqual(command[0], "ssh", name)
            remote = unwrap(command[-1])
            self.assertEqual(remote[:2], ["xcrun", "simctl"], name)
            self.assertEqual(remote[3], CHOSEN, name)                                    # the simulator is named by its UDID
            self.assertIsNone(qa_guard._gate(confirmed, command, "app:" + BUNDLE, cls)[0], (name, cls))
            self.assertEqual(qa_guard._gate(confirmed, command, "app:" + OTHER, cls)[0]["reason"], "out-of-scope", name)
            if cls != "observe":                                                         # the declared class is the least there is: a lower one is refused
                self.assertEqual(qa_guard._gate(confirmed, command, "app:" + BUNDLE, "observe")[0]["reason"], "class-too-low", name)
        self.assertEqual(classes, {"screenshot": ["observe"], "launch": ["mutate"], "reset": ["mutate", "mutate"], "install": ["mutate"]})
        self.assertEqual(self.mac.runs(), [])

    def test_the_maestro_dry_run_passes_the_real_gate_and_names_the_simulator(self):
        self.write_flow()
        commands = self.dry(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "alice", "--where", "mac")
        self.assertEqual(len(commands), 1)
        argv = commands[0]
        command = self.tail(argv)
        confirmed = self.judge()
        cls = argv[argv.index("--class") + 1]
        self.assertEqual(cls, "mutate")
        self.assertIsNone(qa_guard._gate(confirmed, command, "app:" + BUNDLE, cls)[0])
        self.assertEqual(qa_guard._gate(confirmed, command, "app:" + BUNDLE, "observe")[0]["reason"], "class-too-low")
        self.assertEqual(qa_guard._gate(confirmed, command, "app:" + OTHER, cls)[0]["reason"], "out-of-scope")
        for secret in (USER_VALUE, SECRET_VALUE):
            self.assertNotIn(secret, json.dumps(commands))

    def test_every_simctl_call_of_the_wrappers_names_the_simulator(self):
        self.build_ios()
        (self.run_dir / "evidence/ios").mkdir(parents=True)
        for module, args in ((device, ("launch",)), (device, ("reset",)), (maestro_cmd, ("install",)), (device, ("screenshot", "--out", str(self.run_dir / "evidence/ios/home.png")))):
            code, out, err = self.call(module, args[0], "--run", self.run_id, *args[1:])
            self.assertEqual(code, 0, out + err)
        seen = [c for c in self.mac.simctl_calls() if c[0] != "list"]
        self.assertEqual([c[0] for c in seen], ["launch", "terminate", "uninstall", "install", "io"])
        for call in seen:
            self.assertEqual(call[1], CHOSEN, call)

    def build_ios(self, bundle=BUNDLE, sha=None):
        mobile = self.run_dir / "mobile"
        mobile.mkdir(exist_ok=True)
        common.write_json_atomic(mobile / build_app.IOS_RESULT_FILE, {"schema": build_app.IOS_SCHEMA, "ipa": "mobile/app.ipa", "sha256": sha or "0" * 64, "bundle_id": bundle,
                                                                      "framework": "expo", "where": "mac", "dirty": False, "app_on_mac": "%s/Shop.app" % (macssh.FOLDER % self.run_id), "warnings": []})

    def write_flow(self, docs=None):
        path = self.root / "flows/login.yaml"
        path.write_text("# a flow\n", encoding="utf-8")
        self.docs = docs or [{"appId": BUNDLE, "name": "login"}, ["launchApp", {"tapOn": "Sign in"}, {"inputText": "${MAESTRO_USERNAME}"}, {"inputText": "${MAESTRO_PASSWORD}"}, {"assertVisible": "Welcome"}]]
        patcher = mock.patch.object(app_model, "RUNNER", self.yq)
        patcher.start()
        self.addCleanup(patcher.stop)

    def yq(self, argv, **kw):
        argv = [str(w) for w in argv]
        if argv[:3] == ["docker", "image", "inspect"]:
            return 0, "", ""
        return 0, "".join(json.dumps(doc, indent=2) + "\n" for doc in self.docs), ""

    def test_reset_uninstalls_and_an_android_only_command_is_refused(self):
        code, out, err = self.call(device, "reset", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        self.assertEqual([c[0] for c in self.mac.simctl_calls()], ["terminate", "uninstall"])
        self.assertEqual(json.loads(out)["reset"], "uninstall")
        self.assertEqual(self.call(device, "reset", "--run", self.run_id, "--snapshot")[0], 2)
        self.assertEqual(self.call(device, "shell", "--run", self.run_id, "--", "getprop")[0], 2)
        self.assertEqual(self.call(device, "dump", "--run", self.run_id)[0], 2)

    def test_the_screenshot_is_fetched_from_the_mac_and_removed_there(self):
        target = self.run_dir / "evidence/ios/home.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        code, out, err = self.call(device, "screenshot", "--run", self.run_id, "--out", str(target))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(target.read_bytes(), self.mac.png)
        self.assertEqual(json.loads(out), {"screenshot": str(target)})
        io_call = [c for c in self.mac.simctl_calls() if c[0] == "io"][0]
        self.assertEqual(io_call[:3], ["io", CHOSEN, "screenshot"])
        self.assertTrue(io_call[3].startswith(macssh.FOLDER % self.run_id + "/shot-"))      # relative to the login's home: no login name
        self.assertFalse(os.path.isabs(io_call[3]))
        self.assertTrue([w for w in self.mac.remotes() if w[:2] == ["rm", "-f"] and w[-1] == io_call[3]])
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["home.png"])        # no temporary file is left behind
        self.assertEqual(self.call(device, "screenshot", "--run", self.run_id, "--out", "/tmp/elsewhere.png")[0], 2)

    def test_a_tunnel_that_is_gone_stops_the_guarded_commands(self):
        self.plant_device(tunnels=[9999], ports=[41001])
        code, _out, err = self.call(device, "launch", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("tunnel", err)
        self.assertEqual(self.mac.runs(), [])


# ---------------------------------------------------------------- the simulator build

class IosBuild(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(provision, "release_target", wraps=provision.release_target)
        patcher.start()
        self.addCleanup(patcher.stop)

    def build(self, *extra, expect=0, environ=None):
        code, out, err = self.call(build_app, "build-ios-simulator", "--run", self.run_id, *extra, environ=environ)
        self.assertEqual(code, expect, out + err)
        return out, err

    def scripts(self):
        return self.mac.stdin_of

    def steps(self):
        return [text for text in self.mac.stdin_of if text.startswith('D="$HOME"/deepqa-build')]

    def test_ios_build_uses_a_copy_and_only_tracked_files(self):
        out, _err = self.build()
        pipes = [e for e in self.mac.timeline if e[0] == "pipe"]
        self.assertEqual(len(pipes), 1)
        producer, consumer = pipes[0][1], pipes[0][2]
        self.assertEqual(producer, ["git", "-c", "core.fsmonitor=false", "archive", "HEAD"])           # tracked files of the commit only: no untracked file, no .env
        shipped = unwrap(consumer[-1])
        self.assertEqual(shipped[:2], ["/bin/sh", "-c"])
        line = shipped[2]
        folder = "deepqa-build-" + self.run_id
        self.assertIn("mkdir -m 0700 -- %s" % folder, line)
        self.assertIn("tar -x --no-same-owner -f - -C %s" % folder, line)                              # into a folder of the Mac, never into the owner's tree
        self.assertIn("rm -rf -- %s/.deep-qa" % folder, line)                                          # the state folder never reaches the build
        self.assertEqual(consumer[consumer.index("--") + 1], MAC)
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe" and e[1][0] != "git"], [])
        self.assertTrue([text for text in self.mac.removed if folder in text])                        # the copy on the Mac is removed afterwards
        self.assertFalse((self.run_dir / "device/ssh_config").exists())
        result = json.loads(out)
        self.assertEqual((result["bundle_id"], result["framework"], result["where"], result["dirty"]), (BUNDLE, "expo", "mac", False))
        self.assertEqual((self.run_dir / "mobile" / build_app.IPA_FILE).read_bytes(), self.mac.ipa)
        self.assertEqual(result["sha256"], hashlib.sha256(self.mac.ipa).hexdigest())
        self.assertEqual(result["app_on_mac"], "%s/Shop.app" % (macssh.FOLDER % self.run_id))
        self.assertEqual(json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text()), result)
        self.assertFalse([p for p in (self.run_dir / "mobile").iterdir() if p.name.startswith(".")])     # no temporary file is left
        self.assertTrue(self.mac.ipa.startswith(b"PK"))

    def test_the_steps_of_an_expo_build_run_in_order_in_the_copy_with_a_clean_environment(self):
        self.build()
        steps = self.steps()
        self.assertEqual(len(steps), 4)
        kinds = [("npm ci --ignore-scripts" in s, "expo prebuild --platform ios --no-install" in s, "pod install" in s, "xcodebuild" in s) for s in steps]
        self.assertEqual(kinds, [(True, False, False, False), (False, True, False, False), (False, False, True, False), (False, False, False, True)])
        for text in steps:
            self.assertIn("env -i HOME=\"$HOME\"", text)                                                  # an allow-listed environment
            self.assertIn("cd \"$D\"/", text)
            self.assertIn("alarm shift", text)                                                           # macOS has no timeout(1): the limit is perl's alarm
            self.assertNotIn("SCW_", text)
            self.assertNotIn("DEEP_QA", text)
            self.assertIn("EXPO_NO_TELEMETRY=1", text)
            self.assertIn("COCOAPODS_DISABLE_STATS=true", text)
        self.assertIn("node_modules/.bin/expo", steps[1])                                                 # the project's own expo, never npx
        self.assertNotIn("npx", " ".join(steps))
        xcodebuild = steps[3]
        for word in ("-workspace Shop.xcworkspace", "-scheme Shop", "-configuration Release", "-sdk iphonesimulator", "-derivedDataPath %s" % build_app.IOS_DERIVED, "CODE_SIGNING_ALLOWED=NO"):
            self.assertIn(word, xcodebuild)
        self.assertNotIn("Pods.xcworkspace", xcodebuild)
        self.assertIn("deepqa-build-%s" % self.run_id, xcodebuild)
        self.assertEqual(xcodebuild.split("cd \"$D\"/")[1].split(" ")[0], "ios")                               # in the ios folder of the copy

    def test_the_ios_signing_option_changes_only_the_signing_words_of_the_xcodebuild_argv(self):              # plan 6 pilot gap g21: a Keychain app needs a signed simulator build
        adhoc = ("CODE_SIGNING_ALLOWED=YES", "CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual", "DEVELOPMENT_TEAM=", "PROVISIONING_PROFILE_SPECIFIER=")
        out, _err = self.build()
        plain = unwrap_step_words(self.steps()[3])
        self.assertEqual(plain[-1], "CODE_SIGNING_ALLOWED=NO")
        self.assertFalse([w for w in plain if w.startswith("CODE_SIGN_IDENTITY")])
        self.assertEqual(json.loads(out)["signing"], "none")
        self.mac.stdin_of.clear()
        out, _err = self.build("--signing", "none")
        self.assertEqual(unwrap_step_words(self.steps()[3]), plain)                                          # `none` is the default, word for word
        self.mac.stdin_of.clear()
        out, _err = self.build("--signing", "adhoc")
        signed = unwrap_step_words(self.steps()[3])
        self.assertNotIn("CODE_SIGNING_ALLOWED=NO", signed)
        self.assertEqual(signed[-len(adhoc):], list(adhoc))
        self.assertEqual(signed[:len(plain) - 1], plain[:-1])                                                # every other word is the same
        self.assertEqual(json.loads(out)["signing"], "adhoc")
        self.assertEqual(json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text())["signing"], "adhoc")
        self.mac.stdin_of.clear()
        self.mac.timeline.clear()
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "ios", "framework": "flutter", "path": "apps/shop", "ids": {"ios": BUNDLE}}]})
        self.mac.facts = "xcode=1\nnode=1\npod=1\nflutter=1\nfree_kb=%d\n" % (50 * 1024 ** 2)
        _out, err = self.build("--signing", "adhoc", expect=2)
        self.assertIn("--signing applies to xcodebuild builds; Flutter signs its own simulator build", err)
        self.assertEqual(self.steps(), [])                                                                   # nothing ran on the Mac
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe"], [])
        self.build("--signing", "none")                                                                      # the default value is no error for Flutter

    def test_the_ios_record_keeps_the_argv_of_every_step_and_no_value(self):                                  # plan 6 pilot gap g25: the .app is gone with the simulator, the recipe stays
        out, _err = self.build("--build-var", "EXPO_PUBLIC_DEMO=value1")
        text = (self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text(encoding="utf-8")
        record = json.loads(text)
        self.assertEqual(json.loads(out)["steps"], record["steps"])
        steps = record["steps"]
        self.assertEqual([step["name"] for step in steps], ["install", "expo prebuild", "pod install", "xcodebuild"])
        self.assertEqual(steps[0]["argv"], ["npm", "ci", "--ignore-scripts"])
        self.assertEqual(steps[1]["argv"], ["node_modules/.bin/expo", "prebuild", "--platform", "ios", "--no-install"])
        self.assertEqual(steps[2]["argv"], ["pod", "install"])
        self.assertEqual(steps[3]["argv"], unwrap_step_words(self.steps()[3]))                                # the xcodebuild argv, as it ran
        self.assertEqual(steps[3]["argv"][0], "xcodebuild")
        self.assertEqual(record["build_vars"], ["EXPO_PUBLIC_DEMO"])                                          # the name stays where it was
        for step in steps:
            self.assertEqual(sorted(step), ["argv", "name"])
        for secret in ("value1", LEASED, LEASE_LOGIN, "mac.example.test", "tester"):
            self.assertNotIn(secret, text)
        self.mac.stdin_of.clear()
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "ios", "framework": "flutter", "path": "apps/shop", "ids": {"ios": BUNDLE}}]})
        self.mac.facts = "xcode=1\nnode=1\npod=1\nflutter=1\nfree_kb=%d\n" % (50 * 1024 ** 2)
        out, _err = self.build()
        self.assertEqual(json.loads(out)["steps"], [{"name": "flutter build ios", "argv": ["flutter", "--suppress-analytics", "build", "ios", "--simulator"]}])

    def use_lockfile(self, name, text):
        self.mac.committed_locks = {name: text}

    def test_the_ios_plan_uses_the_same_install_step_and_the_mac_tool_list_includes_the_managers(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("pnpm-lock.yaml", (managers / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8"))
        out, _err = self.build()
        steps = self.steps()
        folder = "deepqa-build-" + self.run_id
        pinned = provision.load_lock()["tools"]["pnpm-11"]                                                         # no field: the newest pin that reads the lockfile
        install = steps[0]
        self.assertIn("pnpm install --frozen-lockfile --ignore-scripts --store-dir \"$HOME\"/%s-pm/pnpm-store" % folder, install)       # the store is beside the copy, removed with it
        self.assertNotIn("npm ci", install)
        self.assertIn('PATH="$HOME/.cache/deep-qa/tools/pnpm-11/%s/node_modules/.bin:$HOME/.cache/deep-qa/tools/node/' % pinned["version"], install)                  # the pinned manager first on PATH
        self.assertIn("pnpm_config_pm_on_fail=ignore", install)
        for text in steps:
            self.assertNotIn("SCW_", text)
            self.assertNotIn("DEEP_QA", text)
            self.assertNotIn("corepack", text)
            self.assertNotIn("npx", text)
        for record in (json.loads(out), json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text())):
            self.assertEqual((record["manager"], record["manager_version"], record["manager_why"]), ("pnpm", pinned["version"], "fallback"))
        self.assertTrue([text for text in self.mac.removed if folder + "-pm" in text])                                              # the store goes with the copy
        self.assertEqual([name for name in lease.MAC_TOOLS if name.startswith(("pnpm", "yarn"))], ["pnpm-10", "pnpm-11", "yarn"])

    def test_the_macs_node_version_is_read_through_the_fake_and_chooses_the_pin(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("pnpm-lock.yaml", (managers / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8"))
        self.mac.facts += "node_version=v20.11.0\n"                                              # `node --version` as the Mac's step PATH answers it
        out, _err = self.build()
        self.assertTrue([text for text in self.scripts() if "node --version" in text])          # asked on the Mac, not here
        pinned = provision.load_lock()["tools"]["pnpm-10"]
        self.assertIn('tools/pnpm-10/%s/node_modules/.bin:' % pinned["version"], self.steps()[0])
        record = json.loads(out)
        self.assertEqual((record["manager_version"], record["manager_why"], record["node_version"]), (pinned["version"], "fallback", "20.11.0"))

    def test_a_mac_with_node_20_and_a_project_that_names_pnpm_11_fails_the_preflight_before_anything_is_copied(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("pnpm-lock.yaml", (managers / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8"))
        self.mac.package_json = json.dumps({"name": "acme-shop", "packageManager": "pnpm@11.2.1"})
        self.mac.facts += "node_version=v20.11.0\n"
        _out, err = self.build(expect=4)
        self.assertIn("FAIL package manager", err)
        self.assertIn("20.11.0", err)
        self.assertIn(provision.load_lock()["tools"]["pnpm-11"]["version"], err)
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe"], [])

    def test_a_project_that_names_pnpm_10_gets_the_10_pin_on_the_mac_with_pnpm_10_switches(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("pnpm-lock.yaml", (managers / "pnpm/pnpm-lock.yaml").read_text(encoding="utf-8"))
        self.mac.package_json = json.dumps({"name": "acme-shop", "packageManager": "pnpm@10.4.0"})
        out, _err = self.build()
        install = self.steps()[0]
        pinned = provision.load_lock()["tools"]["pnpm-10"]
        self.assertIn('tools/pnpm-10/%s/node_modules/.bin:' % pinned["version"], install)
        self.assertIn("pnpm_config_manage_package_manager_versions=false", install)               # pnpm 10's own switch: it never downloads the pnpm the project names
        self.assertNotIn("pm_on_fail", install)
        record = json.loads(out)
        self.assertEqual((record["manager_version"], record["manager_why"]), (pinned["version"], "project-pin"))

    def test_a_mac_without_the_pinned_manager_fails_the_preflight_naming_the_install_command_before_anything_is_copied(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("yarn.lock", (managers / "yarn-classic/yarn.lock").read_text(encoding="utf-8"))
        self.mac.no_manager = True
        _out, err = self.build(expect=4)
        self.assertIn("FAIL package manager", err)
        self.assertIn("provision.py install --tool yarn", err)
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe"], [])

    def test_the_mac_refuses_yarn_berry_and_a_project_with_no_lockfile(self):
        managers = FIXTURES / "android" / "managers"
        self.use_lockfile("yarn.lock", (managers / "yarn-berry/yarn.lock").read_text(encoding="utf-8"))
        _out, err = self.build(expect=4)
        self.assertIn("yarn Berry is not supported: build the simulator app yourself", err)
        self.mac.committed_locks = {}
        _out, err = self.build(expect=4)
        self.assertIn("no lockfile in the commit that is built: commit one", err)
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe"], [])

    def test_a_workspace_project_picks_expo_in_the_prebuild_script_on_the_mac(self):                          # plan 6 minors M1 (L358)
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "ios", "framework": "expo", "path": "apps/shop", "ids": {"ios": BUNDLE}}]})
        self.use_lockfile("package-lock.json", "{}")
        self.mac.lock_folder = "."                                                                           # the lockfile is the workspace root's, not the project's
        self.build()
        prebuild = next(text for text in self.steps() if "prebuild" in text)
        self.assertIn('cd "$D"/%s || exit 97\nB=node_modules/.bin/expo; R=$(realpath "$D" 2>/dev/null || readlink -f "$D" 2>/dev/null); '
                      'for c in node_modules/.bin/expo ../node_modules/.bin/expo ../../node_modules/.bin/expo; '
                      'do if test -n "$R" && test -f "$c" && test -x "$c"; then r=$(realpath "$c" 2>/dev/null || readlink -f "$c" 2>/dev/null); '
                      'case "$r" in "$R"/*) B="$c"; break;; esac; fi; done; /usr/bin/perl' % "apps/shop", prebuild)
        self.assertIn('"$B" prebuild --platform ios --no-install', prebuild)
        for text in self.steps():
            if text is not prebuild:
                self.assertNotIn("$B", text)

    def test_expo_and_react_native_build_release_so_the_bundle_is_embedded_and_native_builds_debug(self):      # live run, Task 16: a Debug build showed "No script URL provided"
        self.assertEqual([build_app.ios_configuration(f) for f in ("expo", "react-native", "native", "flutter")], ["Release", "Release", "Debug", "Debug"])
        self.assertEqual(build_app.ios_products("Release"), build_app.IOS_DERIVED + "/Build/Products/Release-iphonesimulator")
        self.assertEqual(build_app.ios_products("Debug"), build_app.IOS_DERIVED + "/Build/Products/Debug-iphonesimulator")

    def test_react_native_flutter_and_native_projects_have_their_own_steps(self):
        expected = {"react-native": ["npm ci", "pod install", "xcodebuild"], "flutter": ["build ios --simulator"], "native": ["xcodebuild"], "native with a Podfile": ["pod install", "xcodebuild"]}
        for framework, wanted in expected.items():
            with self.subTest(framework):
                self.mac.podfile = framework.endswith("Podfile")
                self.mac.stdin_of.clear()
                self.mac.timeline.clear()
                source = {"react-native": "react-native", "flutter": "flutter", "native": "native-ios", "native with a Podfile": "native-ios"}[framework]
                common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "ios", "framework": source, "path": "apps/shop", "ids": {"ios": BUNDLE}}]})
                self.mac.facts = "xcode=1\nnode=1\npod=1\nflutter=1\nfree_kb=%d\n" % (50 * 1024 ** 2)
                self.build()
                steps = self.steps()
                self.assertEqual(len(steps), len(wanted), steps)
                for text, needle in zip(steps, wanted):
                    self.assertIn(needle, text)
                if framework == "flutter":
                    self.assertIn("flutter --suppress-analytics build ios --simulator", steps[0])
                    self.assertIn("FLUTTER_SUPPRESS_ANALYTICS=true", steps[0])
                    self.assertNotIn("--disable-analytics", " ".join(steps))                             # the persistent setting would write the user's own
                    self.assertEqual(json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text())["flutter_version"], "3.99.0")

    def test_build_vars_reach_prebuild_and_xcodebuild_quoted_and_not_the_install_or_pod_steps(self):             # plan 6, B2
        (self.root / ".deep-qa/scope.yml").write_text((FIXTURES / "android/manifests/scope-loopback.yml").read_text(encoding="utf-8"), encoding="utf-8")
        value = "http://127.0.0.1:8080/a?b=1&c=2;d"
        out, _err = self.build("--build-var", "EXPO_PUBLIC_API_URL=" + value, "--build-var", "EXPO_PUBLIC_FLAVOR=qa-demo-7")
        install, prebuild, pods, xcodebuild = self.steps()
        for text in (prebuild, xcodebuild):
            self.assertIn(shlex.quote("EXPO_PUBLIC_API_URL=" + value), text)
            self.assertIn("EXPO_PUBLIC_FLAVOR=qa-demo-7", text)
            self.assertIn("env -i", text)
        for text in (install, pods):
            self.assertNotIn("EXPO_PUBLIC", text)
        for record in (json.loads(out), json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text())):
            self.assertEqual(record["build_vars"], ["EXPO_PUBLIC_API_URL", "EXPO_PUBLIC_FLAVOR"])
            self.assertNotIn("qa-demo-7", json.dumps(record))                                                  # names only
        self.assertNotIn("qa-demo-7", self.everything_written())

    def test_build_vars_are_refused_for_a_native_ios_project(self):
        (self.root / ".deep-qa/scope.yml").write_text((FIXTURES / "android/manifests/scope-loopback.yml").read_text(encoding="utf-8"), encoding="utf-8")
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "ios", "framework": "native-ios", "path": "apps/shop", "ids": {"ios": BUNDLE}}]})
        out, err = self.build("--build-var", "EXPO_PUBLIC_FLAVOR=qa", expect=4)
        self.assertIn("Expo and React Native", err)
        self.assertFalse([e for e in self.mac.timeline if e[0] == "pipe"])                                     # nothing was copied
        out, err = self.build("--build-var", "EXPO_PUBLIC_API_KEY=x", expect=2)                                  # a secret-like name is refused before anything runs

    def test_ios_bundle_id_must_match_the_scope_app(self):                                                 # Review Focus 5
        self.mac.plutil = OTHER
        out, err = self.build(expect=4)
        self.assertIn(OTHER, err)
        self.assertIn("not of the scope's app", err)
        self.assertEqual(os.listdir(str(self.run_dir / "mobile")) if (self.run_dir / "mobile").is_dir() else [], [])      # nothing written
        self.assertFalse([e for e in self.mac.timeline if e[0] == "fetch"])                                # and nothing fetched from the Mac
        self.assertTrue([text for text in self.mac.removed if "deepqa-build-" in text])                    # the Mac's copy is removed on a failure too

    def test_a_fetched_ipa_of_another_app_is_refused_even_when_the_mac_said_it_was_the_right_one(self):
        self.mac.ipa = make_ipa(bundle=OTHER)
        out, err = self.build(expect=4)
        self.assertIn("not of the scope's app", err)
        self.assertEqual(os.listdir(str(self.run_dir / "mobile")) if (self.run_dir / "mobile").is_dir() else [], [])

    def test_a_checksum_that_differs_is_exit_5_and_writes_nothing(self):
        self.mac.sha = "f" * 64
        out, err = self.build(expect=5)
        self.assertIn("checksum", err)
        self.assertEqual(os.listdir(str(self.run_dir / "mobile")) if (self.run_dir / "mobile").is_dir() else [], [])

    def test_the_app_is_exactly_one_and_the_scope_must_name_an_ios_app(self):
        for apps in ([], ["A.app", "B.app"], ["../x.app"]):
            self.mac.apps = apps
            _out, err = self.build(expect=4)
            self.assertIn(".app", err)
        self.mac.apps = ["Shop.app"]
        for listing in ([], ["A.xcworkspace", "B.xcworkspace"], ["Pods.xcworkspace"]):
            self.mac.listing = listing
            self.assertIn("exactly one", self.build(expect=4)[1])
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("platform: ios", "platform: android"), encoding="utf-8")
        self.assertIn("ios app target", self.build(expect=4)[1])

    def test_a_failed_step_is_exit_4_with_its_name_the_copy_is_removed_and_the_hang_is_stopped(self):
        self.mac.step_codes["expo prebuild"] = 3
        self.mac.step_tail = "error: prebuild failed\n"
        _out, err = self.build(expect=4)
        self.assertIn("step expo prebuild failed (exit 3)", err)
        self.assertIn("error: prebuild failed", err)
        self.assertTrue([text for text in self.mac.removed if "deepqa-build-" in text])
        self.assertEqual(os.listdir(str(self.run_dir / "mobile")) if (self.run_dir / "mobile").is_dir() else [], [])
        self.mac.step_codes.clear()
        self.mac.step_codes["xcodebuild"] = 142                                                           # perl's alarm (SIGALRM) after the limit
        def slow():
            slow.now += 4000.0
            return slow.now
        slow.now = 0.0
        with mock.patch.object(build_app, "CLOCK", slow):
            self.mac.timeline.clear()
            _out, err = self.build(expect=124)
        self.assertIn("ran past its time limit", err)
        self.assertTrue([text for text in self.mac.stdin_of if "pkill" in text and "/deepqa-build-%s/" % self.run_id in text])      # what the step started is stopped, by the folder's exact name

    def test_the_preflight_names_what_the_mac_lacks_and_nothing_is_shipped(self):
        for facts, needle in (("xcode=0\nnode=1\npod=1\nflutter=0\nfree_kb=99999999\n", "xcodebuild does not answer"), ("xcode=1\nnode=0\npod=1\nflutter=0\nfree_kb=99999999\n", "node and npm"),
                              ("xcode=1\nnode=1\npod=0\nflutter=0\nfree_kb=99999999\n", "pod is not available"), ("xcode=1\nnode=1\npod=1\nflutter=0\nfree_kb=100\n", "free on the Mac")):
            self.mac.facts = facts
            _out, err = self.build(expect=4)
            self.assertIn(needle, err)
            self.assertFalse([e for e in self.mac.timeline if e[0] == "pipe"], needle)
        self.mac.facts = "xcode=1\nnode=1\npod=1\nflutter=0\nfree_kb=99999999\n"
        self.mac.sdks = "iOS SDKs:\n\tiOS 26.1\t-sdk iphoneos26.1\n"
        self.assertIn("lists no iOS Simulator SDK", self.build(expect=4)[1])

    def test_where_is_mac_never_local_and_a_lease_is_named_by_its_id(self):
        for value in ("local", "lease:x", "mac:", "mac:a b", "elsewhere"):
            self.assertEqual(self.call(build_app, "build-ios-simulator", "--run", self.run_id, "--where", value)[0], 2, value)
        self.assertEqual(self.mac.timeline, [])
        self.assertIsNone(build_app.parse_mac_where(None))
        self.assertIsNone(build_app.parse_mac_where("mac"))
        self.assertEqual(build_app.parse_mac_where("mac:lease-one"), "lease-one")

    def test_the_mac_of_the_devices_run_builds_when_there_is_one(self):
        self.plant_device()
        self.build()
        self.assertEqual(self.device().udid, CHOSEN)
        with mock.patch.dict(os.environ, {k: v for k, v in self.environ.items() if k != "DEEP_QA_MAC_SSH"}, clear=True):
            code, _out, err = self.call(build_app, "build-ios-simulator", "--run", self.run_id, environ={k: v for k, v in self.environ.items() if k != "DEEP_QA_MAC_SSH"})
        self.assertEqual(code, 4, err)                                                                    # the device's Mac is named by DEEP_QA_MAC_SSH: gone, so no host
        self.assertIn("DEEP_QA_MAC_SSH", err)

    def test_the_android_commands_stay_strict_about_their_app(self):
        # an iOS target whose id is also an Android applicationId is not an Android target
        self.assertEqual(devstate.ios_app(self.root, None), BUNDLE)
        with self.assertRaises(Stop) as caught:
            build_app.resolve_app(self.root, self.run_id, None)
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("no android app target", caught.exception.message)
        with self.assertRaises(Stop):
            build_app.resolve_app(self.root, self.run_id, "ios-app")
        apk = self.root / "app-debug.apk"
        apk.write_bytes(b"PK-apk")
        for args in (("preflight",), ("build-android-debug",), ("build-android-debug", "--apk", "app-debug.apk")):
            code, out, err = self.call(build_app, args[0], "--run", self.run_id, *args[1:])
            self.assertEqual(code, 4, (args, out, err))
            self.assertIn("no android app target", err)
            self.assertFalse((self.run_dir / "mobile" / build_app.APK_FILE).exists())
        self.assertEqual(self.mac.runs(), [])
        self.plant_device()                                                                              # and the device of an iOS run is not an Android device
        with self.assertRaises(Stop) as caught:
            build_app.resolve_app(self.root, self.run_id, None)
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("iOS simulator", caught.exception.message)
        self.assertEqual(self.call(build_app, "build-android-debug", "--run", self.run_id)[0], 4)
        self.assertFalse((self.run_dir / "mobile" / build_app.APK_FILE).exists())
        self.assertEqual(build_app.resolve_flow_app(self.root, self.run_id), BUNDLE)                    # only the flow check reads both
        devstate.remove(self.root, self.run_id)
        self.assertEqual(build_app.resolve_flow_app(self.root, self.run_id), BUNDLE)

    def test_a_flow_check_still_prefers_the_android_app_when_the_scope_has_one(self):
        both = SCOPE.replace("targets:\n", "targets:\n  - id: android-app\n    kind: app\n    match: com.example.droid\n    env: local\n    classes: [observe, mutate, active-scan]\n    platform: android\n    backends: []\n")
        (self.root / ".deep-qa/scope.yml").write_text(both, encoding="utf-8")
        self.assertEqual(build_app.resolve_flow_app(self.root, self.run_id), "com.example.droid")

    def test_the_android_build_still_finds_the_android_project(self):
        common.write_json_atomic(self.root / ".deep-qa/cache/surfaces.json", {"surfaces": [{"surface": "android", "framework": "native-android", "path": "app", "ids": {"android": BUNDLE}},
                                                                                       {"surface": "ios", "framework": "native-ios", "path": "ios", "ids": {"ios": BUNDLE}}]})
        android = build_app.find_project(self.root, BUNDLE, lambda rel: rel.endswith("gradlew"))
        self.assertEqual((android.framework, android.rel), ("native", "app"))
        ios = build_app.find_project(self.root, BUNDLE, lambda rel: False, "ios")
        self.assertEqual((ios.framework, ios.rel, ios.gradle_rel), ("native", "ios", None))

    def test_an_ipa_is_read_without_unpacking_it(self):
        path = self.root / "a.ipa"
        path.write_bytes(make_ipa())
        self.assertEqual(build_app.ipa_bundle_id(path), BUNDLE)
        path.write_bytes(make_ipa(binary=False))
        self.assertEqual(build_app.ipa_bundle_id(path), BUNDLE)
        for data in (b"PK-not-a-zip", b"", make_ipa(extra=("Payload/Other.app/Info.plist",)), make_ipa().replace(b"Info.plist", b"Info.xxxxx"), make_ipa(bundle="a b")):
            path.write_bytes(data)
            with self.assertRaises(Stop):
                build_app.ipa_bundle_id(path)


class ScriptsKeepTheirStdin(Base):
    """A script reaches the Mac as `/bin/bash -s`, which reads the rest of it from the same pipe: a child that reads standard input would swallow the lines after it (the tail of the log,
    the exit code). Run for real, with children that do read it."""

    def machine(self):
        host = kvm.Host("DEEP_QA_MAC_SSH", None, [], MAC)
        return build_app.MacMachine(self.root, self.run_id, host, None, self.environ, LOCK, [])

    def bash(self, text, home, path=None):
        env = {"HOME": str(home), "PATH": path or os.environ["PATH"], "LANG": "C"}
        return subprocess.run(["bash", "-s"], input=text, capture_output=True, text=True, timeout=60, env=env, cwd="/")

    def test_a_step_whose_child_reads_standard_input_still_reports_its_tail_and_its_exit_code(self):
        machine = self.machine()
        home = make_project(self, {})
        (home / machine.rdir / "sub").mkdir(parents=True)
        step = build_app.Step("demo", ("sh", "-c", "cat > /dev/null; echo child-ran; exit 7"), "sub", 30)
        done = self.bash(machine.step_script(step), home)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (7, "child-ran\n--- the lines of the log that name an error\n", ""))
        self.assertIn("< /dev/null", machine.step_script(step))
        broken = self.bash(machine.step_script(step).replace(" < /dev/null", ""), home)                 # the control: without the redirect the lines after the child are gone
        self.assertNotEqual((broken.returncode, broken.stdout), (7, "child-ran\n--- the lines of the log that name an error\n"))
        ok = self.bash(machine.step_script(build_app.Step("demo", ("sh", "-c", "cat > /dev/null; echo fine"), "sub", 30)), home)
        self.assertEqual((ok.returncode, ok.stdout), (0, "fine\n"))
        self.assertEqual(self.bash(machine.step_script(build_app.Step("demo", ("true",), "missing", 30)), home).returncode, 97)

    def test_the_mac_picks_the_first_expo_that_stays_inside_the_copy_and_never_one_a_link_took_out(self):        # plan 6 minors M2 (X6)
        machine = self.machine()
        home = make_project(self, {})
        outside = make_project(self, {"expo": "#!/bin/sh\necho outside\n"})
        (outside / "expo").chmod(0o755)
        copy = home / machine.rdir
        (copy / "apps/shop/node_modules/.bin").mkdir(parents=True)
        (copy / "node_modules/.bin").mkdir(parents=True)
        (copy / "node_modules/.bin/expo").write_text("#!/bin/sh\necho root\n")
        (copy / "node_modules/.bin/expo").chmod(0o755)
        (copy / "apps/shop/node_modules/.bin/expo").symlink_to(outside / "expo")                          # the project's own place holds a link that leaves the copy
        step = build_app.Step("expo prebuild", ("node_modules/.bin/expo", "prebuild"), "apps/shop", 30, (), ("node_modules/.bin/expo", "../../node_modules/.bin/expo"))
        done = self.bash(machine.step_script(step), home)
        self.assertEqual((done.returncode, done.stdout), (0, "root\n"), done.stderr)                       # the second place, inside the copy
        (copy / "node_modules/.bin/expo").unlink()
        (copy / "node_modules/.bin/expo").symlink_to(outside / "expo")                                    # the hoisted one leaves the copy too
        (copy / "apps/shop/node_modules/.bin/expo").unlink()                                              # and the project's own place is empty: nothing is accepted, the first place is run and fails as it always did
        done = self.bash(machine.step_script(step), home)
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("outside", done.stdout)

    def test_the_ios_step_script_passes_the_variables_quoted_with_shlex(self):                          # plan 6, B2: a value holds `&`, `;` and `?`, which the shell would read
        machine = self.machine()
        value = "a?b=1&c=2;d~e%20f,g+h@i"
        step = build_app.Step("demo", ("env",), "sub", 30, (("EXPO_PUBLIC_A", value), ("EXPO_PUBLIC_B", "plain")))
        script = machine.step_script(step)
        self.assertIn(" " + shlex.quote("EXPO_PUBLIC_A=" + value) + " ", script)
        home = make_project(self, {})
        (home / machine.rdir / "sub").mkdir(parents=True)
        done = self.bash(script, home)
        lines = done.stdout.split("\n")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("EXPO_PUBLIC_A=" + value, lines)                                                    # the shell ran nothing of the value and passed it whole
        self.assertIn("EXPO_PUBLIC_B=plain", lines)

    def test_a_failed_step_also_names_the_error_lines_of_its_log_and_a_good_one_does_not(self):               # live run, Task 16: the tail alone ended in notes
        machine = self.machine()
        home = make_project(self, {})
        (home / machine.rdir / "sub").mkdir(parents=True)
        noisy = "echo '    export CLANG_WARN_OBJC_ROOT_CLASS=YES_ERROR'; echo 'note: a run script will run: error: not'; i=0; while [ $i -lt 400 ]; do echo note-line-$i; i=$((i+1)); done; echo 'x.swift:3:1: error: cannot find boom in scope'; i=0; while [ $i -lt 400 ]; do echo trailing-note-$i; i=$((i+1)); done; exit 65"
        done = self.bash(machine.step_script(build_app.Step("demo", ("sh", "-c", noisy), "sub", 30)), home)
        self.assertEqual(done.returncode, 65)
        self.assertIn("--- the lines of the log that name an error\nx.swift:3:1: error: cannot find boom in scope\n", done.stdout)
        self.assertNotIn("export CLANG", done.stdout.split("name an error", 1)[1])                   # settings that happen to end in ERROR and notes are not error lines
        self.assertNotIn("note: a run script", done.stdout.split("name an error", 1)[1])
        ok = self.bash(machine.step_script(build_app.Step("demo", ("sh", "-c", "echo 'a: error: not a failure'"), "sub", 30)), home)
        self.assertEqual((ok.returncode, "name an error" in ok.stdout), (0, False))

    def test_every_other_script_of_the_build_runs_to_its_end_with_commands_that_read_standard_input(self):
        machine = self.machine()
        stubs = make_project(self, {})
        home = make_project(self, {})
        (home / machine.rdir / "ios").mkdir(parents=True)
        for name in ("xcodebuild", "plutil", "flutter", "shasum", "pkill", "ditto", "zip"):
            stub = stubs / name
            stub.write_text("#!/bin/sh\ncat > /dev/null\necho stub-%s\n" % name, encoding="utf-8")
            stub.chmod(0o755)
        path = "%s:%s" % (stubs, os.environ["PATH"])
        seen = []
        machine.script = lambda text, timeout: seen.append(text) or (0, "")
        for call in (machine.facts, lambda: machine.has_file("Podfile"), lambda: machine.listing("ios"), lambda: machine.app_names("ios"), lambda: machine.bundle_id("ios", "Shop.app"),
                     lambda: machine.package("ios", "Shop.app"), machine.sha256, machine.flutter_version, machine.kill_build, machine.remove):
            try:
                call()
            except Stop:
                pass                                                  # the canned answer is empty: only the script's text matters here
        self.assertEqual(len(seen), 10)
        for text in seen:
            body = text.replace("/usr/bin/zip", str(stubs / "zip"))
            if "exit 0" in body:
                body = body.replace("exit 0", "")
            done = self.bash(body + "echo END\n", home, path)
            self.assertTrue(done.stdout.rstrip().endswith("END"), (text, done.stdout, done.stderr))     # the last line ran: nothing after a child was swallowed
        for external in ("xcodebuild -version", "ditto --", "-qry", "plutil -extract", "--version --machine", "shasum -a 256", "pkill -u"):
            for text in seen:
                for line in text.splitlines():
                    if external in line:
                        self.assertIn("/dev/null", line.split(external, 1)[1] if external != "xcodebuild -version" else line, line)


# ---------------------------------------------------------------- Maestro on the Mac

class MaestroOnMac(Guarded):
    def setUp(self):
        super().setUp()
        self.steps = []
        self.write_flow()
        report = (FIXTURES / "maestro/report.xml").read_text(encoding="utf-8")
        self.mac.maestro_tar = make_tar({"./report.xml": report.encode("utf-8"), "./artifacts/2026-12-12_120000/login/commands.json": b"[]",
                                         "./artifacts/2026-12-12_120000/login/logs/maestro.log": b"maestro finished\n"})
        patcher = mock.patch.object(maestro_cmd, "RUN", self.step)
        patcher.start()
        self.addCleanup(patcher.stop)

    def step(self, argv, env, cwd, timeout, log):
        argv = [str(w) for w in argv]
        self.steps.append((argv, dict(env)))
        Path(log).write_text("maestro finished\n", encoding="utf-8")
        return 0

    def test_a_guard_refusal_on_the_mac_path_prints_the_guards_reason(self):                          # plan 6 pilot gap g12 (iOS)
        def refused(argv, env, cwd, timeout, log):
            Path(log).write_text(json.dumps({"verdict": "deny", "reason": "argv-out-of-scope", "argument": "elsewhere.example.test"}) + "\n", encoding="utf-8")
            return 125
        with mock.patch.object(maestro_cmd, "RUN", refused):
            code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        self.assertEqual(code, 125, out + err)
        self.assertIn("the guard refused it: argv-out-of-scope", err)
        self.assertIn("argument=elsewhere.example.test", err)

    def test_a_failed_flow_run_prints_the_failing_flows_and_why_on_the_mac(self):                       # plan 6 pilot gap g22 (iOS)
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        self.assertEqual(code, 0, out + err)
        summary = json.loads(out)
        self.assertEqual([f["flow"] for f in summary["failures"]], ["checkout", "profile", "settings", "sync"])        # login passed in the fixture report
        self.assertIn("Element not found: Text matching regex: Profile", [f["why"] for f in summary["failures"]])
        self.assertNotIn("every flow failed", err)                                                         # one flow passed: no warning
        every = ("<testsuites><testsuite><testcase name='login' status='ERROR'><failure>App crashed at launch</failure></testcase>"
                 "<testcase name='home' status='ERROR'><failure>Element not found: Text matching regex: Home</failure></testcase></testsuite></testsuites>")
        self.mac.maestro_tar = make_tar({"./report.xml": every.encode("utf-8")})
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        self.assertEqual(code, 0, out + err)
        self.assertEqual([f["flow"] for f in json.loads(out)["failures"]], ["login", "home"])
        self.assertIn("every flow failed: if the app does not open, read the simulator log of the app (xcrun simctl spawn <udid> log show --last 10m) on the Mac", err)
        green = "<testsuites><testsuite><testcase name='login' status='SUCCESS'/></testsuite></testsuites>"
        self.mac.maestro_tar = make_tar({"./report.xml": green.encode("utf-8")})
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("failures", json.loads(out))
        self.assertNotIn("every flow failed", err)

    def test_maestro_on_the_mac_targets_the_simulator_udid_and_fetches_junit(self):
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "alice", "--where", "mac")
        self.assertEqual(code, 0, out + err)
        argv, env = self.steps[0]
        command = argv[argv.index("--") + 1:]
        self.assertEqual(argv[argv.index("--surface") + 1], "ios")
        self.assertEqual(argv[argv.index("--class") + 1], "mutate")
        self.assertEqual(command[0], "ssh")
        remote = unwrap(command[-1])
        self.assertEqual(remote[:2], [".", "./deepqa-maestro-%s-1/env.sh" % self.run_id])                  # the environment file is sourced, then Maestro replaces the shell
        self.assertEqual(remote[2:4], ["&&", "exec"])
        maestro = remote[4]
        self.assertTrue(maestro.endswith("maestro/bin/maestro"), maestro)
        self.assertFalse(os.path.isabs(maestro))                                                          # relative to the login's home on the Mac
        self.assertIn("darwin", json.dumps(LOCK["tools"]["maestro"]["assets"]))
        tail = remote[5:]
        self.assertEqual(tail[:4], ["--device", CHOSEN, "test", "--format"])                              # the global --device comes before `test`
        self.assertEqual(tail[tail.index("--format") + 1], "junit")
        for option in ("--output", "--test-output-dir", "--debug-output"):
            self.assertTrue(tail[tail.index(option) + 1].startswith("deepqa-maestro-%s-1/" % self.run_id), option)
        self.assertEqual(tail[-1], "deepqa-maestro-%s-1/flows/login.yaml" % self.run_id)
        for word in ("--analyze", "-e", "--shard-all"):
            self.assertNotIn(word, tail)
        # the report and the artifacts come back into the run's folder, and the run's folder on the Mac is removed
        folder = self.run_dir / "mobile/maestro/1"
        self.assertTrue((folder / "report.xml").is_file())
        self.assertTrue((folder / "artifacts/2026-12-12_120000/login/logs/maestro.log").is_file())
        self.assertFalse((folder / maestro_cmd.FETCH_NAME).exists())
        summary = json.loads(out)
        self.assertEqual((summary["tool"], summary["where"]), ("maestro", "mac"))
        removals = [w for w in self.mac.remotes() if w[:3] == ["rm", "-rf", "--"]]
        self.assertEqual(removals[-1][3], "deepqa-maestro-%s-1" % self.run_id)
        notes = [json.loads(line) for line in (self.run_dir / "ledger.jsonl").read_text().splitlines() if '"scanner"' in line] if (self.run_dir / "ledger.jsonl").exists() else []
        self.assertTrue(all(n.get("surface", "ios") == "ios" for n in notes))

    def test_the_role_values_reach_the_mac_only_through_a_private_file(self):
        self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "alice", "--where", "mac")
        everything = json.dumps([e[1:3] if e[0] == "pipe" else e[1] for e in self.mac.timeline if e[0] in ("run", "pipe", "fetch", "spawn")] + self.steps)    # the argv of every process: standard input is the file's way in
        for value in (USER_VALUE, SECRET_VALUE):
            self.assertNotIn(value, everything)                                                           # no argv, no environment of a process here
        env_text = [t for t in self.mac.stdin_of if "export MAESTRO_PASSWORD" in t]
        self.assertEqual(len(env_text), 1)
        self.assertIn("export MAESTRO_PASSWORD=%s" % shlex.quote(SECRET_VALUE), env_text[0])
        self.assertIn("export MAESTRO_CLI_NO_ANALYTICS=1", env_text[0])
        self.assertIn("export JAVA_HOME=\"$HOME/.cache/deep-qa/tools/temurin-jdk/", env_text[0])
        self.assertIn("Contents/Home", env_text[0])
        blob = [shlex.split(argv[-1])[2] for argv in self.mac.runs() if argv[0] == "ssh" and argv[-1].startswith("/bin/sh -c 'umask 077")]
        self.assertTrue(blob and "mkdir -m 0700" in blob[0] and "cat > " in blob[0])                       # the folder is private and the file is made under umask 077
        for text in (self.everything_written(), (self.run_dir / "mobile/maestro/1/run.log").read_text(encoding="utf-8")):
            for value in (USER_VALUE, SECRET_VALUE):
                self.assertNotIn(value, text)

    def test_a_flow_that_typed_a_role_value_keeps_no_image(self):
        self.mac.maestro_tar = make_tar({"./report.xml": (FIXTURES / "maestro/report.xml").read_bytes(), "./artifacts/t/login/screenshots/step-001.png": b"\x89PNG secret on screen"})
        self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--role", "alice", "--where", "mac")
        self.assertEqual(list((self.run_dir / "mobile/maestro/1").rglob("*.png")), [])

    def test_a_tar_from_the_mac_that_leaves_its_folder_is_refused_and_the_run_still_ends_cleanly(self):
        link = tarfile.TarInfo("./artifacts/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        self.mac.maestro_tar = make_tar({"../escape.txt": b"x"}, [(link, None)])
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        summary = json.loads(out)
        self.assertEqual(summary["status"], "failed", out + err)                                         # no report was reached: a failed run, never a pass
        self.assertIn("nothing could be fetched", summary["error"])
        self.assertFalse((self.run_dir / "mobile/maestro/escape.txt").exists())
        self.assertFalse((self.run_dir / "mobile/maestro/1/report.xml").exists())
        self.assertTrue([w for w in self.mac.remotes() if w[:3] == ["rm", "-rf", "--"]])                   # the Mac's folder is removed anyway

    def test_a_flow_is_checked_against_the_ios_bundle_id_with_or_without_a_simulator(self):
        for planted in (True, False):
            if not planted:
                devstate.remove(self.root, self.run_id)
            code, out, err = self.call(maestro_cmd, "check", "--run", self.run_id, "--flow", "flows/login.yaml")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(json.loads(out)["flow"], "login")
        self.write_flow([{"appId": OTHER, "name": "login"}, ["launchApp"]])
        self.assertEqual(self.call(maestro_cmd, "check", "--run", self.run_id, "--flow", "flows/login.yaml")[0], 4)

    def run_fetching(self, data):
        self.mac.maestro_tar = data
        code, out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        folder = self.run_dir / "mobile/maestro/1"
        self.assertEqual(code, 0, out + err)                                                          # an allowed exit code, never a traceback (exit 1)
        summary = json.loads(out)
        self.assertEqual(summary["status"], "failed", out)                                           # the run's record is written, and it is a failed run, never a pass
        self.assertIn("nothing could be fetched", summary["error"])
        for name in (maestro_cmd.FETCH_NAME, maestro_cmd.UNPACKED, "report.xml", "artifacts"):         # nothing of a bad tar is kept, and no temporary file is left
            self.assertFalse((folder / name).exists(), name)
        self.assertTrue([w for w in self.mac.remotes() if w[:3] == ["rm", "-rf", "--"]])
        return err

    def test_the_fetch_is_bounded_on_the_mac_and_a_larger_stream_is_refused(self):
        report = (FIXTURES / "maestro/report.xml").read_bytes()
        with mock.patch.object(macssh, "FETCH_LIMIT", 600):
            err = self.run_fetching(make_tar({"./report.xml": report, "./artifacts/video.mp4": b"v" * 4000}))
        self.assertIn("size limit of the fetch", err)
        fetches = [e[1] for e in self.mac.timeline if e[0] == "fetch"]
        self.assertEqual(len(fetches), 1)
        line = shlex.split(fetches[0][-1])[2]
        self.assertIn("| head -c %d" % 601, line)                                                    # the remote stream stops one byte past the limit
        self.assertTrue(line.startswith("tar -c -f - --exclude ./env.sh --exclude ./flows -C deepqa-maestro-%s-1 ." % self.run_id))

    def test_an_empty_a_truncated_or_a_mid_member_tar_is_a_failed_run_and_keeps_nothing(self):
        report = (FIXTURES / "maestro/report.xml").read_bytes()
        whole = make_tar({"./report.xml": report, "./artifacts/big.bin": b"b" * 9000})
        for label, data in (("empty", b""), ("a header only", whole[:300]), ("cut inside a member", whole[:512 + -(-len(report) // 512) * 512 + 512 + 3000]), ("garbage", b"not a tar at all" * 100)):
            with self.subTest(label):
                self.mac.timeline.clear()
                shutil.rmtree(str(self.run_dir / "mobile/maestro"), ignore_errors=True)
                err = self.run_fetching(data)
                self.assertIn("unpack check", err)
                self.assertIn("not a readable tar", err)

    def test_a_tar_with_a_name_the_run_already_has_is_refused_whole(self):
        err = self.run_fetching(make_tar({"./report.xml": (FIXTURES / "maestro/report.xml").read_bytes(), "./typed.json": b"{}"}))
        self.assertIn("has already", err)
        self.assertEqual(json.loads((self.run_dir / "mobile/maestro/1/typed.json").read_text())["schema"], "deep-qa/maestro-typed@1")           # the run's own file is not replaced

    def test_where_mac_is_for_a_simulator_only(self):
        self.plant_device(backend="local-kvm", serial="emulator-5554", api=35, adb_server=5037, ssh=None, udid=None)
        self.assertEqual(self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")[0], 2)
        self.assertEqual(self.mac.runs(), [])

    def test_a_flow_of_another_app_is_refused_on_ios_as_on_android(self):
        self.write_flow([{"appId": OTHER, "name": "login"}, ["launchApp"]])
        code, _out, err = self.call(maestro_cmd, "test", "--run", self.run_id, "--flow", "flows/login.yaml", "--where", "mac")
        self.assertEqual(code, 4, err)
        self.assertIn("another app", err)
        self.assertEqual(self.steps, [])
        self.assertEqual([e for e in self.mac.timeline if e[0] == "pipe"], [])                           # nothing was copied to the Mac

    def test_install_reads_the_bundle_id_again_on_the_mac_and_installs_nothing_of_another_app(self):
        self.build_ios()
        self.mac.timeline.clear()
        code, out, err = self.call(maestro_cmd, "install", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        place = "%s/Shop.app" % (macssh.FOLDER % self.run_id)
        remotes = self.mac.remotes()
        self.assertEqual(remotes[0], ["plutil", "-extract", "CFBundleIdentifier", "raw", "-o", "-", place + "/Info.plist"])
        guarded = [argv for argv in self.mac.runs() if "qa_guard.py" in " ".join(argv[:3])]
        self.assertEqual(len(guarded), 1)
        self.assertEqual(unwrap(guarded[0][-1]), ["xcrun", "simctl", "install", CHOSEN, place])
        self.mac.plutil = OTHER
        self.mac.timeline.clear()
        code, _out, err = self.call(maestro_cmd, "install", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertEqual([argv for argv in self.mac.runs() if "qa_guard.py" in " ".join(argv[:3])], [])
        self.build_ios(bundle=OTHER)
        self.assertEqual(self.call(maestro_cmd, "install", "--run", self.run_id)[0], 4)
        self.assertEqual(self.call(maestro_cmd, "install", "--run", self.run_id, "--apk", "x.apk")[0], 2)

    def test_install_refuses_a_record_that_names_another_place(self):
        self.build_ios()
        record = json.loads((self.run_dir / "mobile" / build_app.IOS_RESULT_FILE).read_text())
        for place in ("/Applications/Safari.app", "deepqa-ios-other/Shop.app", "%s/../x.app" % (macssh.FOLDER % self.run_id), "%s/a b;rm.app" % (macssh.FOLDER % self.run_id), None):
            common.write_json_atomic(self.run_dir / "mobile" / build_app.IOS_RESULT_FILE, {**record, "app_on_mac": place})
            self.assertEqual(self.call(maestro_cmd, "install", "--run", self.run_id)[0], 5, place)
        self.assertEqual([argv for argv in self.mac.runs() if "qa_guard.py" in " ".join(argv[:3])], [])

    def test_install_without_a_build_says_so(self):
        code, _out, err = self.call(maestro_cmd, "install", "--run", self.run_id)
        self.assertEqual(code, 4, err)
        self.assertIn("build-ios-simulator", err)


# ---------------------------------------------------------------- what comes back from the Mac

class Untar(unittest.TestCase):
    def unpack(self, data):
        folder = make_project(self, {})
        archive = folder / "in.tar"
        archive.write_bytes(data)
        target = folder / "out"
        target.mkdir()
        return target, lambda **kw: macssh.safe_untar(archive, target, **kw)

    def test_regular_files_and_folders_are_unpacked_new(self):
        target, run = self.unpack(make_tar({"./report.xml": b"<x/>", "artifacts/a/b.txt": b"b"}))
        self.assertEqual(run(), 2)
        self.assertEqual((target / "report.xml").read_bytes(), b"<x/>")
        self.assertEqual((target / "artifacts/a/b.txt").read_bytes(), b"b")
        self.assertEqual(os.stat(str(target / "report.xml")).st_mode & 0o777, 0o600)

    def test_everything_else_is_refused(self):
        def special(kind, name="x", link="/etc/passwd"):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = link
            return (info, None)
        for label, data in (("a parent folder", make_tar({"../x": b"x"})), ("an absolute name", make_tar({"/" + "etc/x": b"x"})), ("a nested parent", make_tar({"a/../../x": b"x"})),
                            ("a symbolic link", make_tar({}, [special(tarfile.SYMTYPE)])), ("a hard link", make_tar({}, [special(tarfile.LNKTYPE, link="report.xml")])),
                            ("a device", make_tar({}, [special(tarfile.CHRTYPE)])), ("a fifo", make_tar({}, [special(tarfile.FIFOTYPE)])), ("a backslash", make_tar({"a\\b": b"x"}))):
            target, run = self.unpack(data)
            with self.assertRaises(Stop, msg=label):
                run()
            self.assertEqual(list(target.rglob("*")) if label != "a nested parent" else [], [] if label != "a nested parent" else [], label)
        target, run = self.unpack(make_tar({"a": b"1", "b": b"2", "c": b"3"}))
        with self.assertRaises(Stop):
            run(max_members=2)
        target, run = self.unpack(make_tar({"a": b"12345"}))
        with self.assertRaises(Stop):
            run(max_bytes=4)

    def test_a_damaged_tar_is_a_stop_and_never_a_tarfile_error(self):
        whole = make_tar({"a": b"1" * 9000})
        for data in (b"", b"x" * 20, whole[:700], whole[:512 + 3000]):
            target, run = self.unpack(data)
            with self.assertRaises(Stop) as caught:
                run()
            self.assertEqual(caught.exception.code, 4)
            self.assertIn("not a readable tar", caught.exception.message)

    def test_a_file_that_is_there_is_never_written_through(self):
        target, run = self.unpack(make_tar({"report.xml": b"new"}))
        outside = target.parent / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        os.symlink(str(outside), str(target / "report.xml"))
        with self.assertRaises((Stop, OSError)):
            run()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")


# ---------------------------------------------------------------- the doctor

class DoctorMac(unittest.TestCase):
    def run_doctor(self, environ, probe=True, ssh=(0, DEVICES_TEXT)):
        calls = []

        def runner(argv):
            calls.append(list(argv))
            if argv[0] == "ssh":
                return ssh
            return 127, ""
        result = doctor.run_checks(make_project(self, {}), environ, which=lambda name: None, runner=runner, host=doctor.Host("Linux", "n/a", 100.0, 16.0),
                                   skills_dir=make_project(self, {}), probe=probe, surfaces=set())
        return result, calls

    def test_doctor_reports_ios_backends_static_mac_ssh_and_never_the_host(self):
        result, calls = self.run_doctor({"DEEP_QA_MAC_SSH": MAC})
        ios = result["capabilities"]["ios"]
        self.assertEqual((ios["status"], ios["backends"]), ("ok", ["static", "mac-ssh"]))
        self.assertEqual(result["checks"]["mac_ios"]["status"], "ok")
        self.assertIn("3 iOS runtime(s) and 10 iPhone simulator(s)", result["checks"]["mac_ios"]["detail"])
        mac_calls = [c for c in calls if c[0] == "ssh" and c[-1] == doctor.MAC_IOS_COMMAND]
        self.assertEqual(len(mac_calls), 1)
        self.assertEqual(mac_calls[0][-3], "--")
        self.assertEqual(mac_calls[0][-2], MAC)                                                           # the target only after `--`
        self.assertEqual(shlex.split(doctor.MAC_IOS_COMMAND), ["/bin/sh", "-c", "xcrun simctl list devices available -j"])
        for text in (json.dumps(result), doctor.render_text(result)):
            for secret in ("mac.example.test", "tester"):
                self.assertNotIn(secret, text)
        without = self.run_doctor({})[0]
        self.assertEqual((without["capabilities"]["ios"]["status"], without["capabilities"]["ios"]["backends"]), ("limited", ["static"]))
        self.assertEqual((without["checks"]["mac_ios"]["status"], without["checks"]["mac_ssh"]["status"]), ("missing", "missing"))

    def test_without_probe_the_mac_is_set_and_not_asked(self):
        result, calls = self.run_doctor({"DEEP_QA_MAC_SSH": MAC}, probe=False)
        self.assertEqual(result["checks"]["mac_ios"]["detail"], "set, not probed (use --probe)")
        self.assertEqual([c for c in calls if c[0] == "ssh"], [])
        self.assertEqual(result["capabilities"]["ios"]["backends"], ["static", "mac-ssh"])

    def test_a_mac_that_has_no_simulator_is_not_a_backend(self):
        for ssh, needle in (((255, ""), "exit 255"), ((0, ""), "no iOS simulator runtime"), ((0, json.dumps({"devices": {}})), "no iOS simulator runtime"),
                            ((0, json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-26-2": [{"name": "iPad Air", "udid": "1"}]}})), "no iPhone simulator")):
            with self.subTest(needle):
                result, _calls = self.run_doctor({"DEEP_QA_MAC_SSH": MAC}, ssh=ssh)
                self.assertEqual(result["checks"]["mac_ios"]["status"], "fail")
                self.assertIn(needle, result["checks"]["mac_ios"]["detail"])
                self.assertEqual(result["capabilities"]["ios"]["backends"], ["static"])
                self.assertNotIn("mac.example.test", json.dumps(result))

    def test_the_check_ids_name_the_new_row(self):
        self.assertEqual(doctor.CHECK_IDS[doctor.CHECK_IDS.index("mac_ssh") + 1], "mac_ios")
        self.assertEqual(tuple(self.run_doctor({})[0]["checks"]), doctor.CHECK_IDS)


# ---------------------------------------------------------------- the darwin pins

class DarwinPins(unittest.TestCase):
    PLATFORMS = ("linux-x86_64", "linux-aarch64", "darwin-arm64")
    TOOLS = ("temurin-jdk", "maestro")

    def lock(self):
        return copy.deepcopy(LOCK)

    def test_darwin_assets_are_checked_like_linux_ones(self):
        for name in self.TOOLS:
            entry = LOCK["tools"][name]
            self.assertIn("ios", entry["surfaces"], name)
            self.assertEqual(sorted(entry["assets"]), sorted(self.PLATFORMS), name)
            for key in self.PLATFORMS:
                asset = entry["assets"][key]
                self.assertRegex(asset["sha256"], r"^[0-9a-f]{64}$", (name, key))
                self.assertIn(asset["sha256_source"], ("recorded", "vendor"), (name, key))
                self.assertIn(asset["archive"], ("tar.gz", "zip"), (name, key))
                self.assertTrue(asset["url"].startswith("https://github.com/"), (name, key))
        jdk = LOCK["tools"]["temurin-jdk"]
        self.assertEqual(jdk["assets"]["darwin-arm64"]["url"], "https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.21.1%2B2/OpenJDK17U-jdk_aarch64_mac_hotspot_17.0.21.1_2.tar.gz")
        self.assertEqual(jdk["assets"]["darwin-arm64"]["sha256"], "2a88ccb044a8fb00957be93245da6357c11b55717511509d147cbcc5d93b2109")      # Adoptium's API, 2026-12-12
        self.assertEqual(jdk["assets"]["darwin-arm64"]["path"], jdk["assets"]["linux-x86_64"]["path"])
        self.assertEqual(jdk["bins"]["java"]["darwin-arm64"], "Contents/Home/bin/java")                                                       # a Mac's JDK is a bundle
        maestro = LOCK["tools"]["maestro"]
        self.assertEqual({k: maestro["assets"][k]["sha256"] for k in self.PLATFORMS}, {k: "ccc536679ed35e3a84b7e9e5c364f2371204c291fb331fec8c00e3e496dda5ff" for k in self.PLATFORMS})
        self.assertEqual(len({maestro["assets"][k]["url"] for k in self.PLATFORMS}), 1)                                                      # one archive for every platform
        base = {"DEEP_QA_TOOLS_DIR": "/__tools__"}
        self.assertTrue(str(provision.java_home(LOCK, base, "darwin-arm64")).endswith("jdk-17.0.21.1+2/Contents/Home"))
        self.assertTrue(str(provision.java_home(LOCK, base, "linux-x86_64")).endswith("jdk-17.0.21.1+2"))
        self.assertEqual(provision.release_target("maestro", LOCK, base, "darwin-arm64"), provision.release_target("maestro", LOCK, base, "linux-x86_64"))

    def test_the_lock_check_refuses_the_same_faults_for_every_platform(self):
        faults = {"a short digest": lambda a: a.update(sha256="a" * 63), "no digest": lambda a: a.pop("sha256"), "an upper case digest": lambda a: a.update(sha256="A" * 64),
                  "an unknown archive kind": lambda a: a.update(archive="rar"), "an unsafe path": lambda a: a.update(path="../x"), "a missing path": lambda a: a.pop("path")}
        for name in ("temurin-jdk",):
            for key in self.PLATFORMS:
                for label, fault in faults.items():
                    lock = self.lock()
                    fault(lock["tools"][name]["assets"][key])
                    with self.assertRaises(provision.IntegrityError, msg=(name, key, label)):
                        provision._check_release_entry(name, lock["tools"][name])
        for key in self.PLATFORMS:                                                                       # an archive for every platform: one platform may not differ
            for field, value in (("url", "https://example.test/maestro.zip"), ("sha256", "b" * 64), ("path", "other")):
                lock = self.lock()
                lock["tools"]["maestro"]["assets"][key][field] = value
                with self.assertRaises(provision.IntegrityError, msg=(key, field)):
                    provision._check_release_entry("maestro", lock["tools"]["maestro"])
        lock = self.lock()                                                                               # a Mac build is pinned only for a tool that serves iOS
        lock["tools"]["temurin-jdk"]["surfaces"] = ["android"]
        with self.assertRaises(provision.IntegrityError):
            provision._check_release_entry("temurin-jdk", lock["tools"]["temurin-jdk"])
        lock = self.lock()
        del lock["tools"]["temurin-jdk"]["assets"]["linux-aarch64"]                                       # both Linux platforms are required: the Mac's is the optional one
        with self.assertRaises(provision.IntegrityError):
            provision._check_release_entry("temurin-jdk", lock["tools"]["temurin-jdk"])
        lock = self.lock()
        del lock["tools"]["temurin-jdk"]["assets"]["darwin-arm64"]
        provision._check_release_entry("temurin-jdk", lock["tools"]["temurin-jdk"])

    def test_the_download_is_verified_against_the_pinned_digest_on_a_mac_as_on_linux(self):
        from test_provision import make_zip
        listing = {"jdk-17.0.21.1+2/Contents/Home/bin/java": (b"#!/bin/sh\n", 0o755), "jdk-17.0.21.1+2/Contents/Home/release": (b'JAVA_VERSION="17.0.21"\n', 0o644)}
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            for name, (data, mode) in listing.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), mode
                bundle.addfile(info, io.BytesIO(data))
        data = buffer.getvalue()
        lock = self.lock()
        for asset in lock["tools"]["temurin-jdk"]["assets"].values():
            asset["sha256"] = hashlib.sha256(data).hexdigest()
        tools_dir = make_project(self, {})
        env = {"DEEP_QA_TOOLS_DIR": str(tools_dir)}
        served = []

        def fake(url, dest, limit):
            served.append(url)
            dest.write_bytes(data)
        mac = (mock.patch.object(provision.platform, "system", lambda: "Darwin"), mock.patch.object(provision.platform, "machine", lambda: "arm64"))
        with mock.patch.object(provision, "DOWNLOAD", fake), mock.patch.object(provision, "load_lock", lambda *a, **k: lock), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            with mac[0], mac[1]:
                self.assertEqual(provision.main(["install", "--tool", "temurin-jdk", "--yes"], environ=env), 0)
                self.assertEqual(served, [lock["tools"]["temurin-jdk"]["assets"]["darwin-arm64"]["url"]])
                self.assertTrue(provision.bin_path("temurin-jdk", "java", lock, env).as_posix().endswith("Contents/Home/bin/java"))
            lock["tools"]["temurin-jdk"]["assets"]["darwin-arm64"]["sha256"] = "c" * 64                  # a download that is not the pinned one is refused, as on Linux
            shutil.rmtree(str(tools_dir / "temurin-jdk"), ignore_errors=True)
            with mac[0], mac[1]:
                self.assertEqual(provision.main(["install", "--tool", "temurin-jdk", "--yes"], environ=env), 5)
            self.assertFalse((tools_dir / "temurin-jdk").exists() and any((tools_dir / "temurin-jdk").rglob("java")))

    def test_the_mac_toolchain_is_the_darwin_one_under_the_logins_home(self):
        env = macssh.tools_env(LOCK)
        self.assertTrue(env["JAVA_HOME"].startswith(kvm.HOME_MARK + "/") and env["JAVA_HOME"].endswith("jdk-17.0.21.1+2/Contents/Home"), env["JAVA_HOME"])
        self.assertTrue(env["MAESTRO"].endswith("maestro/maestro/bin/maestro") or env["MAESTRO"].endswith("/bin/maestro"), env["MAESTRO"])
        self.assertEqual(env["MAESTRO_CLI_NO_ANALYTICS"], "1")
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertEqual(maestro_cmd.mac_maestro_path(LOCK), env["MAESTRO"].replace(kvm.HOME_MARK + "/", ""))
        text = maestro_cmd.mac_env_text(LOCK, {"MAESTRO_USERNAME": "it's me"})
        self.assertIn("export MAESTRO_USERNAME='it'\"'\"'s me'", text)
        self.assertTrue(text.endswith("\n"))


# ---------------------------------------------------------------- the hop: the Mac dials the Docker host that runs the sandbox (plan 6, B7)

def forward(port):
    """The `-L` word of one forward: the loopback port is the same on the Mac and on the Docker host."""
    return "127.0.0.1:%d:127.0.0.1:%d" % (port, port)


HOP_PUBLIC = (HOP_FIXTURES / "hop_ed25519.pub").read_text()
HOP_BLOB = HOP_PUBLIC.split()[1]
HOST_BLOB = (HOP_FIXTURES / "lease_known_hosts").read_text().split()[2]
PRIVATE_MARK = "PRIVATE KEY OF THE MAC"
HOP_STUBS = {
    "nc": '#!/bin/sh\necho "nc $*" >> "$HOP_STATE/nc.log"\n[ -f "$HOP_STATE/no_reach" ] && exit 1\nexit 0\n',
    "ssh-keygen": ('#!/bin/sh\necho "ssh-keygen $*" >> "$HOP_STATE/keygen.log"\n[ -f "$HOP_STATE/keygen_fail" ] && exit 1\n'
                   'while [ $# -gt 0 ]; do case "$1" in -f) f="$2"; shift ;; esac; shift; done\nprintf "%s\\n" "' + PRIVATE_MARK + '" > "$f"\ncp "$HOP_STATE/pubkey" "$f.pub"\n'),
    "ssh": ('#!/bin/sh\n"$PYEXE" -c \'import json,sys; print(json.dumps(sys.argv[1:]))\' "$@" >> "$HOP_STATE/ssh.log"\n[ -f "$HOP_STATE/ssh_fail" ] && exit "$(cat "$HOP_STATE/ssh_fail")"\n'
            'echo "ssh $*" > "$HOP_STATE/ps_$(cat "$HOP_STATE/ssh.pid")"\n'),
    "pgrep": ('#!/bin/sh\n[ -f "$HOP_STATE/pgrep_none" ] && exit 1\nout=""\nif kill -0 "$(cat "$HOP_STATE/ssh.pid" 2>/dev/null)" 2>/dev/null; then out="$(cat "$HOP_STATE/ssh.pid")"; fi\n'
              '[ -f "$HOP_STATE/pgrep_extra" ] && out="$out\n$(cat "$HOP_STATE/pgrep_extra")"\n[ -n "$out" ] || exit 1\nprintf "%s\\n" "$out" | sed "/^$/d"\n'),
    "ps": ('#!/bin/sh\nwhile [ $# -gt 0 ]; do case "$1" in -p) pid="$2"; shift ;; esac; shift; done\nkill -0 "$pid" 2>/dev/null || exit 1\n'
           '[ -f "$HOP_STATE/ps_$pid" ] || exit 1\ncat "$HOP_STATE/ps_$pid"\n'),
}


class HopMac(Mac):
    """The Mac of the hop tests. A hop script (its first line is `# deepqa-hop STEP`) runs for real in `/bin/bash -s` with the login's home folder in a temp folder and stand-ins for nc, ssh-keygen, ssh, pgrep and ps first on the PATH: the stand-in
    ssh logs its arguments and the started "ssh" is a real `sleep` that the harness owns (so the Mac's `kill` has a real process to stop), pgrep and ps answer from it. Every other call is the plain fake Mac."""

    def __init__(self, test, devices_text=DEVICES_TEXT):
        super().__init__(test, devices_text)
        self.login_home = make_project(test, {})
        self.stubs = make_project(test, {})
        self.state = make_project(test, {})
        self.steps = []                          # (step, script text) of every hop script that ran
        self.outputs = []                        # (step, exit code, standard output)
        self.children = []
        (self.state / "pubkey").write_text(HOP_PUBLIC)
        for name, body in HOP_STUBS.items():
            (self.stubs / name).write_text(body)
            (self.stubs / name).chmod(0o755)
        test.addCleanup(self.stop_children)

    def folder(self, run_id):
        return self.login_home / (macssh.HOP_FOLDER % run_id)

    def stop_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait()

    def child_alive(self):
        return bool(self.children) and self.children[-1].poll() is None

    def start_child(self):
        child = subprocess.Popen(["sleep", "600"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=child.wait, daemon=True).start()                      # the harness reaps it the moment it ends: a stopped process is gone, not a zombie
        self.children.append(child)
        (self.state / "ssh.pid").write_text("%d\n" % child.pid)

    def ssh_calls(self):
        path = self.state / "ssh.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def script(self, text):
        if not text.startswith("# deepqa-hop "):
            return super().script(text)
        step = text.split("\n", 1)[0].split()[2]
        self.steps.append((step, text))
        for marker, code in (("reach_127", 127), ("alive_255", 255)):          # a Mac with no `nc` (the shell says 127) and a Mac that does not answer (ssh says 255)
            if (self.state / marker).exists() and step == marker.split("_")[0]:
                self.outputs.append((step, code, ""))
                return code, "", ""
        if step == "start":
            self.start_child()
        env = {"HOME": str(self.login_home), "PATH": "%s:/usr/bin:/bin" % self.stubs, "LANG": "C", "HOP_STATE": str(self.state), "PYEXE": sys.executable}
        done = subprocess.run(["/bin/bash", "-s"], input=text, capture_output=True, text=True, timeout=90, env=env, cwd="/")
        self.outputs.append((step, done.returncode, done.stdout))
        calls = self.ssh_calls()
        self.listening = {int(w.split(":")[1]) for w in calls[-1] if w.startswith("127.0.0.1:")} if calls and self.child_alive() else set()
        return done.returncode, done.stdout, ""


class HopBase(Base):
    MAC_CLASS = HopMac
    EXTRA_ENVIRON = {"DEEP_QA_SSH_KEY": "/nonexistent/id_demo"}

    def setUp(self):
        super().setUp()
        self.docker = DockerHost(self, self.root, self.run_id)
        self.rec = self.docker.rec
        lease.write_env_file(self.root, {**self.rec, "price_per_hour": 0.077, "fee": 0.0, "min_hours": 1, "trusted_id": False}, "scw-secret-demo", "project-demo", self.environ)      # the key file of the state home, which vouches for the address of the record (fw-remote: sec-remote-machines-I3)
        self.host = macssh.host_from_env(self.root, self.run_id, self.environ)
        self.remote_run = self.docker.remote_run

    def hop_up(self, ports=(41001, 41002)):
        macssh.hop_up(self.root, self.run_id, self.host, self.rec, self.remote_run, list(ports), self.environ)

    def hop_down(self):
        return macssh.hop_down(self.root, self.run_id, self.host, self.rec["id"], self.remote_run, self.environ)

    def refused(self, expect=4):
        with self.assertRaises(Stop) as caught:
            self.hop_up()
        self.assertEqual(caught.exception.code, expect, str(caught.exception))
        return str(caught.exception)

    def assert_nothing_left(self):
        self.assertFalse(self.mac.folder(self.run_id).exists())
        self.assertEqual(self.docker.hop_lines(), [])
        self.assertEqual(self.docker.lines(), [self.docker.controller_line.strip()])


class HopOnTheMac(HopBase):
    def test_the_mac_makes_its_own_key_and_only_the_public_line_comes_back(self):
        self.hop_up()
        folder = self.mac.folder(self.run_id)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual((folder / "key").read_text(), PRIVATE_MARK + "\n")
        self.assertEqual(stat.S_IMODE((folder / "key").stat().st_mode), 0o600)
        self.assertIn("-t ed25519", (self.mac.state / "keygen.log").read_text())
        keygen = [o for o in self.mac.outputs if o[0] == "keygen"]
        self.assertEqual([(o[1], o[2]) for o in keygen], [(0, HOP_PUBLIC)])                                      # the public line, the whole answer
        self.assertEqual([o for o in self.mac.outputs if o[0] != "keygen" and o[2]], [])                          # no other step printed anything
        authorized = self.docker.hop_lines()
        self.assertEqual(len(authorized), 1)
        self.assertIn(" ssh-ed25519 %s " % HOP_BLOB, authorized[0])
        for place in (self.everything_written(), "\n".join(" ".join(a) for a in self.mac.runs()), self.docker.keys.read_text(), "\n".join(" ".join(a) for a in self.docker.spawns)):
            self.assertNotIn(PRIVATE_MARK, place)                                                                # the private half never leaves the Mac

    def test_the_mac_side_ssh_pins_the_lease_host_key_and_uses_only_the_hop_key(self):
        self.hop_up()
        calls = self.mac.ssh_calls()
        self.assertEqual(len(calls), 1)                                                                          # one ssh, one process, for every port
        words = calls[0]
        folder = str(self.mac.folder(self.run_id))
        for pair in (("-o", "StrictHostKeyChecking=yes"), ("-o", "UserKnownHostsFile=%s/known_hosts" % folder), ("-o", "IdentitiesOnly=yes"), ("-o", "IdentityAgent=none"),
                     ("-o", "BatchMode=yes"), ("-o", "ExitOnForwardFailure=yes"), ("-o", "GatewayPorts=no"), ("-i", "%s/key" % folder), ("-l", DOCKER_LOGIN), ("-F", "/dev/null")):
            self.assertIn(pair, list(zip(words, words[1:])), pair)
        self.assertEqual(words[:2], ["-N", "-f"])
        self.assertEqual(words[-2:], ["--", DOCKER_ADDRESS])
        self.assertEqual(sorted(words[i + 1] for i, w in enumerate(words) if w == "-L"), [forward(41001), forward(41002)])
        for word in ("-R", "-D", "-W", "-J", "StrictHostKeyChecking=no", "StrictHostKeyChecking=accept-new", "UserKnownHostsFile=/dev/null"):
            self.assertNotIn(word, words)
        self.assertEqual([w for w in words if w == "-i"], ["-i"])                                                # one key
        self.assertEqual((self.mac.folder(self.run_id) / "known_hosts").read_text(), "%s ssh-ed25519 %s\n" % (DOCKER_ADDRESS, HOST_BLOB))
        self.assertEqual((self.mac.folder(self.run_id) / "pid").read_text().strip(), str(self.mac.children[-1].pid))
        self.assertEqual(self.mac.listening, {41001, 41002})

    def test_the_address_and_login_reach_the_mac_on_standard_input_and_never_in_an_argument(self):
        self.hop_up()
        self.assertEqual(sorted(step for step, text in self.mac.steps if DOCKER_ADDRESS in text), ["reach", "target"])        # the start script reads them from the folder
        self.assertEqual(sorted(step for step, text in self.mac.steps if DOCKER_LOGIN in text), ["target"])
        for argv in self.mac.runs():
            for word in argv:
                self.assertNotIn(DOCKER_ADDRESS, word)
                self.assertNotIn(DOCKER_LOGIN, word)
        for _step, text in self.mac.steps:
            self.assertNotIn(HOP_BLOB, text)                                                                     # not even the public key travels in a script

    def test_when_the_mac_cannot_reach_the_lease_ssh_port_nothing_is_authorized_and_the_exit_is_4(self):
        (self.mac.state / "no_reach").write_text("")
        message = self.refused()
        self.assertIn("the Mac cannot reach the Docker host's ssh port", message)
        self.assertEqual(self.docker.spawns, [])                                                                 # not one ssh call to the lease: nothing was looked at, nothing was changed
        self.assertEqual(self.docker.lines(), [self.docker.controller_line.strip()])
        self.assertFalse(self.mac.folder(self.run_id).exists())
        self.assertEqual([step for step, _text in self.mac.steps], ["reach"])
        self.assertIn("nc -z -w 10 %s 22" % DOCKER_ADDRESS, (self.mac.state / "nc.log").read_text())
        for text in (message,):
            self.assertNotIn(DOCKER_ADDRESS, text)
            self.assertNotIn(DOCKER_LOGIN, text)

    def test_a_mac_with_no_nc_is_named_and_nothing_is_authorized(self):                                   # addendum 11
        (self.mac.state / "reach_127").write_text("")
        message = self.refused()
        self.assertIn("no `nc`", message)
        self.assertNotIn("cannot reach the Docker host", message)
        self.assertEqual(self.docker.spawns, [])
        self.assertFalse(self.mac.folder(self.run_id).exists())

    def test_the_lease_host_keys_are_read_before_the_mac_makes_a_key_or_anything_is_authorized(self):    # addendum 11
        lease._hosts_path(self.root, self.rec["id"]).write_text("")
        self.assertIn("no host key of the Docker host", self.refused())
        self.assertEqual(self.docker.spawns, [])                                                         # no authorize, and no revoke to undo one
        self.assertEqual(self.mac.steps, [])                                                             # the Mac was not asked for anything, not even the look at the ssh port
        self.assert_nothing_left()

    def test_an_authorize_that_fails_after_its_line_may_have_landed_is_revoked(self):                   # addendum 11
        revoked = []
        real = macssh.remote_mod.revoke_hop

        def spy(*args, **kw):
            revoked.append(args[3] if len(args) > 3 else None)
            return real(*args, **kw)
        with mock.patch.object(macssh.remote_mod, "authorize_hop", side_effect=Stop(4, "demo: the answer was lost")), \
                mock.patch.object(macssh.remote_mod, "revoke_hop", spy):
            message = self.refused()
        self.assertIn("answer was lost", message)
        self.assertEqual(revoked, [self.remote_run])                                                     # the revoke ran though authorize never returned
        self.assert_nothing_left()

    def test_a_port_the_sandbox_does_not_publish_is_refused_before_the_mac_starts_anything(self):
        with self.assertRaises(Stop) as caught:
            macssh.hop_up(self.root, self.run_id, self.host, self.rec, self.remote_run, [41001, 41999], self.environ)
        self.assertEqual(caught.exception.code, 2)
        self.assert_nothing_left()
        self.assertEqual(self.mac.child_alive(), False)

    def test_a_failed_start_takes_the_authorized_line_and_the_folder_away_again(self):
        (self.mac.state / "ssh_fail").write_text("255")
        message = self.refused()
        self.assertIn("did not start", message)
        self.assert_nothing_left()

    def test_two_processes_that_match_or_none_is_a_failure_and_nothing_stays(self):
        (self.mac.state / "pgrep_extra").write_text("22222\n")                                                    # another process that holds the key's path: the pid is not unique
        self.assertIn("its process was not found", self.refused())
        self.assert_nothing_left()
        self.assertFalse(self.mac.child_alive())                                                                 # the ssh that did start is found by the key's path and stopped, though its pid was never written down
        os.unlink(str(self.mac.state / "pgrep_extra"))
        (self.mac.state / "pgrep_none").write_text("")
        self.assertIn("its process was not found", self.refused())
        self.assert_nothing_left()

    def test_a_listener_beyond_the_macs_loopback_stops_the_ssh_and_takes_everything_away(self):
        self.mac.gateway = True
        message = self.refused()
        self.assertIn("beyond the Mac's loopback address", message)
        self.assertNotIn("GatewayPorts", message)
        self.assert_nothing_left()
        self.assertFalse(self.mac.child_alive())

    def test_a_lease_whose_host_key_is_not_known_yet_is_refused_and_cleaned(self):
        lease._hosts_path(self.root, self.rec["id"]).write_text("")
        self.assertIn("no host key of the Docker host", self.refused())
        self.assert_nothing_left()

    def test_a_failed_key_is_a_failure_with_nothing_authorized(self):
        (self.mac.state / "keygen_fail").write_text("")
        self.assertIn("making the hop's key on the Mac failed", self.refused())
        self.assertEqual(self.docker.spawns, [])
        self.assertFalse(self.mac.folder(self.run_id).exists() and (self.mac.folder(self.run_id) / "key").exists())

    def test_a_hop_folder_that_an_earlier_run_left_is_cleaned_and_its_ssh_stopped_only_when_it_is_ours(self):
        self.hop_up()
        first = self.mac.children[-1]
        self.assertTrue(self.mac.child_alive())
        self.hop_up()                                                                                            # the same run again: the old folder and its ssh go first
        self.assertIsNotNone(first.poll())
        self.assertEqual(len(self.docker.hop_lines()), 1)                                                        # the line was replaced, not added
        self.assertEqual(len(self.mac.children), 2)

    def test_the_hop_scripts_run_to_their_end_with_commands_that_read_standard_input(self):
        for name in ("nc", "ssh-keygen", "ssh", "pgrep"):
            body = (self.mac.stubs / name).read_text().replace("#!/bin/sh\n", "#!/bin/sh\ncat > /dev/null\n", 1)
            (self.mac.stubs / name).write_text(body)
        self.hop_up()                                                                                            # a stub that reads its standard input would swallow the rest of the script
        self.assertEqual([step for step, _text in self.mac.steps if step in ("reach", "keygen", "target", "start")], ["reach", "keygen", "target", "start"])
        for _step, text in self.mac.steps:
            for line in text.splitlines():
                if any(line.startswith(word + " ") or (" " + word + " ") in line for word in ("nc", "ssh-keygen", "ssh", "pgrep")) and not line.startswith(("#", "p=", "if", "printf")):
                    self.assertIn("/dev/null", line, line)


class HopLifecycle(HopBase):
    def test_hop_alive_follows_the_recorded_pid_and_its_command_line(self):
        self.hop_up()
        self.assertTrue(macssh.hop_alive(self.host, self.run_id, self.environ))
        pid = self.mac.children[-1].pid
        (self.mac.state / ("ps_%d" % pid)).write_text("sleep 600\n")                                             # the pid now belongs to another program
        self.assertFalse(macssh.hop_alive(self.host, self.run_id, self.environ))
        (self.mac.state / ("ps_%d" % pid)).write_text("ssh -N -f -i /elsewhere/key -l x -L 127.0.0.1:1:127.0.0.1:1 -- y\n")      # an ssh, but not with the hop's own key
        self.assertFalse(macssh.hop_alive(self.host, self.run_id, self.environ))
        self.mac.children[-1].kill()
        self.assertFalse(macssh.hop_alive(self.host, self.run_id, self.environ))
        self.assertEqual(macssh.hop_alive(self.host, "20261220-999999-ffff", self.environ), False)               # no folder at all

    def test_hop_down_stops_our_ssh_removes_the_folder_and_takes_the_line_out(self):
        self.hop_up()
        child = self.mac.children[-1]
        self.assertEqual(self.hop_down(), [])
        self.assertIsNotNone(child.poll())
        self.assert_nothing_left()
        self.assertEqual(self.hop_down(), [])                                                                    # a second call finds nothing and is no failure

    def test_hop_down_never_signals_a_pid_that_is_not_our_ssh(self):
        self.hop_up()
        child = self.mac.children[-1]
        (self.mac.state / ("ps_%d" % child.pid)).write_text("sleep 600\n")
        self.assertEqual(self.hop_down(), [])
        self.assertIsNone(child.poll())                                                                           # left alone
        self.assertFalse(self.mac.folder(self.run_id).exists())

    def test_a_failed_revoke_is_a_problem_with_the_one_manual_step_and_no_address(self):
        self.hop_up()
        self.docker.spawn_hook = lambda command: "echo 'builder@203.0.113.9: Permission denied' >&2; exit 255"
        problems = self.hop_down()
        self.assertEqual(len(problems), 1)
        marker = remote.hop_marker(self.remote_run, self.rec["id"])
        self.assertIn(marker, problems[0])
        self.assertIn("revoke-hop --lease %s --run %s" % (self.rec["id"], self.remote_run), problems[0])
        self.assertIn("dies with the machine", problems[0])
        for text in problems:
            self.assertNotIn(DOCKER_ADDRESS, text)
            self.assertNotIn(DOCKER_LOGIN, text)
        self.assertFalse(self.mac.folder(self.run_id).exists())                                                  # the Mac's side is gone either way
        self.assertEqual(len(self.docker.hop_lines()), 1)

    def test_an_unexpected_error_in_one_step_of_hop_down_does_not_skip_the_others(self):                    # mobile-mcp-cli-telegram-M3
        self.hop_up()
        with mock.patch.object(macssh.remote_mod, "revoke_hop", side_effect=OSError("demo: disk full near %s" % DOCKER_ADDRESS)):
            problems = self.hop_down()
        self.assertEqual(len(problems), 1)
        self.assertIn("the hop's key line was not removed from the Docker host", problems[0])
        self.assertIn("revoke-hop --lease %s --run %s" % (self.rec["id"], self.remote_run), problems[0])       # the one manual step is still named
        for text in problems:
            self.assertNotIn(DOCKER_ADDRESS, text)                                                              # an error's own text is never repeated
            self.assertNotIn("disk full", text)
        self.assertFalse(self.mac.folder(self.run_id).exists())                                                 # the Mac's side was taken away first, as before

    def test_an_unexpected_error_on_the_macs_side_still_lets_the_revoke_run(self):                             # mobile-mcp-cli-telegram-M3
        self.hop_up()
        with mock.patch.object(macssh, "remote_script", side_effect=OSError("demo: the pipe broke")):
            problems = self.hop_down()
        self.assertEqual(problems, ["the hop's ssh or its folder on the Mac could not be removed (unexpected error)"])
        self.assertEqual(self.docker.hop_lines(), [])                                                           # the key line left the Docker host all the same

    def test_a_lease_that_is_deleted_has_no_line_left_to_remove(self):
        self.hop_up()
        self.rec["deleted_at"] = "2026-12-20T10:00:00Z"
        lease.save_record(self.root, self.rec)
        self.docker.spawns.clear()
        self.assertEqual(self.hop_down(), [])
        self.assertEqual(self.docker.spawns, [])


class HopVouched(HopBase):
    """rr-lease L1 and L4: the Docker host of a hop is a lease whose address and login come from its key file in the state home, on every path (the hop's own reach, its revoke, and the lease `device.py` is given)."""

    def unvouch(self):
        lease._env_path(self.root, self.rec["id"], self.environ).unlink()

    def plant_address(self):
        lease.save_record(self.root, {**self.rec, "ip": "198.51.100.77"})

    def test_hop_up_refuses_a_docker_host_the_key_file_does_not_vouch_for_before_anything_runs(self):
        for how in ("no key file", "another address", "another login"):
            with self.subTest(how):
                self.setUp()
                if how == "no key file":
                    self.unvouch()
                elif how == "another address":
                    self.plant_address()
                    self.rec["ip"] = "198.51.100.77"
                else:
                    self.rec["ssh_user"] = "planted-login"                                                       # the record names another login than the key file does
                message = self.refused()
                self.assertIn("key file", message)
                self.assertNotIn("198.51.100.77", message)
                self.assertNotIn("planted-login", message)
                self.assertEqual(self.mac.runs(), [])                                                           # the Mac was not asked to reach it
                self.assertEqual(self.docker.spawns, [])                                                        # and no key was authorized on it

    def test_hop_down_does_not_reach_a_lease_the_key_file_does_not_vouch_for(self):
        self.hop_up()
        self.unvouch()
        self.docker.spawns.clear()
        problems = self.hop_down()
        self.assertEqual(self.docker.spawns, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("the hop's key line was not removed from the Docker host", problems[0])
        self.assertIn("revoke-hop --lease %s --run %s" % (self.rec["id"], self.remote_run), problems[0])
        self.assertNotIn(DOCKER_ADDRESS, problems[0])
        self.assertFalse(self.mac.folder(self.run_id).exists())                                                 # the Mac's side was taken away all the same


    def test_hop_down_names_the_key_file_as_the_cause_when_it_does_not_vouch_for_the_lease_and_keeps_the_manual_step(self):
        for how in ("no key file", "another address", "another login"):
            with self.subTest(how):
                self.setUp()
                self.hop_up()
                if how == "no key file":
                    self.unvouch()
                else:
                    lease.save_record(self.root, {**self.rec, "ip": "198.51.100.77"} if how == "another address" else {**self.rec, "ssh_user": "other"})
                problems = self.hop_down()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("the lease's key file does not vouch for it", problems[0])                       # the cause is the key file, not the machine
                self.assertNotIn("did not answer", problems[0])
                self.assertIn("revoke-hop --lease %s --run %s" % (self.rec["id"], self.remote_run), problems[0])      # the manual step is still printed
                self.assertNotIn("198.51.100.77", problems[0])
                self.assertNotIn(DOCKER_ADDRESS, problems[0])

    def test_hop_down_still_says_the_machine_did_not_answer_when_the_revoke_failed_for_that_reason(self):
        self.hop_up()
        self.docker.spawn_hook = lambda command: "exit 255"
        problems = self.hop_down()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("the machine did not answer", problems[0])
        self.assertNotIn("key file", problems[0])


class HostKeys(unittest.TestCase):
    def test_only_plain_keys_of_the_known_types_become_lines_for_the_mac(self):
        folder = make_project(self, {"known": "\n".join([
            "# a comment", "@revoked |1|a|b ssh-ed25519 %s" % HOST_BLOB, "|1|c2FsdA==|aGFzaA== ssh-ed25519 %s" % HOST_BLOB, "|1|c2FsdA==|aGFzaA== ssh-ed25519 %s" % HOST_BLOB,
            "other.example.test ssh-dss %s" % HOST_BLOB, "x ssh-rsa not*base64", "short"]) + "\n"})
        self.assertEqual(macssh.lease_host_keys(str(folder / "known"), DOCKER_ADDRESS), ["%s ssh-ed25519 %s" % (DOCKER_ADDRESS, HOST_BLOB)])
        with self.assertRaises(Stop) as caught:
            macssh.lease_host_keys(str(folder / "missing"), DOCKER_ADDRESS)
        self.assertEqual(caught.exception.code, 4)


# ---------------------------------------------------------------- device.py up --sandbox-lease: the Mac dials the Docker host itself

class HopDevice(HopBase):
    """`device.py up/status/down` with the sandbox on a Docker-host lease. Nothing on this machine listens or tunnels."""

    def setUp(self):
        super().setUp()
        self.docker.plant_sandbox(self.run_id, {"web": {"3000": 41001}, "api": {"8080": 41002}})
        self.lease_id = self.rec["id"]

    def hop_up_cli(self, *extra, expect=0):
        return self.up("--sandbox-lease", self.lease_id, *extra, expect=expect)

    def status(self):
        code, out, err = self.call(device, "status", "--run", self.run_id)
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def down(self, expect=0):
        code, out, err = self.call(device, "down", "--run", self.run_id)
        self.assertEqual(code, expect, out + err)
        return out, err

    def test_the_lease_given_to_device_is_vouched_from_the_commands_own_environment(self):                     # L4
        seen = []
        real = device.remote.usable_lease

        def recording(root, lease_id, environ=None):
            seen.append(environ)
            return real(root, lease_id, environ)
        args = device.build_parser().parse_args(["--root", str(self.root), "up", "--run", self.run_id, "--backend", "mac-ssh", "--sandbox-lease", self.lease_id])
        without_home = {k: v for k, v in self.environ.items() if k not in ("HOME", "XDG_STATE_HOME")}
        with mock.patch.dict(os.environ, without_home, clear=True), mock.patch.object(device.remote, "usable_lease", recording), secrets_scrub.active(self.root):     # the process environment names no state home: the command's own does
            code = args.func(args, self.root, self.environ)
        self.assertEqual(code, 0)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], self.environ)

    def test_up_with_a_sandbox_lease_starts_no_local_tunnel_and_binds_no_local_socket(self):
        import socket

        def refuse(*_a, **_k):
            raise AssertionError("a socket was bound on this machine")
        with mock.patch.object(socket.socket, "bind", refuse), mock.patch.object(socket.socket, "listen", refuse):
            out, _err = self.hop_up_cli()
        shown = json.loads(out)
        self.assertEqual(shown["ports"], [41001, 41002])
        everything = [a for kind, argv, _k in self.mac.timeline if kind in ("run", "spawn") for a in argv] + [a for argv in self.docker.spawns for a in argv]
        self.assertEqual([a for a in everything if a in ("-R", "-L") or a.startswith(("-L", "-R"))], [])
        self.assertEqual([entry for entry in self.mac.timeline if entry[0] == "spawn"], [])                  # no process started here at all
        dev = self.device()
        self.assertEqual(dev.tunnels, [])
        self.assertEqual(dev.hop, {"lease": self.lease_id, "run": self.run_id, "ports": [41001, 41002], "pid": "mac"})
        self.assertTrue(self.mac.child_alive())
        self.assertEqual(self.mac.listening, {41001, 41002})

    def test_ports_default_to_the_lease_runs_published_ports_and_the_option_overrides_them(self):
        self.hop_up_cli()
        self.assertEqual(self.device().ports, [41001, 41002])
        self.down()
        self.hop_up_cli("--ports", "41002")
        self.assertEqual(self.device().ports, [41002])
        self.assertEqual(sorted(w for w in self.mac.ssh_calls()[-1] if w.startswith("127.0.0.1:")), [forward(41002)])
        self.down()
        self.docker.plant_sandbox("20261221-120000-beef", {"api": {"8080": 41777}})                          # another run on the same lease: its ports are the ones asked for
        self.hop_up_cli("--sandbox-run", "20261221-120000-beef")
        self.assertEqual(self.device().hop["run"], "20261221-120000-beef")
        self.assertEqual(self.device().ports, [41777])

    def test_a_port_the_lease_run_does_not_publish_is_refused_and_nothing_stays(self):
        self.hop_up_cli("--ports", "41001,41999", expect=2)
        self.assertIsNone(self.device())
        self.assert_nothing_left()
        self.assertEqual(self.mac.booted, set())

    def test_the_hop_options_have_their_own_conditions(self):
        for extra in (["--ports", "41001"], ["--sandbox-run", self.run_id]):
            code, out, err = self.call(device, "up", "--run", self.run_id, "--backend", "mac-ssh", *extra)
            self.assertEqual(code, 2, out + err)
        code, out, err = self.call(device, "up", "--run", self.run_id, "--backend", "local-kvm", "--sandbox-lease", self.lease_id)
        self.assertEqual(code, 2, out + err)
        self.up("--sandbox-lease", "no-such-lease", expect=2)
        self.assertIsNone(self.device())

    def test_the_mac_that_cannot_reach_the_lease_is_exit_4_and_the_simulator_is_not_booted(self):
        (self.mac.state / "no_reach").write_text("")
        _out, err = self.hop_up_cli(expect=4)
        self.assertIn("the Mac cannot reach the Docker host's ssh port", err)
        self.assertEqual(self.mac.booted, set())
        self.assertIsNone(self.device())
        self.assert_nothing_left()

    def test_a_boot_that_fails_takes_the_hop_away_again(self):
        self.mac.codes["simctl boot"] = 1
        self.hop_up_cli(expect=4)
        self.assertIsNone(self.device())
        self.assert_nothing_left()
        self.assertFalse(self.mac.child_alive())

    def test_status_of_an_unreachable_mac_says_hop_alive_is_unknown(self):                               # addendum 11
        self.hop_up_cli()
        (self.mac.state / "alive_255").write_text("")
        info = self.status()
        self.assertEqual(info["hop_alive"], "unknown")                                                   # not False: the hop may be fine, the Mac did not answer
        os.unlink(str(self.mac.state / "alive_255"))
        self.assertIs(self.status()["hop_alive"], True)

    def test_status_of_a_mac_that_answers_nothing_survives_every_call_it_makes(self):         # review T9, Important 2: the realistic unreachable Mac fails list_simulators first
        self.hop_up_cli()
        self.mac.unreachable = True
        info = self.status()
        self.assertEqual(info["hop_alive"], "unknown")
        self.assertEqual(info["simulator_state"], "unknown")                                   # not "Shutdown": nobody could ask
        self.assertEqual(info["backend"], "mac-ssh")
        self.assertIn("tunnels_alive", info)
        self.mac.unreachable = False
        info = self.status()
        self.assertIs(info["hop_alive"], True)
        self.assertEqual(info["simulator_state"], "Booted")

    def test_status_reports_hop_alive_and_device_json_holds_no_address_or_login(self):
        self.hop_up_cli()
        info = self.status()
        self.assertIs(info["hop_alive"], True)
        self.assertEqual(info["tunnels_alive"], [])
        self.mac.children[-1].kill()
        self.assertIs(self.status()["hop_alive"], False)
        raw = (self.run_dir / "device.json").read_text()
        for secret in (DOCKER_ADDRESS, DOCKER_LOGIN, "id_demo", "known_hosts", HOP_BLOB, "authorized_keys", str(self.mac.login_home)):
            self.assertNotIn(secret, raw)
        self.assertEqual(sorted(json.loads(raw)["hop"]), ["lease", "pid", "ports", "run"])

    def test_a_dead_hop_stops_the_commands_that_need_the_sandbox(self):
        self.hop_up_cli()
        self.mac.children[-1].kill()
        code, out, err = self.call(device, "launch", "--run", self.run_id)
        self.assertEqual(code, 4, out + err)
        self.assertIn("the Mac's ssh to the Docker host is not running", err)

    def test_down_kills_the_mac_ssh_removes_the_folder_and_revokes_the_line_and_a_failed_revoke_is_exit_4_with_the_manual_step(self):
        self.hop_up_cli()
        child = self.mac.children[-1]
        out, _err = self.down()
        self.assertIn("device stopped", out)
        self.assertIsNotNone(child.poll())
        self.assert_nothing_left()
        self.assertIsNone(self.device())
        self.hop_up_cli()
        self.docker.spawn_hook = lambda command: "echo 'permission denied' >&2; exit 255"
        _out, err = self.down(expect=4)
        marker = remote.hop_marker(self.run_id, self.lease_id)
        self.assertIn(marker, err)
        self.assertIn("revoke-hop --lease %s --run %s" % (self.lease_id, self.run_id), err)
        self.assertNotIn(DOCKER_ADDRESS, err)
        self.assertNotIn(DOCKER_LOGIN, err)
        self.assertIsNotNone(self.device())                                                                     # the record stays: down can be run again
        self.assertFalse(self.mac.folder(self.run_id).exists())
        self.docker.spawn_hook = None
        self.down()
        self.assertEqual(self.docker.hop_lines(self.run_id), [])
        self.assertIsNone(self.device())

    def test_no_address_login_or_key_path_reaches_the_output_the_ledger_or_an_error_message(self):
        shown = []
        shown.extend(self.hop_up_cli())
        shown.append(json.dumps(self.status()))
        shown.extend(self.down())
        (self.mac.state / "no_reach").write_text("")
        shown.extend(self.hop_up_cli(expect=4))
        for path in sorted(self.run_dir.rglob("*")):                                                           # the run's own files: the lease store (its record names the address) belongs to lease.py
            if path.is_file():
                shown.append(path.read_bytes().decode("utf-8", "replace"))
        text = "\n".join(shown)
        for secret in (DOCKER_ADDRESS, DOCKER_LOGIN, "/nonexistent/id_demo", HOP_BLOB, HOST_BLOB, PRIVATE_MARK):
            self.assertNotIn(secret, text)

    def test_the_scopes_app_target_is_not_touched_and_the_sandbox_ports_stay_the_loopback_ports(self):
        scope = self.root / ".deep-qa" / "scope.yml"
        before = scope.read_bytes() if scope.exists() else None
        self.hop_up_cli()
        self.assertEqual(scope.read_bytes() if scope.exists() else None, before)                                  # the Mac's own forward makes http://127.0.0.1:P true there: nothing in the scope changes
        self.assertEqual(sorted(w for w in self.mac.ssh_calls()[-1] if w.startswith("127.0.0.1:")), [forward(41001), forward(41002)])


class HopRecord(Base):
    """`device.json` of a hop device: an optional validated `hop`, nothing else new."""

    HOP = {"lease": "lease-1a2b3c4d", "run": "20261222-043135-9c70", "ports": [41001, 41002], "pid": "mac"}

    def plant(self, hop, **over):
        return self.plant_device(ports=[41001, 41002], hop=hop, **over)

    def test_a_hop_record_round_trips_and_a_record_without_one_has_no_such_key(self):
        self.plant(dict(self.HOP))
        self.assertEqual(self.device().hop, self.HOP)
        self.assertEqual(json.loads((self.run_dir / "device.json").read_text())["hop"], self.HOP)
        self.plant_device()
        self.assertNotIn("hop", json.loads((self.run_dir / "device.json").read_text()))
        self.assertIsNone(self.device().hop)

    def test_a_hop_that_holds_anything_else_is_refused(self):
        bad = [dict(self.HOP, address="203.0.113.9"), {k: v for k, v in self.HOP.items() if k != "pid"}, dict(self.HOP, pid=4242), dict(self.HOP, lease="../x"), dict(self.HOP, run="r"),
               dict(self.HOP, ports=[41001]), dict(self.HOP, ports=[]), "mac", ["mac"]]
        for hop in bad:
            with self.assertRaises(ValueError, msg=str(hop)):
                self.plant(hop)
        with self.assertRaises(ValueError):
            self.plant(dict(self.HOP), tunnels=[4242])                                                          # a hop has no tunnel process here
        with self.assertRaises(ValueError):
            devstate.Device("local-kvm", "emulator-5554", 35, 5037, "com.example.shop", None, None, [], 4242, None, [], False, False, dict(self.HOP))

    def test_a_damaged_hop_in_the_file_is_exit_5(self):
        self.plant(dict(self.HOP))
        raw = json.loads((self.run_dir / "device.json").read_text())
        raw["hop"]["pid"] = "other"
        devstate.write_raw(self.root, self.run_id, raw)
        code, out, err = self.call(device, "status", "--run", self.run_id)
        self.assertEqual(code, 5, out + err)
        raw["hop"] = dict(self.HOP)
        raw["extra"] = 1
        devstate.write_raw(self.root, self.run_id, raw)
        code, out, err = self.call(device, "status", "--run", self.run_id)
        self.assertEqual(code, 5, out + err)


if __name__ == "__main__":
    unittest.main()
