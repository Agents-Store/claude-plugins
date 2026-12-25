"""Plan 4 task 9: `mobile_results.py`, what a Maestro run left behind as `MOB-` candidates.

The fixtures under `tests/fixtures/maestro/` are the documented shapes of Maestro 2.13.0's files (TOOLS 2.5), written by hand: Task 14 replaces them with recordings.
The folder the importer reads is built here the way `maestro_cmd.py test` leaves it: `report.xml`, `typed.json`, `artifacts/<flow>/...` and `logcat.txt`. The demo role
value must never be found in a candidate, an evidence file or a copied file.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import common
import devstate
import findings
import mobile_results
import secrets_scrub
import termtext
import state
from scope import draft_text
from unittest import mock

setUpModule, tearDownModule = module_scrub_scope()                 # `signature` scrubs for a named project

FIX = FIXTURES / "maestro"
APP = "com.example.shop"
SERIAL = "emulator-5554"
SECRET = "Pw-demo-ZZ-4471-secret"
TOKEN = "abcdef0123456789abcdef0123456789"
SCOPE = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": ".", "ids": {"android": APP}}]}).replace(
    "roles: []", "roles:\n  - name: alice\n    password: ${DEEP_QA_ALICE_PASSWORD}")
PNG = b"\x89PNG\r\n\x1a\n" + b"demo pixels " * 20
FLOWS = ("login", "checkout", "profile", "settings", "sync")
CLEAN = {name: False for name in FLOWS}

LOGCAT = "\n".join([
    "12-10 09:59:58.000  7777  7777 E AndroidRuntime: FATAL EXCEPTION: main",                              # a crash before the clean start: not this run's
    "12-10 09:59:58.000  7777  7777 E AndroidRuntime: Process: com.example.shop, PID: 7777",
    "12-10 09:59:58.000  7777  7777 E AndroidRuntime: java.lang.RuntimeException: before the run",
    "12-10 10:00:00.100   900   950 I ActivityManager: Start proc 4242:com.example.shop/u0a123 for next-top-activity {com.example.shop/.MainActivity}",
    "12-10 10:00:01.000  4242  4242 D App: login token=%s password=%s" % (TOKEN, SECRET),
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main",
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: Process: com.example.shop, PID: 4242",
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: java.lang.IllegalStateException: Cart 17 is empty, password=%s" % SECRET,
    "12-10 10:00:03.500  4242  4242 E AndroidRuntime: \tat com.example.shop.CartViewModel.total(CartViewModel.kt:42)",
    "12-10 10:00:03.600   900   950 I ActivityManager: Start proc 5151:com.example.shop/u0a123 for restart",
    "12-10 10:00:05.000  8888  8888 E AndroidRuntime: FATAL EXCEPTION: main",                              # another app's process
    "12-10 10:00:05.000  8888  8888 E AndroidRuntime: Process: com.example.other, PID: 8888",
    "12-10 10:00:05.000  8888  8888 E AndroidRuntime: java.lang.RuntimeException: not ours",
    "12-10 10:00:06.000  5151  5151 E AndroidRuntime: FATAL EXCEPTION: main",                              # the restarted process of the app
    "12-10 10:00:06.000  5151  5151 E AndroidRuntime: Process: com.example.shop, PID: 5151",
    "12-10 10:00:06.000  5151  5151 E AndroidRuntime: java.lang.NullPointerException: no cart",
    "",
])


def sha16(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE})
        self.run_id = state.new_run(self.root, "standard")
        self.run_dir = common.paths.run_dir(self.root, self.run_id)
        self.folder = self.run_dir / "mobile/maestro/1"
        self.folder.mkdir(parents=True)
        devstate.save(self.root, self.run_id, devstate.Device(backend="local-kvm", serial=SERIAL, api=35, adb_server=5037, app=APP, ssh=None, lease=None,
                                                              tunnels=[], emulator_pid=None))
        patch = mock.patch.dict(os.environ, {"DEEP_QA_ALICE_PASSWORD": SECRET})
        patch.start()
        self.addCleanup(patch.stop)
        self.write("report.xml", (FIX / "report.xml").read_text(encoding="utf-8"))
        self.sidecar(CLEAN)
        self.flow("checkout", commands=True, manifest=True, shot=True)
        self.flow("settings", crash=True)
        self.flow("sync", anr=True)

    def write(self, rel, text, binary=False):
        path = self.folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if binary:
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def sidecar(self, flows):
        self.write("typed.json", json.dumps({"schema": "deep-qa/maestro-typed@1", "flows": flows}))

    def flow(self, name, commands=False, manifest=False, shot=False, crash=False, anr=False):
        base = "artifacts/%s/" % name
        if commands:
            self.commands(base, "someone@example.test")
        if manifest:
            self.write(base + "manifest.json", (FIX / "manifest.json").read_text(encoding="utf-8"))
        if shot:
            self.write(base + "screenshots/step-004-assertConditionCommand-1.png", PNG, binary=True)
            self.write(base + "screenshots/step-001-tapOnElement-1.png", PNG + b"x", binary=True)
        if crash:
            self.write(base + "logs/crash-report.txt", (FIX / "crash-report.txt").read_text(encoding="utf-8"))
        if anr:
            self.write(base + "logs/anr-report.txt", (FIX / "anr-report.txt").read_text(encoding="utf-8"))
        self.write(base + "logs/maestro.log", "log\n")

    def commands(self, base, typed):
        """`commands.json` of the fixture, with the text of its `inputText` step replaced (the recorded shape types `${MAESTRO_PASSWORD}`)."""
        entries = json.loads((FIX / "commands.json").read_text(encoding="utf-8"))
        entries[2]["command"]["inputTextCommand"]["text"] = typed
        self.write(base + "commands.json", json.dumps(entries))

    def candidates(self):
        return mobile_results.candidates(self.folder, run_dir=self.run_dir)

    def by_oracle(self, out):
        found = {}
        for candidate in out["candidates"]:
            found.setdefault(candidate["oracle"], []).append(candidate)
        return found

    def evidence(self, candidate):
        return json.loads((self.run_dir / [e for e in candidate["evidence"] if e.endswith(".json")][0]).read_text(encoding="utf-8"))

    def outputs(self):
        """The text of every file the importer wrote: the evidence of the run and its candidates (never the run's inputs, which a test fills with secrets)."""
        text = []
        for folder in ("evidence", "candidates"):
            for path in (self.run_dir / folder).rglob("*"):
                if path.is_file() and path.suffix != ".png":
                    text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)


