"""The demo-app helpers of the leased Android run, on fakes: no download, no Docker, no npm."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import android_apps as apps  # noqa: E402


class Pins(unittest.TestCase):
    def setUp(self):
        self.pins = apps.targets()

    def test_the_two_apps_are_pinned_by_digest_and_hash_and_app_a_is_osi_licensed(self):
        a = self.pins["app_a"]
        self.assertEqual(a["license"], "MIT")
        self.assertRegex(a["apk"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(a["source"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(a["commit"], r"^[0-9a-f]{40}$")
        self.assertTrue(a["apk"]["url"].startswith("https://"))
        self.assertTrue(a["source"]["url"].startswith("https://"))
        self.assertIn(a["commit"], a["source"]["url"])
        for image in a["backend_images"].values():
            self.assertRegex(image["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertTrue(apps.valid_package(a["package"]))
        b = self.pins["app_b"]
        self.assertEqual(b["expo"], "58.1.2")
        self.assertTrue(apps.valid_package(b["package"]))
        self.assertNotEqual(a["package"], b["package"])

    def test_no_host_and_no_secret_is_in_the_pins(self):
        text = json.dumps(self.pins)
        self.assertNotRegex(text, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


class Download(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.body = b"demo apk bytes" * 100
        self.sha = hashlib.sha256(self.body).hexdigest()

    def opener(self, body):
        return lambda url: io.BytesIO(body)

    def test_a_file_that_matches_gets_its_name(self):
        dest = Path(self.tmp) / "app.apk"
        apps.fetch_pinned("http://test/", self.sha, len(self.body), dest, opener=self.opener(self.body))
        self.assertEqual(dest.read_bytes(), self.body)
        self.assertEqual(os.listdir(self.tmp), ["app.apk"])

    def test_a_wrong_hash_or_size_leaves_nothing(self):
        dest = Path(self.tmp) / "app.apk"
        for sha, size in (("0" * 64, len(self.body)), (self.sha, len(self.body) - 1), (self.sha, len(self.body) + 1)):
            with self.assertRaises(apps.DownloadError):
                apps.fetch_pinned("http://test/", sha, size, dest, opener=self.opener(self.body))
            self.assertEqual(os.listdir(self.tmp), [])

    def test_plain_http_is_refused_without_the_test_seam_and_an_existing_file_is_never_replaced(self):
        with self.assertRaises(apps.DownloadError):
            apps.fetch_pinned("http://example.test/a", self.sha, 1, Path(self.tmp) / "a")
        dest = Path(self.tmp) / "app.apk"
        dest.write_bytes(b"x")
        with self.assertRaises(apps.DownloadError):
            apps.fetch_pinned("https://example.test/a", self.sha, 1, dest, opener=self.opener(self.body))
        self.assertEqual(dest.read_bytes(), b"x")


def archive(entries) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "link":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Unpack(unittest.TestCase):
    def make(self, entries):
        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, True))
        path = Path(folder) / "src.tgz"
        path.write_bytes(archive(entries))
        return folder, path

    def test_only_the_backend_folder_comes_out(self):
        folder, path = self.make([("repo-abc", "dir", b""), ("repo-abc/BackendServer", "dir", b""), ("repo-abc/BackendServer/app.js", "file", b"x"),
                                  ("repo-abc/BackendServer/lib/a.js", "file", b"y"), ("repo-abc/README.md", "file", b"z"), ("repo-abc/DamnVulnerableBank/x", "file", b"w")])
        root = apps.unpack_backend(path, Path(folder) / "out", "BackendServer")
        self.assertEqual(sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()), ["app.js", "lib/a.js"])
        self.assertFalse((Path(folder) / "out" / "README.md").exists())

    def test_a_link_a_dotdot_and_a_flood_are_refused(self):
        for entries, limit in (([("r/BackendServer/x", "link", b"")], 1000), ([("r/BackendServer/../../evil", "file", b"x")], 1000),
                               ([("r/BackendServer/big", "file", b"x" * 5000)], 100)):
            folder, path = self.make(entries)
            with self.assertRaises(apps.DownloadError):
                apps.unpack_backend(path, Path(folder) / "out", "BackendServer", limit_bytes=limit)
            self.assertFalse((Path(folder).parent / "evil").exists())

    def test_an_archive_without_the_folder_is_refused(self):
        folder, path = self.make([("r/other/a", "file", b"x")])
        with self.assertRaises(apps.DownloadError):
            apps.unpack_backend(path, Path(folder) / "out", "BackendServer")


class Backend(unittest.TestCase):
    def setUp(self):
        self.pins = apps.targets()["app_a"]

    def test_the_dockerfile_base_is_pinned_by_digest(self):
        out = apps.pinned_dockerfile("FROM node:10.19.0\n\nWORKDIR /x\n", self.pins["backend_images"]["node"])
        self.assertIn("FROM node:10.19.0@sha256:", out)
        self.assertIn("WORKDIR /x", out)
        with self.assertRaises(apps.DownloadError):
            apps.pinned_dockerfile("FROM node:12\n", self.pins["backend_images"]["node"])

    def test_the_database_password_is_replaced_in_every_environment(self):
        text = json.dumps({"development": {"password": "password", "host": "mysql"}, "test": {"password": "password"}, "production": {"password": "password"}})
        out = json.loads(apps.configured_database(text, "dq-secret"))
        self.assertEqual([out[k]["password"] for k in ("development", "test", "production")], ["dq-secret"] * 3)
        self.assertEqual(out["development"]["host"], "mysql")

    def test_the_compose_file_pulls_nothing_and_opens_one_port_and_holds_no_demo_password(self):
        text = apps.compose_text(apps.image_tag(self.pins["commit"]), self.pins["backend_images"]["mysql"], "dvba/database", "dq-abc", 3000)
        self.assertEqual(text.count("pull_policy: never"), 2)
        self.assertIn("@sha256:", text)
        self.assertIn(":ro", text)
        self.assertIn('- "3000"', text)
        self.assertNotIn("password: password", text.lower())
        self.assertIn("dq-abc", text)
        self.assertNotIn("3000:3000", text)

    def test_the_build_is_labelled_and_capped(self):
        argv = apps.build_argv("20261212-000000-abcd", "t:x", Path("/ctx"))
        self.assertIn("deep-qa.run=20261212-000000-abcd", argv)
        self.assertEqual(argv[argv.index("--memory") + 1], "4g")
        self.assertEqual(argv[argv.index("--cpu-quota") + 1], "200000")

    def test_two_passwords_differ_and_the_cipher_round_trips(self):
        self.assertNotEqual(apps.new_password(), apps.new_password())
        body = apps.enc_body({"username": "demo", "password": "p"})
        self.assertEqual(apps.dec_body(body), {"username": "demo", "password": "p"})
        # the health check text the recorded backend returned decodes to JSON
        self.assertEqual(json.loads(apps.unxor_b64(apps.xor_b64('{"a":1}'))), {"a": 1})


class Expo(unittest.TestCase):
    def test_the_package_json_gets_the_exact_pin(self):
        out = json.loads(apps.patch_expo_package_json(json.dumps({"name": "x", "dependencies": {"expo": "~58.0.1", "react": "19"}}), "58.1.2", "demo-app"))
        self.assertEqual(out["dependencies"]["expo"], "58.1.2")
        self.assertEqual(out["dependencies"]["react"], "19")
        self.assertEqual(out["name"], "demo-app")
        with self.assertRaises(apps.DownloadError):
            apps.patch_expo_package_json(json.dumps({"dependencies": {}}), "58.1.2", "x")

    def test_app_json_names_the_android_package(self):
        out = json.loads(apps.patch_expo_app_json(json.dumps({"expo": {"name": "a", "android": {"adaptiveIcon": {}}}}), "com.example.expoblank", "demo-app"))
        self.assertEqual(out["expo"]["android"]["package"], "com.example.expoblank")
        self.assertIn("adaptiveIcon", out["expo"]["android"])

    def test_the_template_is_packed_by_exact_name_and_version(self):
        cmds = apps.expo_template_commands({}, Path("/w"), apps.targets()["app_b"])
        self.assertEqual(cmds[0][:3], ["npm", "pack", "expo-template-blank@58.0.39"])
        self.assertIn("--ignore-scripts", cmds[0])


class LossCandidates(unittest.TestCase):
    """`test_05c` must be able to reproduce its own recording. Since `device.py up` gives every emulator 4096 MB and 6 cores, an empty flag list no longer measures the AVD's own size."""

    RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "maestro" / "live" / "loss-rates.json"

    def test_the_avds_own_size_is_read_from_its_config(self):
        text = "avd.ini.displayname=deepqa\nhw.cpu.ncore=2\nhw.ramSize=2048\nhw.lcd.width=320\n"
        self.assertEqual(apps.parse_avd_size(text), (2048, 2))
        self.assertEqual(apps.parse_avd_size("hw.ramSize = 1536M\nhw.cpu.ncore = 4\n"), (1536, 4))

    def test_a_config_without_the_size_is_an_error_not_a_guess(self):
        for text in ("", "hw.ramSize=2048\n", "hw.cpu.ncore=2\n", "hw.ramSize=lots\nhw.cpu.ncore=2\n", "hw.ramSize=0\nhw.cpu.ncore=2\n"):
            with self.assertRaises(ValueError, msg=text):
                apps.parse_avd_size(text)

    def test_every_candidate_but_the_larger_avd_carries_the_avds_own_size_explicitly(self):
        candidates = apps.loss_candidates(2048, 2)
        own = ("--memory-mb", "2048", "--cores", "2")
        for label, flags, _reconnect in candidates:
            if label == apps.WINNER_LABEL:
                self.assertEqual(flags, ("--memory-mb", "4096", "--cores", "6"))
                continue
            self.assertEqual(flags[-4:], own, "%s lost its explicit size flags: a default of device.py up would decide what it measures" % label)
        self.assertEqual(candidates[0][1], own)                                                       # the baseline is the AVD's own size and nothing else
        self.assertEqual([c[0] for c in candidates][-1], apps.WINNER_LABEL)
        self.assertEqual([c[2] for c in candidates], [False, True, False, False, False])           # only the second one reconnects after a loss

    def test_the_candidates_are_the_ones_the_recording_has_in_the_same_order(self):
        recorded = json.loads(self.RECORDED.read_text(encoding="utf-8"))["candidates"]
        candidates = apps.loss_candidates(2048, 2)
        self.assertEqual([c[0] for c in candidates], list(recorded))
        self.assertEqual([c[2] for c in candidates], [recorded[name]["reconnect_after_each_loss"] for name in recorded])
        # the recording: `flags: []` is the AVD's own size (device.py passed no -memory and no -cores then); only the larger AVD named a size
        for label, entry in recorded.items():
            named = "--memory-mb" in entry["flags"]
            self.assertEqual(named, label == apps.WINNER_LABEL, label)
        self.assertEqual(recorded[apps.WINNER_LABEL]["flags"], list(candidates[-1][1]))
        self.assertEqual([f for f in recorded["gpu swangle_indirect"]["flags"]], ["--gpu", "swangle_indirect"])      # the renderer part of the explicit flags is the recorded one
        reference = (Path(__file__).resolve().parents[2] / "skills" / "mobile-qa" / "references" / "android-emulator.md").read_text(encoding="utf-8")
        self.assertIn("What `flags: []` means in that recording", reference)                              # the provenance of the empty flag list is written down
        self.assertIn("avd_own", reference)

    def test_the_live_test_builds_its_candidates_from_the_helper_and_not_from_a_literal(self):
        import importlib.util
        import inspect
        path = Path(__file__).resolve().parent / "test_live_android.py"
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("CANDIDATES = (", text)                                                      # a literal would drop the explicit size again
        self.assertIn("apps.loss_candidates(own_memory_mb, own_cores)", text)
        self.assertIn("apps.parse_avd_size(", text)
        spec = importlib.util.spec_from_file_location("deep_qa_live_android_for_loss_candidates", str(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        source = inspect.getsource(module.AndroidLive.test_05c_the_loss_rate_of_each_candidate_cure)
        self.assertIn("avd_own_size()", source)
        self.assertIn('"avd_own"', source)                                                          # the size it ran on is in the recording of the re-run


if __name__ == "__main__":
    unittest.main()
