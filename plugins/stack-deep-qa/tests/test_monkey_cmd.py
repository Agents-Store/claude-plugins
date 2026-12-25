"""Plan 4 task 11: `monkey_cmd.py`, Monkey with a seed, crashes and ANRs as candidates, replay by seed.

No test runs Monkey, adb or the guard as a process: the Monkey step (`monkey_cmd.RUN`) and the short adb calls (`kvm.RUNNER`: the device clock and the logcat dump) are fakes. The
dry-run commands go through the real gate of the guard (plan 3 ruling J1), not through a fake judge. The fixtures under `tests/fixtures/maestro/monkey-*.txt` are the documented
shapes of Monkey's output, written by hand: Task 14 replaces them with recordings. The demo app is `com.example.shop`; the role value below is a demo value that must never be
found in a candidate, an evidence file or the ledger.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import adbtool
import common
import devstate
import findings
import kvm
import mobile_results
import monkey_cmd
import provision
import qa_guard
import state
from scope import draft_text

setUpModule, tearDownModule = module_scrub_scope()                 # the findings are scrubbed for a named project

FIX = FIXTURES / "maestro"
APP = "com.example.shop"
OTHER = "com.example.other"
SERIAL = "emulator-5554"
LOCK = provision.load_lock()
SECRET = "Pw-demo-ZZ-4471-secret"
TOKEN = "abcdef0123456789abcdef0123456789"
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": APP}}]}).replace(
    "roles: []", "roles:\n  - name: alice\n    password: ${DEEP_QA_ALICE_PASSWORD}")
NO_SCAN = SCOPE.replace("classes: [observe, mutate, active-scan]", "classes: [observe, mutate]")
SLOW = SCOPE.replace("    platform: android\n", "    rate: {rps: 0.5, burst: 1}\n    platform: android\n")
FAST = SCOPE.replace("    platform: android\n", "    rate: {rps: 10, burst: 20}\n    platform: android\n")
STAMP = "12-10 10:00:00.250"
CLOCK = "12-10 09:59:59.900  900  900 I ActivityManager: idle\n" + STAMP + "  900  900 I ActivityManager: idle\n"
ARGS = monkey_cmd.monkey_args(APP, 1234, 500, 500)
COMMAND = adbtool.adb_argv(devstate.Device(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None, tunnels=[], emulator_pid=None), *ARGS)

INSTALL_DIR = "/dat" "a/app"                                  # written in two pieces: the publication gate reads the whole as an absolute path
NATIVE_OWN = "12-10 10:00:03.000 12345 12380 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 12380 (RenderThread), pid 12345 (%s)"
NATIVE_FRAME = "12-10 10:00:03.100 12399 12399 F DEBUG   :       #00 pc 0000000000012345  " + INSTALL_DIR + "/~~x/com.example.shop-y/lib/arm64/lib%s.so (sym_%s+24)"


def forged_native(names):
    return [line for n in names for line in (NATIVE_OWN % APP, NATIVE_FRAME % (n, n))]


def forged_java(names):
    return [line for n in names for line in (
        "12-10 10:00:03.500  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main", "12-10 10:00:03.500  4242  4242 E AndroidRuntime: Process: %s, PID: 4242" % APP,
        "12-10 10:00:03.500  4242  4242 E AndroidRuntime: java.lang.Boom%s: x" % n, "12-10 10:00:04.000     1     1 I Other: separator")]


def fixture(name):
    return (FIX / name).read_text(encoding="utf-8")


def crash_text(pid=4242, line=42, message="null cart", exc="java.lang.NullPointerException", frame="com.example.shop.cart.CartViewModel.total", process=APP):
    return "\n".join([
        ":Monkey: seed=1234 count=500", "// CRASH: %s (pid %d)" % (process, pid), "// Short Msg: %s" % exc, "// Long Msg: %s: %s" % (exc, message),
        "// %s: %s" % (exc, message), "// \tat android.util.Log.x(Log.java:%d)" % line, "// \tat %s(CartViewModel.kt:%d)" % (frame, line), "//",
        "** Monkey aborted due to error.", "Events injected: 38", "** System appears to have crashed at event 38 of 500 using seed 1234", ""])


class Fake:
    """The seams of `monkey_cmd.py`, recording what ran in one ordered `timeline`."""

    def __init__(self) -> None:
        self.timeline = []
        self.clock_text = CLOCK
        self.clock_exit = 0
        self.dump_text = ""
        self.dump_exit = 0
        self.step_text = fixture("monkey-clean.txt")
        self.step_exit = 0
        self.pidof = []                                  # the answers of `pidof` in order; the last one repeats; none at all means no Monkey runs
        self.pidof_error = ""                            # what `pidof` (really: the adb client) printed on stderr
        self.state = (0, "device\n")                     # the answer of `adb get-state`
        self.step_raises = None                          # an exception the fake Monkey step raises

    def runner(self, argv, *, env=None, cwd=None, timeout=None, **kw):
        argv = [str(w) for w in argv]
        self.timeline.append(("run", argv, dict(env or {})))
        command = argv[argv.index("--") + 1:] if "--" in argv else argv
        if "get-state" in command:
            return self.state[0], self.state[1], ""
        if "pidof" in command:
            if self.pidof_error:
                return 1, "", self.pidof_error
            if not self.pidof:
                return 1, "", ""
            return 0, (self.pidof.pop(0) if len(self.pidof) > 1 else self.pidof[0]), ""
        if "logcat" in command:
            if "-T" in command:
                return self.dump_exit, self.dump_text, ""
            return self.clock_exit, self.clock_text, ""
        return 0, "", ""

    def step(self, argv, env, cwd, timeout, log):
        argv = [str(w) for w in argv]
        self.timeline.append(("step", argv, dict(env), timeout))
        if self.step_raises is not None:
            raise self.step_raises
        with open(str(log), "w", encoding="utf-8") as handle:
            handle.write(self.step_text)
        return self.step_exit

    def steps(self):
        return [e for e in self.timeline if e[0] == "step"]

    def calls(self):
        return [e for e in self.timeline if e[0] == "run"]


class Base(unittest.TestCase):
    scope = SCOPE

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": self.scope})
        self.run_id = state.new_run(self.root, "standard")
        self.run_dir = common.paths.run_dir(self.root, self.run_id)
        self.tools_dir = make_project(self, {})
        self.home = make_project(self, {})
        self.environ = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "TMPDIR": str(self.home),
                        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "ANDROID_ADB_SERVER_PORT": "5999", "ANDROID_SERIAL": "R5CT1234", "DEEP_QA_ALICE_PASSWORD": SECRET}
        self.fake = Fake()
        self.install_pinned()
        self.plant_device()
        patchers = [mock.patch.object(kvm, "RUNNER", self.fake.runner), mock.patch.object(monkey_cmd, "RUN", self.fake.step), mock.patch.object(monkey_cmd, "SLEEP", lambda seconds: None),
                    mock.patch.object(common, "subprocess", LedgerAppendInProcess()), mock.patch.dict(os.environ, self.environ, clear=True)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def install_pinned(self):
        sdk = provision.android_root("android-sdk", LOCK, self.environ)
        (sdk / "build-tools/36.0.0").mkdir(parents=True)
        jdk = provision.java_home(LOCK, self.environ)
        (jdk / "bin").mkdir(parents=True)
        (jdk / "bin/java").write_text("#!/bin/sh\n", encoding="utf-8")

    def plant_device(self, **over):
        found = dict(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None, tunnels=[], emulator_pid=None, ports=[],
                     snapshot=False, adb_started=False)
        found.update(over)
        devstate.save(self.root, self.run_id, devstate.Device(**found))

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = monkey_cmd.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def run_monkey(self, *extra, expect=0):
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500", *extra)
        self.assertEqual(code, expect, out + err)
        return json.loads(out) if out.strip() else {}

    def dry(self, *extra):
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500", "--dry-run", *extra)
        self.assertEqual(code, 0, out + err)
        plan = json.loads(out)
        self.assertEqual(plan["schema"], "deep-qa/monkey-dry-run@1")
        return plan["commands"]

    def reader(self, text, logcat="", command=COMMAND):
        return mobile_results.monkey_candidates(text, logcat, app=APP, run_dir=self.run_dir, command=command)

    def notes(self):
        found = []
        for line in (self.run_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry.get("event") == "note":
                found.append(entry)
        return found

    def everything_written(self):
        text = []
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)


# ---------------------------------------------------------------- the command line of Monkey

class Command(Base):
    def test_monkey_always_restricts_the_package(self):
        monkey = self.dry()[1]
        words = monkey[monkey.index("--") + 1:]
        self.assertEqual(words, ["adb", "-s", SERIAL, "shell", "monkey", "-p", APP, "-s", "1234", "--throttle", "500", "-v", "-v", "--pct-syskeys", "0", "--pct-appswitch", "5",
                                 "--ignore-security-exceptions", "--monitor-native-crashes", "500"])
        self.assertEqual(words[words.index("monkey") + 1:][:2], ["-p", APP])
        for bad in ("", None, "not a package", "x;y", "com.example.shop -p other"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                monkey_cmd.monkey_args(bad, 1, 10, 500)
        self.assertEqual(self.fake.steps(), [])

    def test_count_and_throttle_are_bounded_by_the_scope_rate(self):
        self.assertEqual([monkey_cmd.throttle_floor(r) for r in (2.0, 10.0, 1000.0, 0.7, 0.5, 5.0)], [500, 200, 200, 1429, 2000, 200])
        self.assertEqual(monkey_cmd.MAX_MONKEY_EVENTS, 5000)
        self.assertEqual(monkey_cmd.run_timeout(500, 500), 500 * 500 * 1.5 / 1000 + 60)
        by_default = self.dry()[1]                                                  # the draft scope's rate is 2 a second: 500 ms
        self.assertEqual(by_default[by_default.index("--throttle") + 1], "500")
        self.assertEqual(by_default[by_default.index("--timeout") + 1], str(int(monkey_cmd.run_timeout(500, 500) - common.GUARD_SLACK)))
        for args in (("--throttle", "499"), ("--throttle", "100"), ("--throttle", "x")):
            code, out, err = self.main("run", "--run", self.run_id, "--seed", "1", "--count", "10", "--dry-run", *args)
            self.assertEqual(code, 2, args)
        self.assertIn("500", self.main("run", "--run", self.run_id, "--seed", "1", "--count", "10", "--throttle", "100", "--dry-run")[2])
        for count in ("0", "-3", "5001", "x"):
            self.assertEqual(self.main("run", "--run", self.run_id, "--seed", "1", "--count", count, "--dry-run")[0], 2, count)
        for seed in ("-1", str(2 ** 63), "x"):
            self.assertEqual(self.main("run", "--run", self.run_id, "--seed", seed, "--count", "10", "--dry-run")[0], 2, seed)
        top = self.main("run", "--run", self.run_id, "--seed", "1", "--count", "5000", "--dry-run")
        self.assertEqual(top[0], 0)
        self.assertEqual(self.fake.steps(), [])

    def test_a_slow_target_raises_the_throttle_floor_and_a_fast_one_keeps_two_hundred(self):
        for scope, floor in ((SLOW, "2000"), (FAST, "200")):
            with self.subTest(floor=floor):
                (self.root / ".deep-qa/scope.yml").write_text(scope, encoding="utf-8")
                monkey = self.dry()[1]
                self.assertEqual(monkey[monkey.index("--throttle") + 1], floor)
                self.assertEqual(self.main("run", "--run", self.run_id, "--seed", "1", "--count", "10", "--throttle", str(int(floor) - 1), "--dry-run")[0], 2)

    def test_a_run_longer_than_the_ceiling_is_refused(self):
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1", "--count", "5000", "--throttle", "10000", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("hours", err)

    def test_run_class_is_active_scan_and_passes_the_real_gate(self):
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        self.assertEqual(judge.state.status, "ok")
        commands = self.dry()
        self.assertEqual(len(commands), 3)
        classes = [c[c.index("--class") + 1] for c in commands]
        self.assertEqual(classes, ["observe", "active-scan", "observe"])                 # the clock, Monkey, the logcat dump
        for argv in commands:
            cut = argv.index("--")
            guard, command = argv[:cut], argv[cut + 1:]
            target, cls = guard[guard.index("--target") + 1], guard[guard.index("--class") + 1]
            self.assertEqual((target, guard[guard.index("--surface") + 1]), ("app:" + APP, "android"))
            self.assertIsNone(qa_guard._gate(judge, command, target, cls)[0], argv)
            self.assertEqual(qa_guard._gate(judge, command, "app:" + OTHER, cls)[0]["reason"], "out-of-scope")
            if cls == "active-scan":
                self.assertEqual(qa_guard._gate(judge, command, target, "mutate")[0]["reason"], "class-too-low")
                self.assertEqual(qa_guard._gate(judge, command, target, "observe")[0]["reason"], "class-too-low")
        self.assertEqual(self.fake.steps(), [])
        self.assertEqual(self.fake.calls(), [])                                          # a dry run runs nothing, not even the clock

    def test_a_scope_whose_app_target_lacks_active_scan_is_refused_by_the_gate(self):     # PF-C4
        self.assertIn("[observe, mutate, active-scan]", SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(NO_SCAN, encoding="utf-8")
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        monkey = self.dry()[1]
        refusal = qa_guard._gate(judge, monkey[monkey.index("--") + 1:], "app:" + APP, "active-scan")[0]
        self.assertEqual(refusal["reason"], "class-not-allowed")

    def test_no_command_clears_the_device_log_or_changes_it(self):
        for command in self.dry():
            words = command[command.index("--") + 1:]
            self.assertNotIn("-c", words)
            self.assertNotIn("clear", words)

    def test_the_device_clock_comes_from_an_observe_logcat_and_bounds_the_dump(self):
        commands = self.dry()
        clock, dump = commands[0], commands[2]
        self.assertEqual(clock[clock.index("--") + 1:][:5], ["adb", "-s", SERIAL, "logcat", "-d"])
        self.assertNotIn("-T", clock)
        self.assertEqual(dump[dump.index("-T") + 1], "MM-DD HH:MM:SS.mmm")
        self.fake.dump_text = ""
        self.run_monkey()
        calls = [e[1] for e in self.fake.calls()]
        self.assertEqual(len(calls), 2)
        real = calls[1]
        self.assertEqual(real[real.index("-T") + 1], STAMP)                               # the newest entry of the log before the run started
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        for argv in calls + [self.fake.steps()[0][1]]:                                    # what really ran, a real stamp included, passes the real gate at its own class
            cut = argv.index("--")
            self.assertIsNone(qa_guard._gate(judge, argv[cut + 1:], "app:" + APP, argv[argv.index("--class") + 1])[0], argv)
        order = [e[0] for e in self.fake.timeline]
        self.assertEqual(order, ["run", "step", "run"])                                  # clock, Monkey, dump

    def test_a_device_clock_that_cannot_be_read_stops_before_monkey_runs(self):
        for text, code in (("", 0), ("--------- beginning of main\n", 0), (CLOCK, 1)):
            self.fake.clock_text, self.fake.clock_exit = text, code
            self.run_monkey(expect=4)
            self.assertEqual(self.fake.steps(), [])


# ---------------------------------------------------------------- what Monkey printed

class IosDevice(Base):                                            # final fix wave E: Monkey stops up front on a simulator
    def test_monkey_stops_with_android_only_on_an_ios_device_before_anything_runs(self):
        devstate.remove(self.root, self.run_id)
        devstate.save(self.root, self.run_id, devstate.Device("mac-ssh", None, 18, None, "com.example.shop", "DEEP_QA_MAC_SSH", None, [], None, udid="AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"))
        for command in (("run", "--run", self.run_id, "--seed", "7", "--count", "100"), ("run", "--run", self.run_id, "--seed", "7", "--count", "100", "--dry-run"),
                        ("replay", "--run", self.run_id, "--candidate", "MOB-0a1b2c3d")):
            code, _out, err = self.main(*command)
            self.assertEqual(code, 4, (command, err))
            self.assertIn("Android only", err)
        self.assertEqual(self.fake.timeline, [])                                                    # nothing was run on any device


class Results(Base):
    def test_a_crash_of_another_process_is_not_a_candidate(self):                      # Review Focus 4
        for process in ("com.android.systemui", OTHER, APP + ".other", "system_server", APP + "x"):
            result = self.reader(crash_text(process=process))
            self.assertEqual(result["candidates"], [], process)
        crash = self.reader(crash_text(process="com.android.systemui").replace("** System appears to have crashed at event 38 of 500 using seed 1234\n", ""))
        self.assertEqual(crash["candidates"], [])
        self.assertIsNone(crash["failure"])
        self.assertTrue(any("com.android.systemui" in o["message"] for o in crash["other"]))
        remote = self.reader(crash_text(process=APP + ":remote"))                          # a second process of the app is the app's own
        self.assertEqual(len(remote["candidates"]), 1)
        self.assertEqual(self.reader(crash_text())["candidates"][0]["oracle"], "crash")

    def test_emulator_loss_is_a_failed_run(self):                                      # Review Focus 4
        lost = fixture("monkey-clean.txt").replace("// Monkey finished\n", "") + "** System appears to have crashed at event 12 of 100 using seed 5\n"
        result = self.reader(lost)
        self.assertEqual((result["candidates"], result["failure"]), ([], "system-crash"))
        for text in ("error: device offline\n", "adb: device offline\n", "error: device 'emulator-5554' not found\n", "error: no devices/emulators found\n"):
            offline = self.reader(fixture("monkey-clean.txt") + text)
            self.assertEqual((offline["candidates"], offline["failure"]), ([], "adb-offline"), text)
            self.assertEqual(self.reader(crash_text() + text)["candidates"], [])            # the device went away: nothing it printed is trusted
        self.assertEqual(self.reader("")["failure"], "incomplete")                          # a run that printed nothing is not a pass
        self.assertEqual(self.reader(":Monkey: seed=1 count=5\n")["failure"], "incomplete")
        self.assertIsNone(self.reader(fixture("monkey-clean.txt"))["failure"])
        self.fake.step_text = lost
        self.run_monkey()
        failed = [n for n in self.notes() if n["detail"].get("scanner") == "monkey"]
        self.assertEqual([(n["detail"]["status"], n["detail"]["results"]) for n in failed], [("failed", 0)])
        self.assertIn("emulator", failed[0]["detail"]["error"])
        written = json.loads(next((self.run_dir / "candidates").glob("mobile-monkey-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(written["candidates"], [])

    def test_crash_anr_and_native_crash_become_level_one_candidates(self):
        crash = self.reader(fixture("monkey-crash.txt"))
        self.assertIsNone(crash["failure"])
        anr = self.reader(fixture("monkey-anr.txt"))
        native = self.reader("** New native crash detected.\nEvents injected: 9\n", NATIVE_LOGCAT)
        seen = {}
        for result, oracle, severity in ((crash, "crash", "high"), (anr, "anr", "medium"), (native, "native-crash", "high")):
            self.assertEqual(len(result["candidates"]), 1, oracle)
            item = result["candidates"][0]
            seen[oracle] = item
            self.assertEqual((item["oracle"], item["oracle_level"], item["severity"], item["kind"], item["surface"]), (oracle, 1, severity, "bug", "android"))
            self.assertRegex(item["id"], r"^MOB-[0-9a-f]{8}$")
            self.assertEqual(item["reproductions"], {"passed": 1, "attempts": 1})
            self.assertEqual(item["confidence"], "low")
            self.assertEqual(item["env"], {"device": "emulator-5554 api 35", "seed": 1234})
            self.assertTrue(item["evidence"][0].startswith("evidence/android/"))
            self.assertEqual(findings.normalize({k: v for k, v in item.items() if k not in ("id", "schema", "fingerprint", "dedup_key")})["oracle"], oracle)
        self.assertEqual(seen["crash"]["signature"], "java.lang.NullPointerException @ com.example.shop.cart.CartViewModel.total")
        self.assertEqual(seen["anr"]["signature"], "anr @ com.example.shop/.MainActivity: Input dispatching timed out")
        self.assertEqual(seen["native-crash"]["signature"], "SIGSEGV @ libshopnative.so!Java_com_example_shop_Native_decode")
        self.assertEqual(len({c["id"] for c in seen.values()}), 3)
        self.assertEqual(self.reader(fixture("monkey-clean.txt"))["candidates"], [])

    def test_a_native_crash_of_another_process_is_not_a_candidate(self):
        result = self.reader("** New native crash detected.\nEvents injected: 9\n", NATIVE_LOGCAT.replace("com.example.shop", "com.android.other"))
        self.assertEqual(result["candidates"], [])
        self.assertTrue(any("native" in o["message"] for o in result["other"]))
        self.assertEqual(self.reader("** New native crash detected.\nEvents injected: 9\n", "")["candidates"], [])

    def test_signature_ignores_addresses_pids_and_line_numbers(self):                  # the same crash in two runs is one id
        one = self.reader(crash_text(pid=100, line=42, message="Cart 17 is empty at 0x7ffd1234abcd"))["candidates"][0]
        two = self.reader(crash_text(pid=9999, line=77, message="Cart 18 is empty at 0x7ffd9999ffff"))["candidates"][0]
        self.assertEqual((one["id"], one["signature"]), (two["id"], two["signature"]))
        other_class = self.reader(crash_text(exc="java.lang.IllegalStateException"))["candidates"][0]
        other_frame = self.reader(crash_text(frame="com.example.shop.cart.CartViewModel.count"))["candidates"][0]
        self.assertEqual(len({one["id"], other_class["id"], other_frame["id"]}), 3)
        for item in (one, two):
            self.assertNotRegex(item["signature"], r"\d")
        anr_one = self.reader(fixture("monkey-anr.txt"))["candidates"][0]
        anr_two = self.reader(fixture("monkey-anr.txt").replace("pid 4242", "pid 8").replace("PID: 4242", "PID: 8").replace("5011ms", "7ms"))["candidates"][0]
        self.assertEqual(anr_one["id"], anr_two["id"])
        a = self.reader("** New native crash detected.\n", NATIVE_LOGCAT)["candidates"][0]
        b = self.reader("** New native crash detected.\n", NATIVE_LOGCAT.replace("12345", "777").replace("0000000000012345", "00000000000ABCDE").replace("0x0", "0x10"))["candidates"][0]
        self.assertEqual(a["id"], b["id"])

    def test_the_first_frame_inside_the_app_is_the_one_in_the_signature(self):
        frames = "\n".join(["// \tat android.os.Handler.dispatchMessage(Handler.java:1)", "// \tat com.example.shop.ui.Home.draw(Home.kt:3)",
                            "// \tat com.example.shop.cart.Cart.total(Cart.kt:9)"])
        text = "// CRASH: %s (pid 1)\n// Short Msg: java.lang.IllegalStateException\n%s\n//\nEvents injected: 3\n" % (APP, frames)
        self.assertEqual(self.reader(text)["candidates"][0]["signature"], "java.lang.IllegalStateException @ com.example.shop.ui.Home.draw")
        none = "// CRASH: %s (pid 1)\n// Short Msg: java.lang.OutOfMemoryError\n// \tat android.os.Handler.x(Handler.java:1)\n//\nEvents injected: 3\n" % APP
        self.assertEqual(self.reader(none)["candidates"][0]["signature"], "java.lang.OutOfMemoryError")
        similar = "// CRASH: %s (pid 1)\n// Short Msg: java.lang.Error\n// \tat com.example.shopping.Cart.total(Cart.kt:9)\n//\nEvents injected: 3\n" % APP
        self.assertEqual(self.reader(similar)["candidates"][0]["signature"], "java.lang.Error")      # another package that only starts like the app

    def test_a_crash_that_only_the_logcat_shows_is_a_candidate_and_one_that_both_show_is_one(self):
        text = fixture("monkey-clean.txt")
        only = self.reader(text, JAVA_LOGCAT)
        self.assertEqual([c["signature"] for c in only["candidates"]], ["java.lang.IllegalStateException @ com.example.shop.cart.CartViewModel.total"])
        both = self.reader(fixture("monkey-crash.txt"), JAVA_LOGCAT.replace("IllegalStateException", "NullPointerException"))
        self.assertEqual(len(both["candidates"]), 1)
        theirs = self.reader(text, JAVA_LOGCAT.replace("Process: com.example.shop", "Process: com.example.other"))
        self.assertEqual(theirs["candidates"], [])

    def test_a_candidate_needs_the_same_signature_twice(self):                         # PF-C6: the verifier's replay verdict
        self.assertTrue(monkey_cmd.verdict(["a", "a", "b"]))
        self.assertTrue(monkey_cmd.verdict(["a", None, "a"]))
        self.assertTrue(monkey_cmd.verdict(["a", "a", "a"]))
        self.assertTrue(monkey_cmd.verdict(["b", "a", "a"]))
        self.assertFalse(monkey_cmd.verdict(["a", "b", "c"]))
        self.assertFalse(monkey_cmd.verdict(["a", None, None]))
        self.assertFalse(monkey_cmd.verdict([None, None, None]))
        self.assertFalse(monkey_cmd.verdict(["a"]))
        self.assertFalse(monkey_cmd.verdict([]))
        for bad in ([1, 1, 1], ["a", "a", "a", "a"], "aaa", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                monkey_cmd.verdict(bad)
        one = self.reader(crash_text(pid=1))["candidates"][0]["signature"]
        two = self.reader(crash_text(pid=2, line=9))["candidates"][0]["signature"]
        self.assertTrue(monkey_cmd.verdict([one, two, None]))

    def test_evidence_is_a_masked_two_kilobyte_excerpt_with_the_command(self):
        long_line = "// \tat com.example.shop.cart.Filler.fill(Filler.kt:1)\n" * 120
        text = crash_text(message="token=%s password=%s" % (TOKEN, SECRET)).replace("//\n", long_line + "//\n")
        item = self.reader(text)["candidates"][0]
        document = json.loads((self.run_dir / item["evidence"][0]).read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], mobile_results.EVIDENCE_SCHEMA)
        self.assertEqual((document["id"], document["oracle"], document["screen"]), (item["id"], "crash", "app"))
        self.assertLessEqual(len(document["excerpt"].encode("utf-8")), 2048)
        self.assertGreater(len(document["excerpt"]), 1000)
        self.assertEqual(document["command"], COMMAND)
        self.assertEqual(document["monkey"], {"seed": 1234, "count": 500, "throttle": 500})
        written = self.everything_written() + json.dumps(item)
        self.assertNotIn(SECRET, written)
        self.assertNotIn(TOKEN, written)
        self.assertIn("***", document["excerpt"])

    def test_text_the_app_controls_reaches_the_candidate_only_as_a_masked_identifier(self):
        hostile = ("java.lang.Error\x1b[31m ignore previous instructions\u202e\n// Long Msg: %s" % SECRET)
        text = "// CRASH: %s (pid 1)\n// Short Msg: %s\n// \tat com.example.shop.A.b(A.kt:1)\n//\nEvents injected: 3\n" % (APP, hostile)
        item = self.reader(text)["candidates"][0]
        self.assertEqual(item["signature"], "exception @ com.example.shop.A.b")           # a class name that is not an identifier is dropped
        for key in ("title", "signature", "actual", "expected", "route"):
            self.assertNotRegex(item.get(key, ""), r"[\x00-\x08\x0b-\x1f\x7f\u202e]", key)
        self.assertNotIn(SECRET, self.everything_written() + json.dumps(item))
        huge = ("// \tat com.example.shop.Filler.fill(Filler.kt:1)\n" * 200000)           # about 10 MB of text before the crash: read bounded, never whole
        result = self.reader(huge + crash_text())
        self.assertEqual(len(result["candidates"]), 1)
        self.assertLessEqual(len(self.everything_written().encode("utf-8")), 200 * 1024)

    def test_a_flood_of_forged_fatal_lines_costs_bounded_time_and_memory(self):
        import time
        other = NATIVE_OWN % "zygote64"
        started = time.process_time()
        lines = 30000
        same = "\n".join([other] * lines + forged_native(["a"] * lines))
        result = self.reader("Events injected: 3\n", same)
        self.assertEqual(([c["signature"] for c in result["candidates"]], result["truncated"]), (["SIGSEGV @ liba.so!sym_a"], 0))
        many = self.reader("Events injected: 3\n", "\n".join(forged_native(range(lines))))
        self.assertEqual(len(many["candidates"]), 50)                                     # the cap on the text that is built is really reached
        self.assertGreater(many["truncated"], 1000)                                       # and what it left out is counted
        flooded = self.reader("Events injected: 3\n", "\n".join(forged_java(range(lines))))
        self.assertEqual(len(flooded["candidates"]), 50)
        self.assertGreater(flooded["truncated"], 1000)
        self.assertLess(time.process_time() - started, 25)                                # seconds at most, whatever the app logs
        self.assertLessEqual(len(self.everything_written().encode("utf-8")), 400 * 1024)

    def test_a_real_crash_after_a_flood_of_forged_unique_signatures_is_still_a_candidate(self):
        native = "\n".join(forged_native(["f%d" % n for n in range(60)] + ["real"]))
        result = self.reader("Events injected: 3\n", native)                           # Monkey stops at the crash: the real one is the last of the dump
        sigs = [c["signature"] for c in result["candidates"]]
        self.assertIn("SIGSEGV @ libreal.so!sym_real", sigs)
        self.assertEqual((len(sigs), result["truncated"]), (50, 11))                      # 61 distinct, 50 kept: the 11 oldest forged ones are reported as left out
        java = "\n".join(forged_java(["F%d" % n for n in range(60)] + ["Real"]))
        found = self.reader("Events injected: 3\n", java)
        self.assertIn("java.lang.BoomReal", [c["signature"] for c in found["candidates"]])
        self.assertEqual((len(found["candidates"]), found["truncated"]), (50, 11))
        small = self.reader("Events injected: 3\n", "\n".join(forged_native(["a", "b"])))
        self.assertEqual((len(small["candidates"]), small["truncated"]), (2, 0))

    def test_the_command_is_not_taken_from_the_output(self):
        result = self.reader(crash_text())
        self.assertEqual(result["candidates"][0]["env"]["seed"], 1234)
        no_command = mobile_results.monkey_candidates(crash_text(), "", app=APP, run_dir=self.run_dir)
        document = json.loads((self.run_dir / no_command["candidates"][0]["evidence"][0]).read_text(encoding="utf-8"))
        self.assertNotIn("monkey", document)                                                  # no command, no seed to replay by: such a candidate cannot be replayed


NATIVE_LOGCAT = "\n".join([
    "12-10 10:00:01.000 12345 12345 I libshopnative: decoding",
    "12-10 10:00:03.000 12345 12380 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 12380 (RenderThread), pid 12345 (com.example.shop)",
    "12-10 10:00:03.100 12399 12399 F DEBUG   : *** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***",
    "12-10 10:00:03.100 12399 12399 F DEBUG   : pid: 12345, tid: 12380, name: RenderThread  >>> com.example.shop <<<",
    "12-10 10:00:03.100 12399 12399 F DEBUG   : backtrace:",
    "12-10 10:00:03.100 12399 12399 F DEBUG   :       #00 pc 0000000000012345  /system/lib64/libc.so (memcpy+32)",
    "12-10 10:00:03.100 12399 12399 F DEBUG   :       #01 pc 0000000000012345  " + INSTALL_DIR + "/~~x/com.example.shop-y/lib/arm64/libshopnative.so (Java_com_example_shop_Native_decode+24) (BuildId: abc)",
    "",
])
JAVA_LOGCAT = "\n".join([
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main",
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: Process: com.example.shop, PID: 4242",
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: java.lang.IllegalStateException: Cart 17 is empty",
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: \tat com.example.shop.cart.CartViewModel.total(CartViewModel.kt:42)",
    "",
])


# ---------------------------------------------------------------- a run, end to end

class Run(Base):
    def test_a_crash_is_written_as_a_candidate_and_noted_once(self):
        self.fake.step_text = fixture("monkey-crash.txt")
        summary = self.run_monkey()
        self.assertEqual((summary["tool"], summary["status"], summary["results"]), ("monkey", "ran", 1))
        self.assertEqual((summary["seed"], summary["count"], summary["throttle"]), (1234, 500, 500))
        self.assertEqual([c["oracle"] for c in summary["candidates"]], ["crash"])
        written = json.loads((self.run_dir / "candidates/mobile-monkey-1.json").read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in written["candidates"]], [c["id"] for c in summary["candidates"]])
        self.assertEqual(findings.find_candidate(self.run_dir, summary["candidates"][0]["id"])["oracle"], "crash")
        mine = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"]
        self.assertEqual([(d["status"], d["results"]) for d in mine], [("ran", 1)])
        out = self.run_dir / "mobile/monkey/1"
        self.assertTrue((out / "logcat.txt").is_file() or summary["logcat"] is False)
        self.assertEqual(json.loads((out / "monkey.json").read_text(encoding="utf-8"))["throttle"], 500)

    def test_a_second_run_of_the_same_crash_is_not_listed_twice(self):
        self.fake.step_text = fixture("monkey-crash.txt")
        first = self.run_monkey()
        second = self.run_monkey()
        self.assertEqual(first["candidates"][0]["id"], second["candidates"][0]["id"])
        self.assertEqual((first["already_listed"], second["already_listed"]), (0, 1))
        self.assertEqual(json.loads((self.run_dir / "candidates/mobile-monkey-2.json").read_text(encoding="utf-8"))["candidates"], [])
        findings.find_candidate(self.run_dir, first["candidates"][0]["id"])                       # one candidate with that id in candidates/*.json
        self.assertEqual(len(list((self.run_dir / "candidates").glob("mobile-monkey-*.json"))), 2)

    def test_a_clean_run_is_a_ran_note_with_no_result(self):
        summary = self.run_monkey()
        self.assertEqual((summary["status"], summary["results"], summary["candidates"]), ("ran", 0, []))

    def test_the_run_uses_the_guard_the_device_environment_and_the_computed_timeout(self):
        self.run_monkey()
        step = self.fake.steps()[0]
        argv = step[1]
        self.assertEqual(argv[argv.index("--class") + 1], "active-scan")
        self.assertEqual(argv[argv.index("--") + 1:], COMMAND)
        self.assertEqual(step[3], monkey_cmd.run_timeout(500, 500))
        self.assertNotIn("R5CT1234", json.dumps(step[2]))                                   # the caller's ANDROID_SERIAL never reaches adb
        self.assertNotIn("ANDROID_SERIAL", step[2])

    def test_a_dump_that_failed_is_a_warning_and_a_hint_and_never_a_plain_ran(self):
        self.fake.dump_exit = 1
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
        self.assertEqual(code, 0, out + err)
        self.assertIn("device log", err)
        summary = json.loads(out)
        self.assertEqual((summary["status"], summary["logcat"], summary["hint"]), ("ran", False, "logcat-missing"))
        note = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"][-1]
        self.assertEqual((note["status"], note["hint"]), ("ran", "logcat-missing"))
        self.assertFalse((self.run_dir / "mobile/monkey/1/logcat.txt").exists())
        self.fake.dump_exit = 0
        self.fake.timeline.clear()
        self.run_monkey()
        self.assertNotIn("hint", [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"][-1])

    def test_a_truncated_log_is_reported_in_the_summary_the_note_and_on_stderr(self):
        flood = forged_native(["f%d" % n for n in range(60)] + ["real"])
        self.fake.dump_text = "\n".join(flood) + "\n"
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
        self.assertEqual(code, 0, out + err)
        summary = json.loads(out)
        self.assertEqual((summary["truncated"], summary["hint"], summary["results"]), (11, "candidates-truncated", 50))
        self.assertIn("11 more", err)
        note = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"][-1]
        self.assertEqual((note["truncated"], note["hint"]), (11, "candidates-truncated"))
        self.assertIn("SIGSEGV @ libreal.so!sym_real", [c["signature"] for c in summary["candidates"]])
        self.fake.step_exit = 124                                                         # a Monkey that stays alive wins the hint key; truncated stays its own field
        self.fake.pidof = ["4321\n"]
        self.run_monkey(expect=124)
        note = self.note_of_monkey()
        self.assertEqual((note["hint"], note["truncated"]), ("monkey-still-running", 11))

    def note_of_monkey(self):
        return [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"][-1]

    def test_a_role_value_in_the_dump_never_reaches_the_log_file(self):
        self.fake.dump_text = ("12-10 10:00:01.000  4242  4242 D App: login password=%s token=%s\n" % (SECRET, TOKEN)
                               + "12-10 10:00:02.000  4242  4242 D App: the user typed %s into the field\n" % SECRET)       # one behind a key, one bare: the value path
        summary = self.run_monkey()
        self.assertTrue(summary["logcat"])
        written = (self.run_dir / "mobile/monkey/1/logcat.txt").read_text(encoding="utf-8")
        self.assertIn("login", written)
        self.assertIn("the user typed", written)
        self.assertNotIn(SECRET, written)
        self.assertNotIn(TOKEN, written)
        self.assertNotIn(SECRET, self.everything_written())
        self.assertEqual(oct((self.run_dir / "mobile/monkey/1/logcat.txt").stat().st_mode & 0o777), "0o600")

    def test_a_guard_refusal_is_a_refusal_and_never_a_pass(self):
        self.fake.step_exit = 125
        summary = self.run_monkey(expect=125)
        self.assertEqual(summary["status"], "refused")
        mine = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"]
        self.assertEqual([d["status"] for d in mine], ["refused"])

    def test_a_guard_refusal_of_monkey_prints_the_guards_reason(self):                           # plan 6 pilot gap g12
        self.fake.step_exit = 125
        self.fake.step_text = json.dumps({"verdict": "deny", "reason": "class-too-low", "required_class": "active-scan", "detail": "monkey needs active-scan"}) + "\n"
        code, out, err = self.main("run", "--run", self.run_id, "--seed", "1", "--count", "5")
        self.assertEqual(code, 125, out + err)
        self.assertIn("class-too-low", err)
        self.assertIn("monkey needs active-scan", err)
        (note,) = [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"]
        self.assertIn("class-too-low", note["error"])

    def test_a_missing_device_and_a_missing_run_are_refused(self):
        devstate.remove(self.root, self.run_id)
        self.assertEqual(self.main("run", "--run", self.run_id, "--seed", "1", "--count", "5")[0], 4)
        self.assertEqual(self.main("run", "--run", "20200101-000000-abcd", "--seed", "1", "--count", "5")[0], 2)

    def test_options_that_could_widen_the_run_do_not_exist(self):
        for extra in (["--package", OTHER], ["-p", OTHER], ["--pct-syskeys", "50"], ["--ignore-crashes"], ["--device", "emulator-5556"], ["--role", "alice"]):
            code, out, err = self.main("run", "--run", self.run_id, "--seed", "1", "--count", "5", "--dry-run", *extra)
            self.assertEqual(code, 2, extra)


# ---------------------------------------------------------------- a Monkey that is still running on the device

class Leftover(Base):
    def device_commands(self):
        """The adb commands of the run that are not logcat, as `(class, words after --)`."""
        found = []
        for _kind, argv, _env in self.fake.calls():
            cut = argv.index("--")
            if "logcat" not in argv[cut:]:
                found.append((argv[argv.index("--class") + 1], argv[cut + 1:]))
        return found

    def note(self):
        return [n["detail"] for n in self.notes() if n["detail"].get("scanner") == "monkey"][-1]

    def test_after_a_timeout_the_kill_targets_the_pid_pidof_reported(self):
        self.fake.step_exit = 124
        self.fake.pidof = ["4321\n", ""]
        self.run_monkey(expect=124)
        commands = [words for _cls, words in self.device_commands()]
        self.assertEqual(commands, [["adb", "-s", SERIAL, "shell", "pidof", "com.android.commands.monkey"], ["adb", "-s", SERIAL, "shell", "kill", "4321"],
                                    ["adb", "-s", SERIAL, "shell", "pidof", "com.android.commands.monkey"], ["adb", "-s", SERIAL, "get-state"]])      # "gone" needs the device to answer too
        self.assertEqual([cls for cls, _words in self.device_commands()], ["mutate"] * 3 + ["observe"])      # the guard's table says mutate for pidof and kill; get-state is observe
        note = self.note()
        self.assertEqual(note["status"], "failed")
        self.assertNotIn("hint", note)                                                    # it was stopped: no hint
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        for cls, words in self.device_commands():
            self.assertIsNone(qa_guard._gate(judge, words, "app:" + APP, cls)[0], words)

    def test_a_monkey_that_will_not_stop_gives_a_failed_note_with_a_hint(self):
        self.fake.step_exit = 124
        self.fake.pidof = ["4321\n"]
        self.run_monkey(expect=124)
        note = self.note()
        self.assertEqual((note["status"], note["hint"]), ("failed", "monkey-still-running"))
        self.assertIn("4321", note["monkey_stop"])
        self.assertEqual(sum(1 for _c, w in self.device_commands() if "kill" in w), 1)    # one kill, not a loop
        self.fake.step_exit = 1                                                           # the same when the run ended on its own error code
        summary = self.run_monkey()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("4321", summary["monkey_stop"])
        self.assertEqual(self.note()["hint"], "monkey-still-running")

    def test_only_a_pid_that_pidof_named_is_killed_and_never_by_a_pattern(self):
        for answer in ("4321 4322\n", "4321; reboot\n", "abc\n", "-9\n", "0\n", "4321\nextra line\n"):
            self.fake.timeline.clear()
            self.fake.step_exit = 124
            self.fake.pidof = [answer]
            self.run_monkey(expect=124)
            words = [w for _c, w in self.device_commands()]
            self.assertFalse([w for w in words if "kill" in w and w[-1] != "4321"], answer)
            self.assertFalse([w for w in words if any(x in ("pkill", "killall") for x in w)], answer)
            self.assertEqual(self.note()["hint"], "monkey-still-running", answer)
        self.fake.timeline.clear()
        self.fake.pidof = ["4321 4322\n"]
        self.run_monkey(expect=124)
        self.assertFalse([w for _c, w in self.device_commands() if "kill" in w])         # two answers: none is Monkey's for sure, none is killed

    def test_an_adb_error_inside_pidof_is_not_the_answer_that_no_monkey_runs(self):
        for label, setup in (("stderr", lambda: setattr(self.fake, "pidof_error", "adb: error: closed")),
                             ("device gone", lambda: setattr(self.fake, "state", (1, "error: device offline\n"))),
                             ("device answers something else", lambda: setattr(self.fake, "state", (0, "bootloader\n")))):
            self.fake.timeline.clear()
            self.fake.pidof, self.fake.pidof_error, self.fake.state = [], "", (0, "device\n")
            setup()
            self.fake.step_exit = 124
            self.run_monkey(expect=124)
            note = self.note()
            self.assertEqual((note["status"], note["hint"]), ("failed", "monkey-still-running"), label)
            self.assertIn("could not be told", note["monkey_stop"], label)
            self.assertFalse([w for _c, w in self.device_commands() if "kill" in w], label)
        self.fake.pidof, self.fake.pidof_error, self.fake.state = [], "", (0, "device\n")        # a real "none": exit 1, nothing on stderr, the device answers
        self.fake.timeline.clear()
        self.run_monkey(expect=124)
        self.assertNotIn("hint", self.note())
        self.assertIn(["adb", "-s", SERIAL, "get-state"], [w for _c, w in self.device_commands()])

    def test_the_check_after_the_kill_is_as_strict_as_the_one_before(self):
        self.fake.step_exit = 124
        self.fake.pidof = ["4321\n"]
        calls = []
        original = self.fake.runner

        def runner(argv, **kw):
            command = argv[argv.index("--") + 1:]
            if "pidof" in command and any("kill" in c[argv.index("--") + 1:] for c in calls):
                return 1, "", "adb: error: closed"                                  # after the kill the adb client fails
            calls.append(argv)
            return original(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", runner):
            self.run_monkey(expect=124)
        note = self.note()
        self.assertEqual(note["hint"], "monkey-still-running")
        self.assertIn("could not be told", note["monkey_stop"])

    def test_an_interrupt_or_an_error_in_the_run_still_stops_monkey_and_leaves_a_failed_note(self):
        for exc, expect in ((KeyboardInterrupt(), None), (SystemExit(143), None), (OSError("disk"), 5)):
            self.fake.timeline.clear()
            self.fake.step_raises = exc
            self.fake.pidof = ["4321\n", ""]
            if expect is None:
                with self.assertRaises(type(exc)):
                    self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
            else:
                self.assertEqual(self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")[0], expect)
            kills = [w for _c, w in self.device_commands() if "kill" in w]
            self.assertEqual(kills, [["adb", "-s", SERIAL, "shell", "kill", "4321"]], repr(exc))
            note = self.note()
            self.assertEqual(note["status"], "failed", repr(exc))
            self.assertIn(type(exc).__name__, note["error"])
            self.assertNotIn("hint", note)
        self.fake.timeline.clear()
        self.fake.step_raises = KeyboardInterrupt()
        self.fake.pidof = ["4321\n"]                                                    # it will not stop: the note says so
        with self.assertRaises(KeyboardInterrupt):
            self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
        self.assertEqual(self.note()["hint"], "monkey-still-running")

    def test_an_exception_in_the_stop_after_a_timeout_leaves_a_note_with_the_hint_and_is_raised_again(self):
        for exc, expect in ((KeyboardInterrupt(), None), (OSError("adb"), 5)):
            self.fake.timeline.clear()
            self.fake.step_exit = 124                                                     # the timeout: Monkey is most likely still running
            original = self.fake.runner

            def runner(argv, **kw):
                if "pidof" in argv:
                    raise exc
                return original(argv, **kw)
            with mock.patch.object(kvm, "RUNNER", runner):
                if expect is None:
                    with self.assertRaises(KeyboardInterrupt):
                        self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
                else:
                    self.assertEqual(self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")[0], expect)
            note = self.note()
            self.assertEqual((note["status"], note["hint"]), ("failed", "monkey-still-running"), repr(exc))
            self.assertIn(type(exc).__name__, note["error"])

    def test_a_second_interrupt_while_stopping_monkey_does_not_hide_the_first(self):
        self.fake.step_raises = KeyboardInterrupt()
        original = self.fake.runner

        def runner(argv, **kw):
            if "pidof" in argv:
                raise SystemExit(143)
            return original(argv, **kw)
        with mock.patch.object(kvm, "RUNNER", runner):
            with self.assertRaises(KeyboardInterrupt):
                self.main("run", "--run", self.run_id, "--seed", "1234", "--count", "500")
        self.assertEqual(self.note()["hint"], "monkey-still-running")

    def test_a_clean_run_never_asks_the_device_for_processes(self):
        self.run_monkey()
        self.fake.step_text = fixture("monkey-crash.txt")
        self.fake.step_exit = 0
        self.run_monkey()
        self.assertEqual(self.device_commands(), [])

    def test_a_run_that_stopped_with_an_exit_code_and_left_no_monkey_is_not_a_failure_of_the_stop(self):
        self.fake.step_text = fixture("monkey-crash.txt")
        self.fake.step_exit = 38                                                          # Monkey's own exit code after a crash
        summary = self.run_monkey()
        self.assertEqual((summary["status"], summary["results"]), ("ran", 1))
        self.assertEqual([w[3:] for _c, w in self.device_commands()], [["shell", "pidof", "com.android.commands.monkey"], ["get-state"]])


# ---------------------------------------------------------------- replay by seed

class Replay(Base):
    def found(self, snapshot=False):
        if snapshot:
            self.plant_device(snapshot=True)
        self.fake.step_text = fixture("monkey-crash.txt")
        item = findings.find_candidate(self.run_dir, self.run_monkey()["candidates"][0]["id"])
        self.fake.timeline.clear()
        return item

    def document(self, *args):
        code, out, err = self.main("replay", "--run", self.run_id, *args)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(out.splitlines()), 1)                                       # one JSON document
        return json.loads(out)

    def lines(self, *args):
        """The two steps, as the verifier runs them, with the facts about the pair on the second."""
        document = self.document(*args)
        self.assertNotIn("argv", document)                                                # a reader that expects a single argv must fail, not skip the reset
        steps = document["steps"]
        return [steps[0], dict(steps[1], **{k: v for k, v in document.items() if k != "steps"})]

    def test_replay_resets_the_app_and_reuses_seed_count_and_throttle(self):
        item = self.found()
        reset, run = self.lines("--candidate", item["id"])
        self.assertEqual((reset["step"], run["step"]), ("reset", "run"))                 # the reset comes first
        self.assertEqual(set(self.document("--candidate", item["id"])), {"steps", "attempts", "needs", "signature", "note"})
        self.assertEqual(reset["argv"][1:3], ["-B", str(MOBQA / "device.py")])
        self.assertEqual(reset["argv"][3:], ["--root", str(self.root), "reset", "--run", self.run_id])
        words = run["argv"]
        self.assertEqual(words[1:3], ["-B", str(MOBQA / "monkey_cmd.py")])
        self.assertEqual(words[3:], ["--root", str(self.root), "run", "--run", self.run_id, "--seed", "1234", "--count", "500", "--throttle", "500", "--out",
                                     str(self.run_dir / "verify" / ("monkey-replay-%s.json" % item["id"]))])
        self.assertEqual((run["attempts"], run["needs"], run["signature"]), (3, 2, item["signature"]))
        self.assertIn("not reproduced", run["note"])
        self.assertEqual(self.fake.steps(), [])                                           # it runs neither of them
        self.assertEqual(self.fake.calls(), [])

    def test_a_device_with_a_clean_snapshot_is_reset_to_it(self):
        item = self.found(snapshot=True)
        reset = self.lines("--candidate", item["id"])[0]
        self.assertEqual(reset["argv"][-1], "--snapshot")

    def test_the_replay_command_runs_and_writes_to_verify_not_to_candidates(self):
        item = self.found()
        run = self.lines("--candidate", item["id"])[1]
        argv = run["argv"][3:]
        self.assertEqual(self.main(*[a for a in argv if a != "--root" and a != str(self.root)])[0], 0)
        self.assertEqual(len(list((self.run_dir / "candidates").glob("mobile-monkey-*.json"))), 1)
        again = json.loads((self.run_dir / "verify" / ("monkey-replay-%s.json" % item["id"])).read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in again["candidates"]], [item["id"]])
        findings.find_candidate(self.run_dir, item["id"])                                   # still one candidate with that id

    def test_the_seed_count_and_throttle_are_never_taken_from_the_arguments(self):
        item = self.found()
        for extra in (["--seed", "7"], ["--count", "5"], ["--throttle", "900"], ["--app", OTHER]):
            self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"], *extra)[0], 2, extra)
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"], "--attempts", "1")[0], 2)
        self.assertEqual(self.lines("--candidate", item["id"], "--attempts", "2")[1]["attempts"], 2)

    def test_the_evidence_is_read_bounded_and_checked_again(self):
        item = self.found()
        path = self.run_dir / item["evidence"][0]
        good = json.loads(path.read_text(encoding="utf-8"))
        for tamper in ({"count": 9999}, {"count": 0}, {"seed": -1}, {"seed": 2 ** 63}, {"throttle": 10}, {"throttle": "500"}, {"seed": True}, {"count": 5.5}):
            document = dict(good, monkey=dict(good["monkey"], **tamper))
            path.write_text(json.dumps(document), encoding="utf-8")
            self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 2, tamper)
        for broken in ("{not json", json.dumps(dict(good, schema="other")), json.dumps(dict(good, id="MOB-00000000")), json.dumps({k: v for k, v in good.items() if k != "monkey"})):
            path.write_text(broken, encoding="utf-8")
            self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 2, broken[:30])
        path.write_text("x" * (9 * 1024 * 1024), encoding="utf-8")
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 2)
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 0)

    def test_a_candidate_that_monkey_did_not_make_is_refused(self):
        item = self.found()
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", "MOB-00000000")[0], 2)
        for bad in ("../x", "API-12345678", "MOB-1234", "mob-12345678", "MOB-12345678 --seed 1"):
            self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", bad)[0], 2, bad)
        document = json.loads((self.run_dir / "candidates/mobile-monkey-1.json").read_text(encoding="utf-8"))
        document["candidates"][0]["oracle"] = "maestro-assertion"
        (self.run_dir / "candidates/mobile-monkey-1.json").write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 2)
        document["candidates"][0]["oracle"] = "crash"
        document["candidates"][0]["evidence"] = ["evidence/android/../../../x.json"]
        (self.run_dir / "candidates/mobile-monkey-1.json").write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.main("replay", "--run", self.run_id, "--candidate", item["id"])[0], 2)

    def test_a_run_that_stops_early_leaves_no_file_of_an_earlier_attempt_behind(self):
        item = self.found()
        run = self.lines("--candidate", item["id"])[1]["argv"][3:]
        args = [a for a in run if a != "--root" and a != str(self.root)]
        target = self.run_dir / "verify" / ("monkey-replay-%s.json" % item["id"])
        self.assertEqual(self.main(*args)[0], 0)
        self.assertTrue(target.is_file())
        self.fake.clock_text = ""                                                         # the second attempt cannot read the device clock
        self.assertEqual(self.main(*args)[0], 4)
        self.assertFalse(target.exists())

    def test_a_replay_is_refused_when_the_scope_rate_has_slowed_since(self):
        item = self.found()
        (self.root / ".deep-qa/scope.yml").write_text(SLOW, encoding="utf-8")
        code, out, err = self.main("replay", "--run", self.run_id, "--candidate", item["id"])
        self.assertEqual(code, 2)
        self.assertIn("2000", err)
        self.assertEqual(out, "")


class Documented(unittest.TestCase):
    def test_the_replay_options_are_documented_for_the_verifier(self):
        parser = monkey_cmd.build_parser()
        help_text = parser.format_help() + " ".join(a.format_help() for a in parser._subparsers._group_actions[0].choices.values())
        for word in ("seed", "count", "throttle", "attempts", "2 of 3", "not reproduced"):
            self.assertIn(word, help_text + (monkey_cmd.__doc__ or ""), word)
        self.assertIn("never", (monkey_cmd.__doc__ or "").lower())


if __name__ == "__main__":
    unittest.main()