class Assertions(Base):
    def test_a_failed_assertion_becomes_a_maestro_assertion_candidate_with_the_step(self):
        out = self.candidates()
        (candidate,) = self.by_oracle(out)["maestro-assertion"]
        self.assertEqual((candidate["oracle_level"], candidate["surface"], candidate["kind"], candidate["severity"], candidate["flow"], candidate["route"]),
                         (2, "android", "bug", "high", "checkout", "checkout"))
        self.assertEqual(candidate["signature"], 'assertConditionCommand: Assertion is false: "Order placed" is visible')
        self.assertEqual(candidate["id"], "MOB-" + sha16("android|checkout|maestro-assertion|" + candidate["signature"])[:8])
        self.assertRegex(candidate["id"], r"^MOB-[0-9a-f]{8}$")
        self.assertEqual(candidate["reproductions"], {"passed": 1, "attempts": 1})
        self.assertEqual(candidate["env"], {"device": "emulator-5554 api 35"})
        evidence = self.evidence(candidate)
        self.assertEqual(evidence["step"]["index"], 4)                                          # the step comes from commands.json
        self.assertEqual((evidence["step"]["command"], evidence["step"]["status"]), ("assertConditionCommand", "FAILED"))
        self.assertIn("Order placed", evidence["step"]["args"])
        self.assertIn("Assertion is false", evidence["excerpt"])
        self.assertIn("step 4: assertConditionCommand", " ".join(candidate["steps"]))
        key = sha16("android|checkout|maestro-assertion|" + candidate["signature"])
        self.assertEqual(candidate["evidence"][0], "evidence/android/%s.json" % key)
        self.assertEqual(evidence["id"], candidate["id"])
        self.assertEqual(os.stat(str(self.run_dir / candidate["evidence"][0])).st_mode & 0o777, 0o600)

    def test_a_run_on_an_ios_simulator_is_the_ios_surface_with_its_evidence_under_evidence_ios(self):        # plan 4 task 15
        udid = "-".join("a" * n for n in (8, 4, 4, 4, 12))
        devstate.save(self.root, self.run_id, devstate.Device(backend="mac-ssh", serial=None, api=26, adb_server=None, app=APP, ssh="DEEP_QA_MAC_SSH", lease=None,
                                                              tunnels=[], emulator_pid=None, udid=udid))
        out = self.candidates()
        (candidate,) = self.by_oracle(out)["maestro-assertion"]
        self.assertEqual((candidate["surface"], candidate["env"]), ("ios", {"device": "iOS 26 simulator"}))
        key = sha16("ios|checkout|maestro-assertion|" + candidate["signature"])
        self.assertEqual(candidate["id"], "MOB-" + key[:8])
        self.assertEqual(candidate["evidence"][0], "evidence/ios/%s.json" % key)
        self.assertTrue((self.run_dir / "evidence/ios" / (key + ".json")).is_file())
        self.assertFalse((self.run_dir / "evidence/android").exists())
        self.assertTrue(all(name.startswith("evidence/ios/") for name in candidate["evidence"]))

    def test_a_passing_flow_gives_no_finding_and_a_locator_failure_is_not_a_candidate(self):
        out = self.candidates()
        self.assertNotIn("login", json.dumps(out["candidates"]))
        self.assertNotIn("profile", json.dumps([c["flow"] for c in out["candidates"]]))
        self.assertEqual([(o["flow"], o["message"]) for o in out["other"] if o["flow"] == "profile"],
                         [("profile", "Element not found: Text matching regex: Profile")])
        self.assertEqual((out["skipped"], out["over_limit"]), (0, 0))
        self.assertEqual(out["files"], 3)                                                         # the report and the two reports of the app

    def test_the_assertion_is_never_healed_by_the_importer_and_the_candidate_is_stored_by_find_candidate(self):
        out = self.candidates()
        (self.run_dir / "candidates").mkdir()
        (self.run_dir / "candidates/mobile-1.json").write_text(json.dumps(out), encoding="utf-8")
        for candidate in out["candidates"]:
            self.assertEqual(findings.find_candidate(self.run_dir, candidate["id"])["id"], candidate["id"])

    def test_a_failure_without_commands_json_is_still_read_from_its_message(self):
        shutil.rmtree(str(self.folder / "artifacts/checkout"))
        (candidate,) = self.by_oracle(self.candidates())["maestro-assertion"]
        self.assertEqual(candidate["signature"], 'Assertion is false: "Order placed" is visible')
        self.assertIsNone(self.evidence(candidate)["step"])

    def test_a_signature_does_not_change_with_numbers_and_hex_ids(self):
        self.assertEqual(mobile_results.signature("Cart 17 is empty at 0xdeadbeef12 after 3.5 s"), mobile_results.signature("Cart 99 is empty at 0xcafebabe34 after 8 s"))
        self.assertEqual(mobile_results.signature(""), "empty")
        self.assertLessEqual(len(mobile_results.signature("x " * 500)), mobile_results.SIGNATURE_CHARS)
        self.assertNotIn(SECRET, mobile_results.signature("password=%s" % SECRET))

    def test_the_excerpt_is_masked_and_at_most_2_kb(self):
        long = "Assertion is false: " + "y" * 5000 + " " + SECRET
        self.write("artifacts/checkout/commands.json", json.dumps([{"command": {"assertConditionCommand": {}}, "metadata": {"status": "FAILED", "error": {"message": long}}}]))
        (candidate,) = self.by_oracle(self.candidates())["maestro-assertion"]
        excerpt = self.evidence(candidate)["excerpt"]
        self.assertLessEqual(len(excerpt.encode("utf-8")), 2048)
        self.assertNotIn(SECRET, excerpt)
        self.assertNotIn(SECRET, self.outputs())


class Reports(Base):
    def test_crash_and_anr_reports_become_level_one_candidates(self):
        found = self.by_oracle(self.candidates())
        (crash,) = found["crash"]
        (anr,) = found["anr"]
        self.assertEqual((crash["oracle_level"], crash["flow"], crash["severity"]), (1, "settings", "high"))
        self.assertEqual((anr["oracle_level"], anr["flow"], anr["severity"]), (1, "sync", "medium"))
        self.assertEqual(crash["signature"], "java.lang.IllegalStateException: Cart is empty")
        self.assertEqual(anr["signature"], "ANR in com.example.shop (com.example.shop/.SyncActivity)")
        self.assertEqual(crash["id"], "MOB-" + sha16("android|settings|crash|" + crash["signature"])[:8])
        self.assertIn("CartViewModel.total", self.evidence(crash)["excerpt"])
        self.assertIn("Input dispatching timed out", self.evidence(anr)["excerpt"])
        self.assertEqual(self.evidence(anr)["step"], None)

    def test_a_report_of_a_flow_that_passed_is_still_a_candidate_and_an_empty_one_is_not(self):
        self.write("artifacts/login/logs/crash-report.txt", (FIX / "crash-report.txt").read_text(encoding="utf-8"))
        self.assertEqual(sorted(c["flow"] for c in self.by_oracle(self.candidates())["crash"]), ["login", "settings"])
        self.write("artifacts/login/logs/crash-report.txt", "  \n")
        self.assertEqual([c["flow"] for c in self.by_oracle(self.candidates())["crash"]], ["settings"])

    def test_the_same_failure_on_two_flows_is_two_candidates_and_on_one_flow_is_one(self):
        self.write("artifacts/login/logs/crash-report.txt", (FIX / "crash-report.txt").read_text(encoding="utf-8"))
        ids = {c["id"] for c in self.by_oracle(self.candidates())["crash"]}
        self.assertEqual(len(ids), 2)

    def test_logcat_fatals_count_only_the_apps_own_processes_after_the_clean_start(self):
        self.write("logcat.txt", LOGCAT)
        found = self.by_oracle(self.candidates())["logcat-fatal"]
        self.assertEqual(sorted(c["signature"] for c in found), ["java.lang.IllegalStateException: Cart N is empty, password=***", "java.lang.NullPointerException: no cart"])
        for candidate in found:
            self.assertEqual((candidate["oracle_level"], candidate["route"], candidate["surface"]), (1, "app", "android"))
            self.assertNotIn("flow", candidate)
            self.assertNotIn("RuntimeException", json.dumps(candidate))                         # the crash before the start and the other app's are left out
        self.assertEqual(mobile_results.logcat_fatals(LOGCAT, "com.example.other"), [])
        self.assertEqual(mobile_results.logcat_fatals("\n".join(LOGCAT.split("\n")[3:]), "com.example"), [])     # a package that only starts alike is another one

    def test_logcat_with_no_start_of_the_app_has_no_clean_start_and_counts_nothing(self):
        self.write("logcat.txt", "\n".join(line for line in LOGCAT.split("\n") if "Start proc" not in line))
        self.assertNotIn("logcat-fatal", self.by_oracle(self.candidates()))

    def test_logcat_excerpts_are_masked(self):
        self.write("logcat.txt", LOGCAT)
        out = self.candidates()
        for candidate in self.by_oracle(out)["logcat-fatal"]:
            text = json.dumps(candidate) + json.dumps(self.evidence(candidate))
            self.assertNotIn(SECRET, text)
            self.assertNotIn(TOKEN, text)
        (first,) = [c for c in self.by_oracle(out)["logcat-fatal"] if "IllegalState" in c["signature"]]
        excerpt = self.evidence(first)["excerpt"]
        self.assertIn("***", excerpt)                                                            # a password= pair is hidden by shape and by value
        self.assertIn("FATAL EXCEPTION", excerpt)
        self.assertNotIn(SECRET, self.outputs())
        self.assertNotIn("password=" + SECRET, mobile_results.signature("password=" + SECRET))

    def test_a_logcat_with_unreadable_lines_and_no_app_is_ignored(self):
        self.write("logcat.txt", b"\xff\xfe not logcat \x00\n\n12-10 broken\n", binary=True)
        self.assertNotIn("logcat-fatal", self.by_oracle(self.candidates()))
        devstate.remove(self.root, self.run_id)
        self.write("logcat.txt", LOGCAT)
        self.assertNotIn("logcat-fatal", self.by_oracle(self.candidates()))                      # no device record, no package, no process to follow


class SplitSecrets(Base):                                            # final fix wave C9 (Task 11): strip first, then mask
    def test_visible_cuts_escape_sequences_and_invisible_characters_and_keeps_line_breaks(self):
        self.assertEqual(mobile_results.visible("a\x1b[0mb\u200bc\u202ed\u00ade\ttab\nline\r\n"), "abcde\ttab\nline\r\n")
        self.assertEqual(mobile_results.visible("plain"), "plain")
        self.assertEqual(mobile_results.visible(None), "None")

    def test_a_secret_that_an_escape_sequence_or_a_zero_width_character_splits_is_masked_in_every_text(self):
        splits = (SECRET[:6] + "\x1b[0m" + SECRET[6:], SECRET[:8] + "\u200b" + SECRET[8:], SECRET[:3] + "\x1b[31m" + SECRET[3:12] + "\u2060" + SECRET[12:], SECRET[:5] + "\u202e" + SECRET[5:])
        for split in splits:
            self.assertNotIn(SECRET, split)                                                                 # the mask on the raw text would have missed it
            long = "Assertion is false: " + split
            self.write("artifacts/checkout/commands.json", json.dumps([{"command": {"assertConditionCommand": {}}, "metadata": {"status": "FAILED", "error": {"message": long}}}]))
            (candidate,) = self.by_oracle(self.candidates())["maestro-assertion"]
            shown = json.dumps(candidate) + json.dumps(self.evidence(candidate))
            self.assertNotIn(SECRET, shown)
            self.assertNotIn(SECRET, mobile_results.visible(shown))
            with secrets_scrub.active(secrets_scrub.root_of(self.run_dir)):
                for clipped in (mobile_results._clip(split), mobile_results.signature("password=" + split), mobile_results._excerpt(split)):
                    self.assertNotIn(SECRET, mobile_results.visible(clipped), split)


class OneStripper(Base):                                           # plan 5 task 2 (PF-7): `visible` is `termtext`'s, equivalent to the plan 4 function on plan 4's own inputs
    @staticmethod
    def plan4_visible(text):
        """The function plan 4 shipped, written out: CSI sequences cut by a regex, then every Cc and Cf character but a line break and a tab."""
        import re
        import unicodedata
        plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", str(text))
        return "".join(ch for ch in plain if ch in "\n\r\t" or unicodedata.category(ch) not in ("Cc", "Cf"))

    def test_visible_is_the_one_stripper(self):
        self.assertIs(mobile_results.visible, termtext.visible)
        self.assertEqual(mobile_results.visible("a\x1b[0mb"), termtext.clean("a\x1b[0mb", tokens=False).text)

    def test_visible_equals_the_plan_4_function_on_the_plan_4_fixtures_and_three_hostile_inputs(self):
        texts = [LOGCAT, SECRET, TOKEN]
        for folder in ("maestro", "monkey"):
            for path in sorted((FIXTURES / folder).rglob("*")):
                if path.is_file() and path.suffix in (".xml", ".json", ".txt", ".log", ".yaml", ".yml", ""):
                    texts.append(path.read_bytes().decode("utf-8", "replace"))
        self.assertGreater(len(texts), 8)
        hostile = ("a\x1b[0mb\u200bc\u202ed\u00ade\ttab\nline\r\n", SECRET[:6] + "\x1b[31;1m" + SECRET[6:12] + "\u2060" + SECRET[12:], "x\x1b[?25l\x85y\x9fz\x00\x08\u200f\r\n")
        for text in texts + list(hostile):
            self.assertEqual(mobile_results.visible(text), self.plan4_visible(text), text[:60])

    def test_the_intended_differences_are_pinned(self):                                                  # what the shared stripper does beyond plan 4's: whole sequences, not just their ESC
        self.assertEqual(self.plan4_visible("x\x1b]0;title\x07y"), "x]0;titley")
        self.assertEqual(mobile_results.visible("x\x1b]0;title\x07y"), "xy")
        self.assertEqual(mobile_results.visible("a\ufe0fb"), "ab")                                         # a variation selector is cut too

    def test_the_monkey_text_filter_cuts_the_same_sequences(self):
        self.assertEqual(mobile_results._visible("a\x1b]0;t\x07b\u202ec\td  e\nf"), "abc d e\nf")


class Images(Base):
    def kept(self, out):
        return [e for c in out["candidates"] for e in c["evidence"] if e.endswith(".png")]

    def test_a_flow_that_typed_no_role_value_keeps_the_screenshot_of_the_failing_step(self):
        out = self.candidates()
        (candidate,) = self.by_oracle(out)["maestro-assertion"]
        names = [e for e in candidate["evidence"] if e.endswith(".png")]
        self.assertEqual(len(names), 1)                                                          # the manifest names one picture
        self.assertIn("step-004", names[0])
        self.assertTrue((self.run_dir / names[0]).is_file())
        self.assertEqual(os.stat(str(self.run_dir / names[0])).st_mode & 0o777, 0o600)
        self.assertEqual(self.evidence(candidate)["images"], names)
        (self.folder / "artifacts/checkout/manifest.json").unlink()                              # without a manifest every picture of the folder, the failing step's first
        (candidate,) = self.by_oracle(self.candidates())["maestro-assertion"]
        names = [e for e in candidate["evidence"] if e.endswith(".png")]
        self.assertEqual(len(names), 2)
        self.assertIn("step-004", names[0])
        self.assertIn("step-001", names[1])

    def test_images_of_a_flow_that_typed_a_secret_are_dropped(self):               # Review Focus 3
        self.sidecar(dict(CLEAN, checkout=True))
        out = self.candidates()
        self.assertEqual(self.kept(out), [])
        self.assertFalse((self.run_dir / "evidence/android").is_dir() and list((self.run_dir / "evidence/android").rglob("*.png")))
        self.assertEqual(len(self.by_oracle(out)["maestro-assertion"]), 1)                       # the candidate stays, its evidence is the masked text
        self.assertIn("Assertion is false", self.evidence(self.by_oracle(out)["maestro-assertion"][0])["excerpt"])

    def test_no_sidecar_or_a_flow_it_does_not_list_keeps_no_image(self):
        (self.folder / "typed.json").unlink()
        self.assertEqual(self.kept(self.candidates()), [])
        self.sidecar({"login": False})
        self.assertEqual(self.kept(self.candidates()), [])
        self.write("typed.json", "not json")
        self.assertEqual(self.kept(self.candidates()), [])
        self.write("typed.json", json.dumps({"schema": "deep-qa/maestro-typed@1", "flows": {"checkout": "no"}}))
        self.assertEqual(self.kept(self.candidates()), [])

    def test_commands_json_that_shows_a_hidden_or_referenced_role_value_drops_the_images_too(self):
        for typed in ("${MAESTRO_PASSWORD}", "***", SECRET):
            self.commands("artifacts/checkout/", typed)
            self.assertEqual(self.kept(self.candidates()), [], typed)
        self.commands("artifacts/checkout/", "someone@example.test")
        self.assertNotEqual(self.kept(self.candidates()), [])

    def test_an_image_that_holds_a_secret_value_is_not_copied_and_a_link_is_not_followed(self):
        (self.folder / "artifacts/checkout/manifest.json").unlink()
        self.write("artifacts/checkout/screenshots/step-004-assertConditionCommand-1.png", PNG + SECRET.encode(), binary=True)
        out = self.candidates()
        self.assertEqual(len(self.kept(out)), 1)                                                  # the other picture
        self.assertGreaterEqual(out["skipped"], 1)
        outside = make_project(self, {"x.png": "x"})
        (self.folder / "artifacts/checkout/screenshots/step-004-assertConditionCommand-1.png").unlink()
        (self.folder / "artifacts/checkout/screenshots/step-004-assertConditionCommand-1.png").symlink_to(outside / "x.png")
        self.assertEqual(len(self.kept(self.candidates())), 1)

    def test_a_manifest_that_names_a_file_outside_the_flow_is_not_followed(self):
        self.write("artifacts/checkout/manifest.json", json.dumps({"files": {"screenshots": ["../../../report.xml", str(self.folder / "report.xml"), "screenshots/../../x.png"]}}))
        self.assertEqual(self.kept(self.candidates()), [])


class Purge(Base):
    """`purge_images`: what a typed flow's run left on disk. Default deny: no sidecar, no picture."""
    SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov")

    def plant(self):
        for sub, flows in (("artifacts", ("login", "checkout", "unlisted")), ("debug", ("",))):
            for flow in flows:
                for name in ("shot.png", "shot.JPG", "shot.jpeg", "a.gif", "a.webp", "rec/v.mp4", "rec/v.mov", "log.txt"):
                    self.write("/".join(p for p in (sub, flow, name) if p), b"data", binary=True)

    def pictures(self):
        return sorted(str(p.relative_to(self.folder)) for p in self.folder.rglob("*")
                      if p.is_file() and p.suffix.lower() in self.SUFFIXES and str(p.relative_to(self.folder)).startswith(("artifacts/", "debug/")))

    def test_the_pictures_of_a_typed_flow_and_of_an_unlisted_one_are_deleted_and_a_clean_flows_are_kept(self):
        self.plant()
        before = len(self.pictures())
        self.sidecar({"login": True, "checkout": False})
        deleted = mobile_results.purge_images(self.folder)
        kept = self.pictures()
        self.assertEqual(sorted({n.split("/")[1] for n in kept}), ["checkout"])               # the typed flow, the unlisted one and debug/ (a flow typed) are gone
        self.assertEqual(deleted, before - len(kept))
        self.assertTrue((self.folder / "artifacts/login/log.txt").is_file())                    # only pictures and recordings are deleted
        self.assertEqual(mobile_results.purge_images(self.folder), 0)

    def test_without_a_typed_flow_debug_pictures_stay_and_a_missing_or_bad_sidecar_deletes_everything(self):
        self.plant()
        self.sidecar({"login": False, "checkout": False})
        mobile_results.purge_images(self.folder)
        kept = self.pictures()
        self.assertEqual(sorted({n.split("/")[1] for n in kept if n.startswith("artifacts/")}), ["checkout", "login"])
        self.assertEqual(len([n for n in kept if n.startswith("debug/")]), 7)
        for broken in (None, "not json", json.dumps({"schema": "x", "flows": {}}), json.dumps({"schema": "deep-qa/maestro-typed@1", "flows": {"login": "no"}})):
            self.plant()
            if broken is None:
                (self.folder / "typed.json").unlink()
            else:
                self.write("typed.json", broken)
            mobile_results.purge_images(self.folder)
            self.assertEqual(self.pictures(), [], broken)

    def test_a_link_is_removed_and_never_followed_and_a_linked_artifacts_folder_is_left_alone(self):
        outside = make_project(self, {"keep.png": "x", "elsewhere/a.png": "x"})
        self.sidecar({"login": True})
        self.write("artifacts/login/a.txt", "x")
        (self.folder / "artifacts/login/link.png").symlink_to(outside / "keep.png")
        mobile_results.purge_images(self.folder)
        self.assertFalse((self.folder / "artifacts/login/link.png").is_symlink())
        self.assertTrue((outside / "keep.png").is_file())
        shutil.rmtree(str(self.folder / "artifacts"))
        (self.folder / "artifacts").symlink_to(outside / "elsewhere")
        mobile_results.purge_images(self.folder)
        self.assertTrue((outside / "elsewhere/a.png").is_file())


class Hostile(Base):
    def test_hostile_report_is_bounded(self):
        cases = {
            "100 MB": None,
            "deep nesting": "<testsuites>" + "<a>" * 10000 + "</a>" * 10000 + "</testsuites>",
            "a doctype": '<!DOCTYPE testsuites [<!ENTITY a "x">]><testsuites><testsuite><testcase name="login" status="ERROR"><failure>&a;</failure></testcase></testsuite></testsuites>',
            "an entity": '<?xml version="1.0"?><!ENTITY a "x"><testsuites/>',
            "not xml": "this is not xml at all",
            "an empty file": "",
            "a lower-case doctype": "<!doctype x><testsuites/>",
        }
        for label, text in cases.items():
            if text is None:
                with open(str(self.folder / "report.xml"), "wb") as handle:
                    handle.truncate(100 * 1024 * 1024)                                        # a sparse 100 MB file: nothing is read past the limit
            else:
                self.write("report.xml", text)
            out = self.candidates()
            self.assertEqual((out["skipped"] >= 1, [c for c in out["candidates"] if c["oracle"] == "maestro-assertion"]), (True, []), label)
            with self.assertRaises(ValueError, msg=label):
                mobile_results.passed_flows(self.folder / "report.xml")

    def test_a_declaration_inside_a_cdata_section_or_a_comment_is_text_and_the_failing_case_is_still_read(self):         # final fix wave C8
        for hiding in ('<![CDATA[ <!DOCTYPE a [<!ENTITY b "c">]> ]]>', '<!-- <!DOCTYPE a> -->', '<?pi <!DOCTYPE a> ?>'):
            self.write("report.xml", '<testsuites><testsuite><testcase name="login" status="ERROR"><failure message="Assertion is false">%s</failure></testcase></testsuite></testsuites>' % hiding)
            self.assertEqual(mobile_results.flow_outcomes(self.folder / "report.xml"), {"login": False}, hiding)       # the report is read: a failing run cannot hide behind its own text
            self.assertEqual(mobile_results.failed_count(self.folder / "report.xml"), 1, hiding)
        self.write("report.xml", '<!-- a --><!DOCTYPE testsuites [<!ENTITY a "x">]><testsuites><testsuite><testcase name="login" status="ERROR"><failure>&a;</failure></testcase></testsuite></testsuites>')
        with self.assertRaises(ValueError):                                                                         # a real declaration, even after a comment, is still refused
            mobile_results.failed_count(self.folder / "report.xml")

    def test_an_unreadable_report_is_a_failed_run_for_the_test_command_never_nothing(self):
        self.write("report.xml", '<!DOCTYPE testsuites><testsuites/>')
        with self.assertRaises(ValueError):                                                                         # `maestro_cmd.py test` counts with this: scanrun.finish turns it into status `failed`
            mobile_results.failed_count(self.folder / "report.xml")

    def test_ten_thousand_cases_are_cut_at_the_limit_and_counted(self):
        body = "".join('<testcase name="f%d" status="SUCCESS"/>' % n for n in range(10000))
        self.write("report.xml", "<testsuites><testsuite>%s</testsuite></testsuites>" % body)
        out = self.candidates()
        self.assertEqual(out["over_limit"], 10000 - mobile_results.LIMITS["cases"])
        self.assertEqual(len(mobile_results.passed_flows(self.folder / "report.xml")), mobile_results.LIMITS["cases"])

    def test_invalid_utf8_is_read_with_replacement(self):
        self.write("report.xml", b'<testsuites><testsuite><testcase name="checkout" status="ERROR"><failure>Assertion is false: "\xff\xfe Order" is visible</failure></testcase>'
                                 b'</testsuite></testsuites>', binary=True)
        shutil.rmtree(str(self.folder / "artifacts/checkout"))
        (candidate,) = self.by_oracle(self.candidates())["maestro-assertion"]
        self.assertIn("�", candidate["actual"])

    def test_a_report_that_is_a_link_or_a_folder_is_skipped(self):
        (self.folder / "report.xml").unlink()
        outside = make_project(self, {"r.xml": (FIX / "report.xml").read_text(encoding="utf-8")})
        (self.folder / "report.xml").symlink_to(outside / "r.xml")
        out = self.candidates()
        self.assertEqual(self.by_oracle(out).get("maestro-assertion"), None)
        self.assertGreaterEqual(out["skipped"], 1)
        (self.folder / "report.xml").unlink()
        (self.folder / "report.xml").mkdir()
        self.assertGreaterEqual(self.candidates()["skipped"], 1)

    def test_hostile_json_and_logs_are_bounded(self):
        self.write("artifacts/checkout/commands.json", "[" * 5000 + "]" * 5000)
        self.write("artifacts/checkout/manifest.json", "{" * 5000)
        self.write("artifacts/settings/logs/crash-report.txt", b"\xff" * (mobile_results.LIMITS["text_bytes"] * 3), binary=True)
        out = self.candidates()
        self.assertIn("maestro-assertion", self.by_oracle(out))                                   # the failing message still comes from the report
        self.assertEqual(self.evidence(self.by_oracle(out)["maestro-assertion"][0])["step"], None)
        (crash,) = self.by_oracle(out)["crash"]
        self.assertLessEqual(len(self.evidence(crash)["excerpt"].encode("utf-8")), 2048)
        self.write("artifacts/checkout/commands.json", json.dumps([{"command": {"tapOnElement": {}}, "metadata": {"status": "COMPLETED"}}] * 25000))
        self.assertIn("maestro-assertion", self.by_oracle(self.candidates()))

    def test_a_folder_that_is_a_link_is_not_followed_for_flows(self):
        outside = make_project(self, {"checkout/commands.json": (FIX / "commands.json").read_text(encoding="utf-8")})
        shutil.rmtree(str(self.folder / "artifacts"))
        (self.folder / "artifacts").mkdir()
        (self.folder / "artifacts/checkout").symlink_to(outside / "checkout")
        self.assertIsNone(self.evidence(self.by_oracle(self.candidates())["maestro-assertion"][0])["step"])


    def test_a_folder_on_the_way_that_is_a_link_is_never_read_from(self):
        outside = make_project(self, {"logs/crash-report.txt": (FIX / "crash-report.txt").read_text(encoding="utf-8"),
                                      "screenshots/step-004-assertConditionCommand-1.png": PNG.decode("latin-1")})
        (self.folder / "artifacts/login").mkdir(parents=True)
        (self.folder / "artifacts/login/logs").symlink_to(outside / "logs")                      # the flow's own folder is real, its logs are a link
        (self.folder / "artifacts/checkout/screenshots").rename(self.folder / "artifacts/checkout/pictures")
        (self.folder / "artifacts/checkout/screenshots").symlink_to(outside / "screenshots")
        self.write("artifacts/login/commands.json", "[]")
        out = self.candidates()
        self.assertEqual(sorted(c["flow"] for c in self.by_oracle(out)["crash"]), ["settings"])
        self.assertEqual([e for c in out["candidates"] for e in c["evidence"] if e.endswith(".png")], [])
        shutil.rmtree(str(self.folder / "artifacts"))
        (self.folder / "artifacts").symlink_to(outside)                                           # the whole artifacts folder is a link
        out = self.candidates()
        self.assertEqual([c["oracle"] for c in out["candidates"]], ["maestro-assertion"])
        self.assertIsNone(self.evidence(out["candidates"][0])["step"])


class Passed(Base):
    def test_passed_flows_are_the_names_of_the_flows_that_passed(self):
        self.assertEqual(mobile_results.passed_flows(self.folder / "report.xml"), ["login"])
        self.write("report.xml", '<testsuites><testsuite><testcase name="b" status="SUCCESS"/><testcase name="a" status="SUCCESS"/><testcase name="a" status="SUCCESS"/>'
                                 '<testcase name="c" status="WARNING"/><testcase name="d" status="SUCCESS"><failure/></testcase><testcase name="e"><skipped/></testcase>'
                                 '<testcase name="f" status="ERROR"/><testcase id="g" status="SUCCESS"/></testsuite></testsuites>')
        self.assertEqual(mobile_results.passed_flows(self.folder / "report.xml"), ["a", "b", "g"])
        self.assertEqual(mobile_results.failed_count(self.folder / "report.xml"), 2)

    def test_flow_outcomes_name_every_flow_of_the_report_with_whether_it_passed(self):       # codify: the newest report that names a flow decides
        self.write("report.xml", '<testsuites><testsuite><testcase name="a" status="SUCCESS"/><testcase name="a" status="SUCCESS"/>'
                                 '<testcase name="b" status="SUCCESS"/><testcase name="b" status="ERROR"/><testcase name="c" status="WARNING"/>'
                                 '<testcase name="d" status="SUCCESS"><failure/></testcase><testcase name="e"><skipped/></testcase>'
                                 '<testcase id="g" status="SUCCESS"/><testcase status="SUCCESS"/></testsuite></testsuites>')
        self.assertEqual(mobile_results.flow_outcomes(self.folder / "report.xml"),
                         {"a": True, "b": False, "c": False, "d": False, "e": False, "g": True})
        self.write("report.xml", '<!DOCTYPE a [<!ENTITY x "y">]><testsuites/>')
        with self.assertRaises(ValueError):
            mobile_results.flow_outcomes(self.folder / "report.xml")


class FailedCases(Base):
    def test_failed_cases_name_the_flow_and_mask_the_message(self):                     # plan 6 pilot gap g22: a count of failed flows says neither which nor why
        long = "Element not found: Text matching regex: Sign in " + "x" * 400
        self.write("report.xml", '<testsuites><testsuite>'
                                 '<testcase name="login" status="ERROR"><failure message="%s"/></testcase>'
                                 '<testcase name="home" status="SUCCESS"/>'
                                 '<testcase name="checkout" status="FAILED"><error message="Assertion is false: password %s is sh\u200bown"/></testcase>'
                                 '<testcase name="settings" status="SUCCESS"><failure>boom in the body</failure></testcase>'
                                 '</testsuite></testsuites>' % (long, SECRET))
        report = self.folder / "report.xml"
        with secrets_scrub.active(secrets_scrub.root_of(self.run_dir)):
            failed = mobile_results.failed_cases(report)
        self.assertEqual([name for name, _why in failed], ["login", "checkout", "settings"])         # the failed cases, in the report's order; the passed one is not there
        by_name = dict(failed)
        self.assertEqual(len(by_name["login"]), 200)                                                 # cut at 200 characters
        self.assertTrue(by_name["login"].startswith("Element not found: Text matching regex: Sign in"))
        self.assertNotIn(SECRET, json.dumps(failed))                                                 # a role value is masked
        self.assertIn("password ", by_name["checkout"])
        self.assertIn("is shown", by_name["checkout"])                                               # and the text is made visible first (a zero-width character is cut)
        self.assertEqual(by_name["settings"], "boom in the body")                                    # a message in the element's text counts too
        with secrets_scrub.active(secrets_scrub.root_of(self.run_dir)):
            self.assertEqual(len(mobile_results.failed_cases(report, limit=2)), 2)                   # `limit` bounds the list
            self.write("report.xml", '<testsuites><testsuite><testcase name="a" status="SUCCESS"/></testsuite></testsuites>')
            self.assertEqual(mobile_results.failed_cases(report), [])
            self.write("report.xml", '<!DOCTYPE a [<!ENTITY x "y">]><testsuites/>')
            with self.assertRaises(ValueError):
                mobile_results.failed_cases(report)


class Monkey(Base):
    """The reader of Monkey's output (`monkey_candidates`): the cases of `test_monkey_cmd.py` run it through the command; these are the ones about the reader alone."""

    COMMAND = ["adb", "-s", SERIAL, "shell", "monkey", "-p", APP, "-s", "1234", "--throttle", "500", "-v", "-v", "--pct-syskeys", "0", "--pct-appswitch", "5",
               "--ignore-security-exceptions", "--monitor-native-crashes", "500"]
    CRASH = "// CRASH: com.example.shop (pid 1)\n// Short Msg: java.lang.IllegalStateException\n// \tat com.example.shop.Cart.total(Cart.kt:1)\n//\nEvents injected: 3\n"

    def read(self, text, logcat="", command=COMMAND):
        return mobile_results.monkey_candidates(text, logcat, app=APP, run_dir=self.run_dir, command=command)

    def test_monkey_params_come_from_the_command_and_nowhere_else(self):
        self.assertEqual(mobile_results.monkey_params(self.COMMAND), {"seed": 1234, "count": 500, "throttle": 500})
        for bad in ([], ["adb", "shell", "ls"], ["monkey"], ["monkey", "-s", "x", "--throttle", "1", "5"], ["monkey", "-s", "1", "5"], ["monkey", "--throttle", "5", "-s"]):
            self.assertIsNone(mobile_results.monkey_params(bad), bad)

    def test_the_input_is_bounded_and_the_last_report_is_the_one_found(self):         # S5: the default run lowers the reader's two caps (4 MiB) to a sixty-fourth and the inputs with them; DEEP_QA_SLOW=1 keeps the real caps
        scale = 1 if SLOW else 64
        with mock.patch.dict(mobile_results.LIMITS, {"monkey_bytes": 4 * 1024 ** 2 // scale, "logcat_bytes": 4 * 1024 ** 2 // scale}):
            filler = "// \tat com.example.shop.Filler.fill(Filler.kt:1)\n" * (120000 // scale)           # about 6 MB (a sixty-fourth of it by default): more than the reader keeps
            found = self.read(self.CRASH.replace("(pid 1)", "(pid 2)").replace("IllegalStateException", "OldException") + filler + self.CRASH)
            self.assertEqual([c["signature"] for c in found["candidates"]], ["java.lang.IllegalStateException @ com.example.shop.Cart.total"])
            self.assertEqual(self.read("x" * (20 * 1024 * 1024 // scale), "y" * (20 * 1024 * 1024 // scale))["failure"], "incomplete")

    def test_a_fatal_signal_needs_the_apps_own_process_and_the_log_names_no_other(self):
        line = "12-10 10:00:03.000 12345 12380 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 12380 (RenderThread), pid 12345 (%s)"
        for process, count in ((APP, 1), (APP + ":remote", 1), ("com.example.shopping", 0), ("zygote64", 0)):
            found = self.read("** New native crash detected.\nEvents injected: 3\n", line % process + "\n")
            self.assertEqual(len(found["candidates"]), count, process)
        owned = self.read("Events injected: 3\n", line % "com.example.sho" + "\n12-10 10:00:03.100 12399 12399 F DEBUG   : pid: 12345, tid: 1, name: x  >>> com.example.shop <<<\n")
        self.assertEqual([c["signature"] for c in owned["candidates"]], ["SIGSEGV"])           # the tombstone's own line names the process when the log's name is cut short

    def test_a_candidate_made_without_the_command_cannot_be_replayed(self):
        made = self.read(self.CRASH, command=None)["candidates"][0]
        with self.assertRaises(ValueError):
            mobile_results.monkey_evidence(self.run_dir, made)
        full = self.read(self.CRASH)["candidates"][0]
        self.assertEqual(mobile_results.monkey_evidence(self.run_dir, full), {"seed": 1234, "count": 500, "throttle": 500, "signature": full["signature"]})
        for bad in ({"oracle": "maestro-assertion"}, {"id": "MOB-00000000"}, {"evidence": []}, {"evidence": ["evidence/android/../../x.json"]}, {"signature": 5}):
            with self.assertRaises(ValueError, msg=bad):
                mobile_results.monkey_evidence(self.run_dir, dict(full, **bad))

    def test_the_excerpt_of_a_monkey_report_carries_no_control_or_bidi_character(self):
        text = self.CRASH.replace("//\n", "// Long Msg: a\x1b[31mb\u202ec\x07d\n//\n")
        document = json.loads((self.run_dir / self.read(text)["candidates"][0]["evidence"][0]).read_text(encoding="utf-8"))
        self.assertNotRegex(document["excerpt"], r"[\x00-\x08\x0b-\x1f\x7f\u202e]")
        self.assertIn("Long Msg: a", document["excerpt"])


class LiveWindows(Base):
    """What the reader makes of the device log of a crash made on purpose on the leased emulator (Task 14, round 1): `am crash`, `kill -SEGV` of the app's process and a stopped process that
    is sent input. The recordings are the windows around each event, `tests/fixtures/android/live/logcat-*.txt`."""

    DEMO = "com.app.damnvulnerablebank"
    LIVE = FIXTURES / "android" / "live"
    COMMAND = ["adb", "-s", SERIAL, "shell", "monkey", "-p", DEMO, "-s", "7", "--throttle", "200", "-v", "-v", "60"]

    def read(self, name):
        text = (self.LIVE / name).read_text(encoding="utf-8")
        return mobile_results.monkey_candidates("Events injected: 60\n", text, app=self.DEMO, run_dir=self.run_dir, command=self.COMMAND)

    def test_am_crash_is_a_java_crash_of_the_apps_own_process(self):
        found = self.read("logcat-java-crash.txt")
        self.assertEqual([(c["oracle"], c["signature"]) for c in found["candidates"]], [("crash", "android.app.RemoteServiceException$CrashedByAdbException")])

    def test_kill_segv_is_a_native_crash_named_by_the_tombstones_own_line(self):         # the log's process name is cut to `nvulnerablebank`; the `>>> package <<<` line names it
        found = self.read("logcat-native-crash.txt")
        self.assertEqual([(c["oracle"], c["signature"]) for c in found["candidates"]], [("native-crash", "SIGSEGV")])

    def test_the_tombstone_of_another_crash_is_not_this_ones_and_the_search_is_linear(self):
        import re
        window = (self.LIVE / "logcat-native-crash.txt").read_text(encoding="utf-8").splitlines()
        signal = next(line for line in window if "Fatal signal" in line)
        pid = re.search(r"\bpid (\d+) \(", signal).group(1)
        other = re.sub(r"\bpid %s \(\w+\)" % pid, "pid 99 (surfaceflinger)", signal).replace("tid %s" % pid, "tid 99")
        owner = next(line for line in window if ">>>" in line)
        self.assertIn("pid: %s," % pid, owner)
        # a foreign process's signal, then the app-only tombstone line of another pid: the foreign crash must not borrow it (a forged native-crash candidate)
        self.assertEqual(self.read_text("\n".join([other, owner]) + "\n")["candidates"], [])
        # the app's own crash: its tombstone names its own pid
        self.assertEqual([c["oracle"] for c in self.read_text("\n".join([signal, owner]) + "\n")["candidates"]], ["native-crash"])
        # a foreign crash first, then the app's: one candidate, from the second
        self.assertEqual([c["oracle"] for c in self.read_text("\n".join([other, signal, owner]) + "\n")["candidates"]], ["native-crash"])
        # a tombstone line with no pid, or with another pid, is nobody's
        self.assertEqual(self.read_text("\n".join([signal, owner.replace("pid: %s," % pid, "pid: 1,")]) + "\n")["candidates"], [])
        self.assertEqual(self.read_text("\n".join([signal, owner.replace("pid: %s, " % pid, "")]) + "\n")["candidates"], [])
        flood = "\n".join([owner] + [other] * 20000) + "\n"
        self.assertEqual(self.read_text(flood)["candidates"], [])

    def read_text(self, text):
        return mobile_results.monkey_candidates("Events injected: 60\n", text, app=self.DEMO, run_dir=self.run_dir, command=self.COMMAND)

    def test_an_anr_in_the_device_log_is_not_a_monkey_oracle_and_says_so(self):          # `ANR in <package>` reaches no candidate: Monkey's own `// NOT RESPONDING:` block is the oracle
        text = (self.LIVE / "logcat-anr.txt").read_text(encoding="utf-8")
        self.assertIn("ANR in %s" % self.DEMO, text)
        self.assertIn("Reason: Input dispatching timed out", text)
        self.assertEqual(self.read("logcat-anr.txt")["candidates"], [])


class Cli(Base):
    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mobile_results.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_candidates_are_written_to_the_runs_candidates_folder(self):
        code, out, err = self.main("candidates", "--run", self.run_id, "--dir", str(self.folder))
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        written = self.run_dir / "candidates/mobile-1.json"
        self.assertEqual(summary["out"], str(written))
        document = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(sorted(document), ["candidates", "files", "other", "over_limit", "skipped"])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (len(document["candidates"]), 0))
        for candidate in document["candidates"]:
            self.assertEqual(findings.find_candidate(self.run_dir, candidate["id"])["id"], candidate["id"])

    def test_a_second_folder_with_the_same_failure_does_not_make_an_id_that_two_files_carry(self):
        self.main("candidates", "--run", self.run_id, "--dir", str(self.folder))
        again = self.run_dir / "mobile/maestro/2"
        shutil.copytree(str(self.folder), str(again))
        code, out, err = self.main("candidates", "--run", self.run_id, "--dir", str(again))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["candidates"], 0)
        self.assertGreater(json.loads(out)["already_listed"], 0)
        first = json.loads((self.run_dir / "candidates/mobile-1.json").read_text(encoding="utf-8"))["candidates"][0]["id"]
        self.assertEqual(findings.find_candidate(self.run_dir, first)["id"], first)             # find_candidate would refuse an id that two files carry
        code, out, err = self.main("candidates", "--run", self.run_id, "--dir", str(self.folder))
        self.assertEqual((code, json.loads(out)["already_listed"]), (0, 0))                       # importing the same folder again replaces its own file

    def test_dir_and_out_must_stay_inside_the_run(self):
        outside = make_project(self, {})
        for bad in (str(outside), str(self.run_dir), str(self.run_dir / "mobile"), str(self.folder / "report.xml"), str(self.run_dir / "mobile/maestro/9")):
            self.assertEqual(self.main("candidates", "--run", self.run_id, "--dir", bad)[0], 2, bad)
        (self.run_dir / "mobile/maestro/link").symlink_to(outside)
        self.assertEqual(self.main("candidates", "--run", self.run_id, "--dir", str(self.run_dir / "mobile/maestro/link"))[0], 2)
        self.assertEqual(self.main("candidates", "--run", self.run_id, "--dir", str(self.folder), "--out", str(self.run_dir / "ledger.jsonl"))[0], 2)
        self.assertEqual(self.main("candidates", "--run", self.run_id, "--dir", str(self.folder), "--out", str(outside / "x.json"))[0], 2)
        self.assertEqual(self.main("candidates", "--run", "20261210-120000-abcd", "--dir", str(self.folder))[0], 2)

    def test_a_folder_with_nothing_readable_is_exit_5(self):
        for name in os.listdir(str(self.folder)):
            path = self.folder / name
            shutil.rmtree(str(path)) if path.is_dir() else path.unlink()
        code, out, err = self.main("candidates", "--run", self.run_id, "--dir", str(self.folder))
        self.assertEqual(code, 5)
        self.assertIn("a run that left no report is not a pass", err)

    def test_nothing_written_holds_the_role_value(self):
        self.write("logcat.txt", LOGCAT)
        self.commands("artifacts/checkout/", SECRET)
        self.main("candidates", "--run", self.run_id, "--dir", str(self.folder))
        for path in (self.run_dir / "candidates").rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))
        for path in (self.run_dir / "evidence").rglob("*.json"):
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
