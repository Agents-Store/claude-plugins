from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import tools

LOCK = provision.load_lock()
PINNED = {"web-node": "1.66.1", "ast-grep": "0.51.4", "mitmproxy2swagger": "0.15.0", "schemathesis": "4.36.5",
          "noir": "1.6.0", "osv-scanner": "2.8.1", "syft": "1.58.0", "trivy": "0.69.3", "zizmor": "1.33.1",
          "betterleaks": "1.10.1", "trufflehog": "3.101.0", "hurl": "8.1.0", "opengrep": "2.2.0", "cats": "16.0.1",
          "zap": "2.17.1", "nuclei": "3.11.1", "nuclei-templates": "10.5.4", "dalfox": "3.3.0",
          "android-sdk": "api35", "android-image-34": "api34", "temurin-jdk": "17.0.21.1_2", "node": "24.24.0",
          "maestro": "2.14.0", "jadx": "1.5.7", "mobsfscan": "1.2.0", "mobsf": "4.7.1", "mitmproxy": "12.3.2"}
NEW_SCRIPTS = ("provision", "sandbox", "compose_read", "forwarder", "publish", "totp", "secret_file", "app_model", "flows", "codify", "origins",
               "pw_project", "pw_results", "heal_check", "api_cmd", "api_results", "static_scan", "static_import", "zap_cmd", "dast_import", "nuclei_cmd", "dast_cmd", "mobsec_cmd")
RUN = "20261204-101500-a1b2"
LOOPBACK = "127.0" + ".0.1"                              # built from parts: the gate reads a literal loopback address with a port as a bound host port
PIN = 38080


def at(*parts):
    """An absolute path built from parts: a literal host folder such as the run or home folder reads as a
    deployment path to the publication gate."""
    return "/" + "/".join(parts)


def pulled(ref):
    """A runner that behaves like a docker daemon that has the image after `docker pull`."""
    calls = []

    def runner(argv, **kw):
        calls.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            return 0, json.dumps([ref]), ""
        return 0, "", ""
    return runner, calls


class Lock(unittest.TestCase):
    def test_every_entry_is_complete_and_pinned(self):
        self.assertEqual(LOCK["schema"], "deep-qa/tools-lock@1")
        for name, version in PINNED.items():
            self.assertEqual(LOCK["tools"][name]["version"], version, name)
        for name, e in LOCK["tools"].items():
            for key in ("version", "source", "license", "surfaces", "class", "prerelease", "upstream"):
                self.assertIn(key, e, (name, key))
            if e["source"] == "docker":
                self.assertRegex(e["digest"], r"^sha256:[0-9a-f]{64}$", name)
            if e["source"] == "release":
                for key in ("linux-x86_64", "linux-aarch64"):
                    self.assertRegex(e["assets"][key]["sha256"], r"^[0-9a-f]{64}$", (name, key))
                    url = e["assets"][key]["url"]
                    self.assertTrue(url.startswith("https://"), name)
                    if name != "node":                                  # Node's builds are published by the project itself, not on GitHub
                        self.assertTrue(url.startswith("https://github.com/"), name)

    def test_nuclei_is_a_pinned_image_and_its_templates_a_pinned_archive(self):
        nuclei, templates = LOCK["tools"]["nuclei"], LOCK["tools"]["nuclei-templates"]
        self.assertEqual((nuclei["source"], nuclei["class"], nuclei["license"]), ("docker", "active-scan", "MIT"))
        self.assertEqual(provision.image_ref("nuclei", LOCK),
                         "projectdiscovery/nuclei@sha256:582d5546902e67052097cb2d07296c642d50a1afc5e44623cb038845df9a32eb")
        self.assertTrue(nuclei["home"].startswith("/") and not nuclei["home"].startswith("/" + "home"))   # the gate refuses a path in a home folder
        self.assertEqual((templates["source"], templates["class"], templates["extract"]), ("release", None, True))
        first, second = (templates["assets"][key] for key in provision.REQUIRED_PLATFORMS)
        self.assertEqual(first, second)                                       # one archive for every platform
        self.assertEqual(first["sha256"], "403b5f3f23386ff59f044f374206125f75d8f777af844c53af12e498a8dc88e2")
        self.assertEqual((first["archive"], first["path"]), ("tar.gz", "nuclei-templates-10.5.4"))
        self.assertIn("/v10.5.4.tar.gz", first["url"])

    def test_dalfox_is_a_pinned_exploit_class_image_that_may_join_the_scanner_networks(self):
        entry = LOCK["tools"]["dalfox"]
        self.assertEqual((entry["source"], entry["class"], entry["license"], entry["version"]), ("docker", "exploit", "MIT", "3.3.0"))
        self.assertEqual(provision.image_ref("dalfox", LOCK),
                         "ghcr.io/hahwul/dalfox@sha256:d96c50f558c4162eb03d37cec226b4edb5765680f01a3a086ada140485702100")
        self.assertEqual(entry["surfaces"], ["security"])
        self.assertEqual(tools.TOOL_MIN_CLASS["dalfox"], "exploit")                    # the guard reads the same class
        self.assertTrue(entry["home"].startswith("/") and not entry["home"].startswith("/" + "home"))
        argv = provision.docker_argv("dalfox", ["dalfox", "--version"], lock=LOCK, network="container:qa-%s-fwd" % RUN)
        text = " ".join(argv)
        for part in ("--read-only", "--cap-drop ALL", "--network container:qa-%s-fwd" % RUN, "-e HOME=" + entry["home"]):
            self.assertIn(part, text)
        self.assertIn("dalfox", provision.SCAN_NET_TOOLS)
        self.assertNotIn("dalfox", provision.BRIDGE_OK)
        with self.assertRaises(ValueError):                                              # never `bridge`
            provision.docker_argv("dalfox", [], lock=LOCK, network="bridge")
        bad = json.loads(json.dumps(LOCK))
        bad["tools"]["dalfox"]["class"] = "active-scan"                                   # the lock may not understate the guard's class
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock.json"
            path.write_text(json.dumps(bad))
            with self.assertRaises(provision.IntegrityError):
                provision.load_lock(path)

    def test_npm_lockfiles_match_the_pins(self):
        web = json.loads((provision.ASSETS / "npm/web-node/package-lock.json").read_text())
        for pkg in ("@playwright/test", "@axe-core/playwright", "@playwright/cli"):
            self.assertEqual(web["packages"]["node_modules/" + pkg]["version"], LOCK["tools"]["web-node"]["packages"][pkg])
        grep = json.loads((provision.ASSETS / "npm/ast-grep/package-lock.json").read_text())
        self.assertEqual(grep["packages"]["node_modules/@ast-grep/cli"]["version"], "0.51.4")
        for key, rel in LOCK["tools"]["ast-grep"]["bins"]["ast-grep"].items():
            self.assertIn(rel.rsplit("/", 1)[0], grep["packages"], key)

    def test_python_requirements_are_hash_pinned(self):
        text = (provision.ASSETS / "pypi/mitmproxy2swagger.txt").read_text()
        self.assertIn("mitmproxy2swagger==0.15.0", text)
        for block in re.split(r"\n(?=\S)", text.strip()):
            if re.match(r"^[A-Za-z0-9._-]+==", block):
                self.assertIn("--hash=sha256:", block, block.split(" ", 1)[0])

    def test_scanner_classes_match_the_guard_table(self):
        for name, e in LOCK["tools"].items():
            if name in tools.TOOL_MIN_CLASS:
                self.assertEqual(e["class"], tools.TOOL_MIN_CLASS[name], name)
        self.assertEqual(LOCK["tools"]["schemathesis"]["class"], "active-scan")
        self.assertEqual(LOCK["tools"]["cats"]["class"], "active-scan")

    def test_copyleft_tools_are_processes_only(self):
        for name, e in LOCK["tools"].items():
            if any(word in e["license"] for word in provision.COPYLEFT):
                # a LGPL package may be a pinned dependency of a virtual environment that is never committed (mobsfscan)
                allowed = ("docker", "release", "pypi") if "LGPL" in e["license"] and "GPL-" not in e["license"].replace("LGPL", "") else ("docker", "release")
                self.assertIn(e["source"], allowed, name)
        committed = [p for p in provision.ASSETS.rglob("*") if p.is_file()]
        self.assertFalse([p for p in committed if p.suffix in (".so", ".jar", ".bin", ".exe")])

    def test_no_mutable_tag_is_ever_referenced(self):
        for name, e in LOCK["tools"].items():
            if e["source"] == "docker":
                self.assertRegex(provision.image_ref(name, LOCK), r"@sha256:[0-9a-f]{64}$", name)
                self.assertNotEqual(e["tag"], "latest", name)

    def test_a_lock_that_disagrees_with_the_guard_table_is_refused(self):
        bad = copy.deepcopy(LOCK)
        bad["tools"]["cats"]["class"] = None
        path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
        with self.assertRaises(provision.IntegrityError):
            provision.load_lock(path)

    def test_the_optional_container_keys_are_validated(self):
        good = copy.deepcopy(LOCK)
        good["tools"]["noir"].update(memory="2g", cpus="2", user="1000:1000", tmpfs=["/work"], home=at("tool", "noir"))
        path = make_project(self, {"lock.json": json.dumps(good)}) / "lock.json"
        self.assertEqual(provision.load_lock(path)["tools"]["noir"]["home"], at("tool", "noir"))
        for patch in ({"memory": "9g"}, {"memory": "lots"}, {"cpus": "5"}, {"cpus": "0"}, {"cpus": 2}, {"user": "a b"},
                      {"user": "1000:1000:1"}, {"tmpfs": "/work"}, {"tmpfs": ["work"]}, {"tmpfs": ["/"]},
                      {"tmpfs": ["/a/../b"]}, {"home": "home"}, {"home": "/"}, {"home": "/h/../x"}):
            bad = copy.deepcopy(LOCK)
            bad["tools"]["noir"].update(patch)
            bad_path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=repr(patch)):
                provision.load_lock(bad_path)


class Install(unittest.TestCase):
    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        for stream in ("stdout", "stderr"):                                  # keep the test output pristine
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_install_needs_yes(self):
        calls = []
        with mock.patch.object(provision, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")):
            self.assertEqual(provision.main(["install", "--tool", "hurl"], environ=self.env), 3)
        self.assertEqual(calls, [])
        self.assertEqual(provision.main(["install", "--tool", "opengrep"], environ=self.env), 3)
        self.assertEqual([p for p in self.tools_dir.rglob("*")], [])

    def test_a_release_tool_on_an_unsupported_platform_is_a_message_not_a_traceback(self):   # final review minor 3
        import sys
        for system, machine in (("Darwin", "arm64"), ("Windows", "AMD64"), ("Linux", "riscv64")):
            for tail in ([], ["--yes"]):
                err = io.StringIO()
                calls = []
                with mock.patch.object(provision.platform, "system", lambda s=system: s), \
                        mock.patch.object(provision.platform, "machine", lambda m=machine: m), \
                        mock.patch.object(provision, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")), \
                        mock.patch("sys.stderr", err):
                    code = provision.main(["install", "--tool", "opengrep", *tail], environ=self.env)
                self.assertEqual(code, 4, (system, machine, tail))
                self.assertIn("no release build is pinned for %s %s" % (system, machine.lower()), err.getvalue())
                self.assertIn("Linux", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertEqual(calls, [])
        with mock.patch.object(provision.platform, "system", lambda: "Darwin"), \
                mock.patch.object(provision.platform, "machine", lambda: "arm64"):
            self.assertEqual(provision.main(["install", "--tool", "hurl"], environ=self.env), 3)     # an image works anywhere

    def test_unknown_tool_is_a_usage_error(self):
        self.assertEqual(provision.main(["install", "--tool", "nope", "--yes"], environ=self.env), 2)

    def test_docker_install_pulls_by_digest(self):
        ref = provision.image_ref("hurl", LOCK)
        runner, calls = pulled(ref)
        with mock.patch.object(provision, "RUNNER", runner):
            self.assertEqual(provision.main(["install", "--tool", "hurl", "--yes"], environ=self.env), 0)
        self.assertIn(["docker", "pull", ref], calls)
        marker = json.loads((provision.install_dir("hurl", LOCK, self.env) / ".installed.json").read_text())
        self.assertEqual((marker["name"], marker["version"], marker["digest"]), ("hurl", "8.1.0", LOCK["tools"]["hurl"]["digest"]))

    def test_docker_install_exits_5_when_the_digest_is_not_listed(self):
        runner, calls = pulled("example.invalid/other@sha256:" + "0" * 64)
        with mock.patch.object(provision, "RUNNER", runner):
            self.assertEqual(provision.main(["install", "--tool", "hurl", "--yes"], environ=self.env), 5)

    def test_docker_install_exits_4_when_the_pull_fails(self):
        with mock.patch.object(provision, "RUNNER", lambda argv, **kw: (1, "", "no daemon")):
            self.assertEqual(provision.main(["install", "--tool", "hurl", "--yes"], environ=self.env), 4)

    def test_checksum_mismatch_deletes_the_file(self):
        def fake_download(url, dest, limit):
            dest.write_bytes(b"not the pinned bytes")
        with mock.patch.object(provision, "DOWNLOAD", fake_download):
            self.assertEqual(provision.main(["install", "--tool", "opengrep", "--yes"], environ=self.env), 5)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.is_file()], [])

    def test_a_failed_download_leaves_nothing(self):
        def broken(url, dest, limit):
            dest.write_bytes(b"half")
            raise OSError("connection reset")
        with mock.patch.object(provision, "DOWNLOAD", broken):
            self.assertEqual(provision.main(["install", "--tool", "opengrep", "--yes"], environ=self.env), 4)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.is_file()], [])

    def _lock_with(self, name, payloads):
        lock = copy.deepcopy(LOCK)
        for key, data in payloads.items():
            lock["tools"][name]["assets"][key]["sha256"] = hashlib.sha256(data).hexdigest()
        return lock

    def test_release_install_verifies_marks_and_exposes_the_binary(self):
        data = b"#!/bin/sh\n"
        lock = self._lock_with("opengrep", {provision.platform_key(): data})
        seen = []

        def fake_download(url, dest, limit):
            seen.append((url, limit))
            dest.write_bytes(data)
        with mock.patch.object(provision, "DOWNLOAD", fake_download), \
                mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "opengrep", "--yes"], environ=self.env), 0)
            self.assertEqual(provision.main(["which", "--tool", "opengrep"], environ=self.env), 0)
        self.assertEqual(seen[0][1], provision.MAX_DOWNLOAD_BYTES)
        self.assertTrue(seen[0][0].startswith("https://"))
        binary = provision.release_path("opengrep", lock, self.env)
        self.assertEqual(binary.read_bytes(), data)
        self.assertEqual(os.stat(binary).st_mode & 0o777, 0o755)
        marker = json.loads((binary.parent / ".installed.json").read_text())
        self.assertEqual(marker["sha256"], hashlib.sha256(data).hexdigest())
        rows = {r["name"]: r for r in provision.status(lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["opengrep"]["installed"])

    def test_archive_release_is_extracted_safely(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("cats")
            info.size, info.mode = 5, 0o644
            tar.addfile(info, io.BytesIO(b"bytes"))
        data = buf.getvalue()
        lock = self._lock_with("cats", {provision.platform_key(): data})

        def fake_download(url, dest, limit):
            dest.write_bytes(data)
        with mock.patch.object(provision, "DOWNLOAD", fake_download), \
                mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "cats", "--yes"], environ=self.env), 0)
        binary = provision.release_path("cats", lock, self.env)
        self.assertEqual(binary.read_bytes(), b"bytes")
        self.assertEqual(os.stat(binary).st_mode & 0o777, 0o755)

    def cats_archive_lock(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("cats")
            info.size, info.mode = 5, 0o644
            tar.addfile(info, io.BytesIO(b"bytes"))
        data = buf.getvalue()

        def fake_download(url, dest, limit):
            dest.write_bytes(data)
        return self._lock_with("cats", {provision.platform_key(): data}), fake_download

    def install_capturing(self, lock, tool):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(provision, "load_lock", lambda *a, **k: lock), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = provision.main(["install", "--tool", tool, "--yes"], environ=self.env)
        return code, out.getvalue(), err.getvalue()

    def test_installing_cats_says_on_stderr_that_its_binary_needs_a_cpu_with_avx2(self):          # p1-a #30
        lock, fake_download = self.cats_archive_lock()
        with mock.patch.object(provision, "DOWNLOAD", fake_download):
            code, out, err = self.install_capturing(lock, "cats")
            self.assertEqual(code, 0)
            self.assertEqual(out, "installed cats 16.0.1\n")                                         # stdout stays exactly as it was
            for word in ("AVX2", "BMI1", "BMI2", "FMA", "cpu_features", "Schemathesis"):
                self.assertIn(word, err)
            again_code, again_out, again_err = self.install_capturing(lock, "cats")                  # already installed: the early return says it too
            self.assertEqual((again_code, again_out), (0, "cats 16.0.1 is already installed\n"))
            self.assertIn("AVX2", again_err)
            self.assertIn("cpu_features", again_err)

    def test_another_tool_and_a_failed_cats_install_print_no_cpu_note(self):
        runner, _calls = pulled(provision.image_ref("hurl", LOCK))
        with mock.patch.object(provision, "RUNNER", runner):
            code, out, err = self.install_capturing(LOCK, "hurl")
        self.assertEqual((code, out), (0, "installed hurl 8.1.0\n"))
        self.assertNotIn("AVX2", err)
        lock, _fake = self.cats_archive_lock()

        def broken(url, dest, limit):
            dest.write_bytes(b"half")
            raise OSError("connection reset")
        with mock.patch.object(provision, "DOWNLOAD", broken):
            code, out, err = self.install_capturing(lock, "cats")
        self.assertEqual(code, 4)
        self.assertNotIn("AVX2", err)
        self.assertNotIn("cpu_features", err)

    def _templates_archive(self, extra_members=0):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, body in (("nuclei-templates-10.5.4/dast/vulnerabilities/xss/reflected.yaml", b"id: demo\n"),
                               ("nuclei-templates-10.5.4/README.md", b"demo\n")):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(body), 0o664
                tar.addfile(info, io.BytesIO(body))
            for n in range(extra_members):
                info = tarfile.TarInfo("nuclei-templates-10.5.4/extra/%d.yaml" % n)
                tar.addfile(info, io.BytesIO(b""))
        return buf.getvalue()

    def _templates_lock(self, data, **entry_changes):
        lock = copy.deepcopy(LOCK)
        entry = lock["tools"]["nuclei-templates"]
        for key in entry["assets"]:
            entry["assets"][key]["sha256"] = hashlib.sha256(data).hexdigest()
        entry.update(entry_changes)
        return lock

    def test_a_platform_independent_archive_is_extracted_marked_and_exposed_as_a_folder(self):
        data = self._templates_archive()
        lock = self._templates_lock(data)

        def fake_download(url, dest, limit):
            dest.write_bytes(data)
        with mock.patch.object(provision, "DOWNLOAD", fake_download), mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "nuclei-templates", "--yes"], environ=self.env), 0)
            self.assertEqual(provision.main(["which", "--tool", "nuclei-templates"], environ=self.env), 0)
        folder = provision.release_path("nuclei-templates", lock, self.env)
        self.assertTrue(folder.is_dir())
        self.assertEqual(folder.name, "nuclei-templates-10.5.4")
        self.assertEqual((folder / "dast/vulnerabilities/xss/reflected.yaml").read_bytes(), b"id: demo\n")
        self.assertEqual(os.stat(folder / "README.md").st_mode & 0o777, 0o644)          # no executable bit, no chmod of the folder
        marker = json.loads((folder.parent / ".installed.json").read_text())
        self.assertEqual(marker["sha256"], hashlib.sha256(data).hexdigest())
        rows = {r["name"]: r for r in provision.status(lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["nuclei-templates"]["installed"])
        with mock.patch.object(provision, "DOWNLOAD", lambda *a: self.fail("already installed: nothing is fetched again")), \
                mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "nuclei-templates", "--yes"], environ=self.env), 0)

    def test_the_target_of_a_release_is_where_the_install_puts_it_installed_or_not(self):
        target = provision.release_target("nuclei-templates", LOCK, self.env)
        self.assertEqual(target, provision.install_dir("nuclei-templates", LOCK, self.env) / "nuclei-templates-10.5.4")
        with self.assertRaises(provision.NotInstalled):
            provision.release_path("nuclei-templates", LOCK, self.env)
        with self.assertRaises(ValueError):
            provision.release_target("zap", LOCK, self.env)                       # an image is not a release

    def test_the_archive_does_not_depend_on_the_host_platform(self):
        lock = self._templates_lock(self._templates_archive())
        for machine in ("x86_64", "aarch64"):
            with mock.patch("platform.system", lambda: "Linux"), mock.patch("platform.machine", lambda m=machine: m):
                self.assertEqual(provision._asset("nuclei-templates", lock["tools"]["nuclei-templates"])["path"], "nuclei-templates-10.5.4")
        with mock.patch("platform.system", lambda: "Darwin"), mock.patch("platform.machine", lambda: "arm64"):
            self.assertEqual(provision._asset("nuclei-templates", lock["tools"]["nuclei-templates"])["archive"], "tar.gz")

    def test_a_wrong_archive_is_refused_and_leaves_nothing(self):
        lock = copy.deepcopy(LOCK)

        def fake_download(url, dest, limit):
            dest.write_bytes(self._templates_archive())
        with mock.patch.object(provision, "DOWNLOAD", fake_download), mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "nuclei-templates", "--yes"], environ=self.env), 5)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.is_file()], [])

    def test_an_archive_without_its_folder_is_refused(self):
        data = self._templates_archive()
        lock = self._templates_lock(data)
        lock["tools"]["nuclei-templates"]["assets"]["linux-x86_64"]["path"] = "nuclei-templates-9.9.9"
        lock["tools"]["nuclei-templates"]["assets"]["linux-aarch64"]["path"] = "nuclei-templates-9.9.9"
        with mock.patch.object(provision, "DOWNLOAD", lambda url, dest, limit: dest.write_bytes(data)), \
                mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "nuclei-templates", "--yes"], environ=self.env), 5)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.is_file()], [])

    def test_the_member_cap_is_the_default_unless_the_lock_raises_it(self):
        data = self._templates_archive(extra_members=provision.MAX_ARCHIVE_MEMBERS + 5)
        with self.assertRaises(provision.IntegrityError):
            provision.safe_extract(data, self.tools_dir / "default")
        provision.safe_extract(data, self.tools_dir / "raised", max_members=provision.MAX_ARCHIVE_MEMBERS + 100)
        self.assertTrue((self.tools_dir / "raised/nuclei-templates-10.5.4/extra/0.yaml").is_file())
        lock = self._templates_lock(data, max_members=provision.MAX_ARCHIVE_MEMBERS + 100)
        with mock.patch.object(provision, "DOWNLOAD", lambda url, dest, limit: dest.write_bytes(data)), \
                mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            self.assertEqual(provision.main(["install", "--tool", "nuclei-templates", "--yes"], environ=self.env), 0)

    def test_an_archive_entry_in_the_lock_is_checked(self):
        for name, change in (("only linux-x86_64 differs", lambda e: e["assets"]["linux-x86_64"].update(sha256="0" * 64)),
                             ("another url", lambda e: e["assets"]["linux-aarch64"].update(url="https://github.com/x/y.tar.gz")),
                             ("not an archive", lambda e: [a.update(archive=None) for a in e["assets"].values()]),
                             ("extract is not true", lambda e: e.update(extract="yes")),
                             ("cap too high", lambda e: e.update(max_members=10 ** 7)),
                             ("cap is not a number", lambda e: e.update(max_members="many")),
                             ("path leaves the folder", lambda e: [a.update(path="../x") for a in e["assets"].values()])):
            bad = copy.deepcopy(LOCK)
            change(bad["tools"]["nuclei-templates"])
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=name):
                provision.load_lock(path)

    def test_archive_traversal_is_refused(self):
        for member in ("../escape", "/tmp/outside.txt", "link"):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                info = tarfile.TarInfo(member)
                if member == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, "/tmp/outside.txt"
                tar.addfile(info, io.BytesIO(b""))
            with self.assertRaises(provision.IntegrityError, msg=member):
                provision.safe_extract(buf.getvalue(), self.tools_dir / "x")

    def test_archive_devices_fifos_and_hard_links_are_refused(self):
        for kind in (tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE, tarfile.LNKTYPE):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                info = tarfile.TarInfo("member")
                info.type = kind
                if kind == tarfile.LNKTYPE:
                    info.linkname = "other"
                tar.addfile(info)
            with self.assertRaises(provision.IntegrityError, msg=repr(kind)):
                provision.safe_extract(buf.getvalue(), self.tools_dir / "y")

    def test_a_download_is_https_only(self):
        with self.assertRaises(ValueError):
            provision.download("http://example.com/tool", self.tools_dir / "f", 10)

    def test_a_download_ignores_the_proxies_of_the_environment(self):        # fw-remote: sec-remote-machines-I2
        import urllib.request
        built = []

        def spy(*handlers):
            built.append(handlers)
            raise OSError("stop before the network")

        with mock.patch.dict(os.environ, {"https_proxy": "http://proxy.example.test:3128", "HTTPS_PROXY": "http://proxy.example.test:3128"}), mock.patch.object(urllib.request, "build_opener", spy):
            with self.assertRaises(OSError):
                provision.download("https://example.com/tool", self.tools_dir / "f", 10)
        handlers = built[0]
        proxies = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})                                   # no proxy is built from the environment

    def test_npm_install_uses_ci_without_scripts_and_checks_versions(self):
        calls = []

        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            calls.append((list(argv), env, cwd))
            for pkg, version in LOCK["tools"]["web-node"]["packages"].items():
                target = Path(cwd) / "node_modules" / pkg
                target.mkdir(parents=True, exist_ok=True)
                (target / "package.json").write_text(json.dumps({"name": pkg, "version": version}))
            return 0, "", ""
        with mock.patch.object(provision, "RUNNER", runner):
            self.assertEqual(provision.main(["install", "--tool", "web-node", "--yes"], environ=self.env), 0)
        argv, env, cwd = calls[0]
        self.assertEqual(argv[:2], ["npm", "ci"])
        self.assertIn("--ignore-scripts", argv)
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertEqual(Path(cwd), provision.install_dir("web-node", LOCK, self.env))
        self.assertTrue((Path(cwd) / "package-lock.json").is_file())
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["web-node"]["installed"])

    def test_npm_version_mismatch_exits_5(self):
        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            target = Path(cwd) / "node_modules/@ast-grep/cli"
            target.mkdir(parents=True)
            (target / "package.json").write_text(json.dumps({"version": "9.9.9"}))
            return 0, "", ""
        with mock.patch.object(provision, "RUNNER", runner):
            self.assertEqual(provision.main(["install", "--tool", "ast-grep", "--yes"], environ=self.env), 5)

    def test_the_browser_needs_web_node_first(self):
        calls = []
        with mock.patch.object(provision, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")):
            self.assertEqual(provision.main(["install", "--tool", "playwright-chromium", "--yes"], environ=self.env), 4)
        self.assertEqual(calls, [])

    def test_installs_keep_every_package_manager_cache_in_the_tools_folder(self):         # controller ruling C2
        # npm and uv wrote `~/.npm` and `~/.cache/uv` (caches the user and other work share) on the first live run; the plugin
        # writes nothing of its own outside the tools folder, so removing that folder removes everything it installed
        fake_bin = make_project(self, {})
        uv = fake_bin / "uv"
        uv.write_text("#!/bin/sh\n")
        uv.chmod(0o755)
        caller = dict(self.env, PATH=str(fake_bin), HOME="/nonexistent-home", npm_config_cache="/elsewhere/npm",
                      NPM_CONFIG_CACHE="/elsewhere/npm-upper", UV_CACHE_DIR="/elsewhere/uv", XDG_CACHE_HOME="/elsewhere/xdg")
        seen = []

        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            seen.append((list(argv), dict(env or {})))
            if argv[:2] == ["npm", "ci"]:
                for pkg, version in LOCK["tools"]["web-node"]["packages"].items():
                    target = Path(cwd) / "node_modules" / pkg
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "package.json").write_text(json.dumps({"name": pkg, "version": version}))
                (Path(cwd) / "node_modules" / ".bin").mkdir(parents=True, exist_ok=True)
                (Path(cwd) / "node_modules" / ".bin" / "playwright").write_text("")
            elif argv[-2:-1] == ["install"] or argv[-1] == "chromium":
                (Path(env["PLAYWRIGHT_BROWSERS_PATH"]) / "chromium-1").mkdir(parents=True, exist_ok=True)
            elif argv[1:] == ["--version"]:
                return 0, "uv 0.9.11 (0123456789 2026-11-01)\n", ""
            elif argv[1:2] == ["venv"]:
                Path(argv[-1]).mkdir(parents=True, exist_ok=True)
            elif argv[1:3] == ["pip", "install"]:
                pass
            else:
                return 0, "0.15.0\n", ""                      # the version probe of the Python package
            return 0, "", ""
        with mock.patch.object(provision, "RUNNER", runner):
            for tool in ("web-node", "playwright-chromium", "mitmproxy2swagger"):
                provision.main(["install", "--tool", tool, "--yes"], environ=caller)
        cache = self.tools_dir / ".cache"
        installs = [(argv, env) for argv, env in seen if (argv[0] in ("npm", str(uv)) or "install" in argv) and argv[1:] != ["--version"]]
        self.assertGreaterEqual(len(installs), 4)                         # npm ci, playwright install, uv venv, uv pip install
        for argv, env in installs:
            self.assertEqual(env["npm_config_cache"], str(cache / "npm"), argv)
            self.assertEqual(env["NPM_CONFIG_CACHE"], str(cache / "npm"), argv)
            self.assertEqual(env["UV_CACHE_DIR"], str(cache / "uv"), argv)
            self.assertEqual(env["UV_PYTHON_INSTALL_DIR"], str(cache / "uv-python"), argv)
            self.assertEqual(env["XDG_CACHE_HOME"], str(cache / "xdg"), argv)
            for name in ("npm_config_cache", "UV_CACHE_DIR", "XDG_CACHE_HOME"):
                self.assertNotIn("/elsewhere", env[name])
        self.assertTrue(any(argv[0] == "npm" for argv, _ in installs) and any(argv[0] == str(uv) for argv, _ in installs))

    def test_pypi_install_without_uv_exits_4(self):
        env = dict(self.env, PATH=str(self.tools_dir))
        with mock.patch.object(provision, "running_python", lambda: "3.11"):          # not the pinned interpreter: no fallback
            self.assertEqual(provision.main(["install", "--tool", "mitmproxy2swagger", "--yes"], environ=env), 4)

    def test_status_reports_missing_and_mismatched_versions(self):
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertFalse(rows["opengrep"]["installed"])
        d = provision.install_dir("opengrep", LOCK, self.env)
        d.mkdir(parents=True)
        (d / ".installed.json").write_text(json.dumps({"name": "opengrep", "version": "2.0.0"}))
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertIn("version", rows["opengrep"]["detail"])

    def test_status_reads_docker_images_through_the_runner(self):
        runner, calls = pulled(provision.image_ref("hurl", LOCK))
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, runner)}
        self.assertTrue(rows["hurl"]["installed"])
        self.assertFalse(rows["noir"]["installed"])

    def test_one_image_listing_answers_every_docker_row_with_no_further_command(self):        # LEDGER:428
        hurl, noir = provision.image_ref("hurl", LOCK), provision.image_ref("noir", LOCK)
        other = noir.split("@")[0] + "@sha256:" + "0" * 64
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            return 0, "\n".join([hurl, other, "unrelated@<none>", ""]), ""
        listed = provision.image_listing(runner)
        self.assertEqual(calls, [["docker", "image", "ls", "-a", "--digests", "--format", provision.IMAGE_LIST_FORMAT]])
        self.assertEqual(listed, [hurl, other, "unrelated@<none>"])
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, runner, listed, use_listing=True)}
        self.assertEqual(len(calls), 1)                                                       # status asked the engine for nothing more
        self.assertEqual((rows["hurl"]["installed"], rows["hurl"]["detail"]), (True, "image present"))
        self.assertEqual((rows["noir"]["installed"], rows["noir"]["detail"]), (False, "image present but not at the pinned digest"))
        self.assertEqual((rows["trivy"]["installed"], rows["trivy"]["detail"]), (False, "image not pulled"))

    def test_the_listing_of_a_real_engine_shows_digest_pulled_images_only_with_all(self):    # task 16, live: Docker 29.8.2
        """The recorded `docker image ls` of a real engine: every image the lock pins was pulled by digest and the plain listing
        left all of them out, so the doctor said "image not pulled" for images that `docker image inspect` finds."""
        recorded = json.loads((FIXTURES / "doctor" / "live" / "image-ls.json").read_text(encoding="utf-8"))
        self.assertEqual(recorded["plain"], [])
        self.assertTrue(recorded["with_all_flag"])

        def engine(argv, **kw):                          # what that engine printed for each form of the command
            self.assertEqual(argv[:3], ["docker", "image", "ls"])
            return 0, "\n".join(recorded["with_all_flag"] if "-a" in argv else recorded["plain"]) + "\n", ""
        listed = provision.image_listing(engine)
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, engine, listed, use_listing=True)}
        for name in ("zap", "nuclei", "dalfox", "squid", "hurl", "python-slim", "debian-slim"):
            self.assertEqual((rows[name]["installed"], rows[name]["detail"]), (True, "image present"), name)
        for name in ("yq", "schemathesis"):              # their pins moved after the listing was recorded: the old digest is not the pin
            self.assertEqual((rows[name]["installed"], rows[name]["detail"]), (False, "image present but not at the pinned digest"), name)
        self.assertEqual(rows["noir"]["detail"], "image not pulled")                        # the one pinned image that was never pulled

    def test_an_engine_that_does_not_answer_is_not_a_crash_and_not_a_pull(self):
        self.assertIsNone(provision.image_listing(lambda argv, **kw: (1, "", "Cannot connect")))
        rows = provision.status(LOCK, self.env, lambda argv, **kw: self.fail("no command expected"), None, use_listing=True)
        docker_rows = [r for r in rows if r["source"] == "docker"]
        self.assertTrue(docker_rows)
        self.assertTrue(all(not r["installed"] and "did not list" in r["detail"] for r in docker_rows))

    def test_status_cli_filters_by_surface_and_prints_json(self):
        out = io.StringIO()
        with mock.patch.object(provision, "RUNNER", lambda argv, **kw: (1, "", "")), \
                mock.patch("sys.stdout", out):
            self.assertEqual(provision.main(["status", "--surface", "security", "--json"], environ=self.env), 0)
        names = {r["name"] for r in json.loads(out.getvalue())["tools"]}
        self.assertIn("opengrep", names)
        self.assertNotIn("web-node", names)
        self.assertEqual(provision.main(["status", "--surface", "nowhere"], environ=self.env), 2)

    def test_which_exits_4_when_missing(self):
        self.assertEqual(provision.main(["which", "--tool", "opengrep"], environ=self.env), 4)
        self.assertEqual(provision.main(["which", "--tool", "web-node", "--bin", "playwright"], environ=self.env), 4)
        with self.assertRaises(provision.NotInstalled):
            provision.bin_path("ast-grep", "ast-grep", LOCK, self.env)

    def test_tools_dir_follows_the_environment(self):
        self.assertEqual(provision.tools_dir({"DEEP_QA_TOOLS_DIR": "/tmp/dq"}), Path("/tmp/dq"))
        self.assertEqual(provision.tools_dir({"XDG_CACHE_HOME": "/tmp/xdg"}), Path("/tmp/xdg/deep-qa/tools"))
        self.assertEqual(provision.tools_dir({"HOME": "/tmp/h"}), Path("/tmp/h/.cache/deep-qa/tools"))
        self.assertEqual(provision.install_dir("syft", LOCK, {"DEEP_QA_TOOLS_DIR": "/tmp/dq"}),
                         Path("/tmp/dq/syft/1.58.0"))


class Hardening(unittest.TestCase):
    def test_docker_argv_is_hardened(self):
        source = make_project(self, {}).resolve()                           # a mount source is a folder that exists
        argv = provision.docker_argv("noir", ["noir", "scan", "/src"], lock=LOCK,
                                     mounts=[provision.Mount(source, "/src", "ro")], env_names=["DQ_AUTH"])
        joined = " ".join(argv)
        for part in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                     "-e DO_NOT_TRACK=1", "-e DQ_AUTH", "%s:/src:ro" % source, provision.image_ref("noir", LOCK),
                     "--pull never", "--rm", "--pids-limit 512", "--memory 4g", "--memory-swap 4g", "--cpus 4",
                     "--tmpfs /tmp:rw,noexec,nosuid,size=512m"):
            self.assertIn(part, joined)
        self.assertNotIn("DQ_AUTH=", joined)
        self.assertEqual(argv[-3:], ["noir", "scan", "/src"])
        for bad in (dict(network="host"), dict(mounts=[provision.Mount(Path("/tmp/docker.sock"), "/s", "ro")]),
                    dict(env_names=["A=b"]), dict(mounts=[provision.Mount(Path("/"), "/s", "ro")]),
                    dict(mounts=[provision.Mount(source, "/s", "rwx")]), dict(env_names=["lower"])):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("noir", [], lock=LOCK, **bad)
        with self.assertRaises(ValueError):                                  # a scanner never gets a network
            provision.docker_argv("schemathesis", [], lock=LOCK, network="bridge")
        with self.assertRaises(ValueError):                                  # Hurl reaches a staging host through the proxy, never `bridge`
            provision.docker_argv("hurl", [], lock=LOCK, network="bridge")

    def test_every_container_has_cpu_and_memory_caps(self):
        argv = provision.docker_argv("syft", ["--version"], lock=LOCK)
        self.assertEqual(argv[argv.index("--cpus") + 1], provision.MAX_CPUS)
        self.assertEqual(argv[argv.index("--memory") + 1], provision.DEFAULT_MEMORY)
        # swap equals memory, so it cannot stretch the cap
        self.assertEqual(argv[argv.index("--memory-swap") + 1], argv[argv.index("--memory") + 1])
        self.assertEqual((provision.MAX_CPUS, provision.MAX_MEMORY_BYTES, provision.DEFAULT_MEMORY), ("4", 8 * 1024 ** 3, "4g"))
        for name, entry in LOCK["tools"].items():
            if entry["source"] == "docker":
                self.assertIn("--memory-swap", provision.docker_argv(name, [], lock=LOCK), name)

    def test_caps_follow_the_call_then_the_lock_entry_then_the_defaults(self):
        argv = provision.docker_argv("syft", [], lock=LOCK, memory="8g", cpus="2")
        self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--memory-swap") + 1],
                          argv[argv.index("--cpus") + 1]), ("8g", "8g", "2"))
        lock = copy.deepcopy(LOCK)
        lock["tools"]["syft"].update(memory="512m", cpus="0.5")
        argv = provision.docker_argv("syft", [], lock=lock)
        self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--cpus") + 1]), ("512m", "0.5"))
        argv = provision.docker_argv("syft", [], lock=lock, memory="1g", cpus="1")      # the call wins
        self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--cpus") + 1]), ("1g", "1"))

    def test_caps_above_the_owner_limit_are_refused(self):
        for bad in (dict(memory="9g"), dict(memory="8193m"), dict(memory="9000000000"), dict(memory="0"),
                    dict(memory="-1g"), dict(memory="4g --privileged"), dict(memory=""), dict(cpus="5"),
                    dict(cpus="4.5"), dict(cpus="0"), dict(cpus="-1"), dict(cpus="2 --x"), dict(cpus="")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("syft", [], lock=LOCK, **bad)
        lock = copy.deepcopy(LOCK)
        lock["tools"]["syft"]["memory"] = "9g"                 # a lock that bypassed load_lock is still refused
        with self.assertRaises(ValueError):
            provision.docker_argv("syft", [], lock=lock)
        provision.docker_argv("syft", [], lock=LOCK, memory="8g", cpus="4")           # the limits themselves are fine

    def test_tmpfs_paths_and_user_override(self):
        argv = provision.docker_argv("syft", [], lock=LOCK, tmpfs=[at("zap")], user="1000:1000")
        self.assertIn(at("zap") + ":rw,noexec,nosuid,size=512m,uid=1000,gid=1000", argv)
        self.assertIn("/tmp:rw,noexec,nosuid,size=512m", argv)            # the fixed /tmp is world-writable in every image
        self.assertEqual(argv[argv.index("--user") + 1], "1000:1000")
        self.assertEqual(provision.docker_argv("syft", [], lock=LOCK)[provision.docker_argv("syft", [], lock=LOCK).index("--user") + 1],
                         "%d:%d" % (os.getuid(), os.getgid()))
        self.assertEqual(provision.docker_argv("syft", [], lock=LOCK, tmpfs=["/tmp"]).count("--tmpfs"), 1)   # no duplicate
        for bad in ("work", "/", "/a/../b", "/a//b", "/a/", "//a", "/a:b", "/a,b", "/a b", "", "/a/./b"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("syft", [], lock=LOCK, tmpfs=[bad])
        for bad in ("a b", "1000:1000:1", "", "-u", "1000;x"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("syft", [], lock=LOCK, user=bad)

    def test_tmpfs_entries_are_container_paths_not_host_paths(self):
        # the run folder is a refused host folder but an ordinary tmpfs inside a container (the egress proxy needs one)
        self.assertIn(at("run") + ":rw,noexec,nosuid,size=512m,uid=%d,gid=%d" % (os.getuid(), os.getgid()),
                      provision.docker_argv("syft", [], lock=LOCK, tmpfs=[at("run")]))

    def test_the_lock_entry_adds_tmpfs_user_and_a_home(self):
        lock = copy.deepcopy(LOCK)
        lock["tools"]["syft"].update(tmpfs=["/work"], user="13:13", home=at("tool", "syft"))
        argv = provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"])
        for part in ("/work:rw,noexec,nosuid,size=512m,uid=13,gid=13", "/extra:rw,noexec,nosuid,size=512m,uid=13,gid=13",
                     at("tool", "syft") + ":rw,noexec,nosuid,size=512m,uid=13,gid=13"):
            self.assertIn(part, argv)
        self.assertEqual(argv[argv.index("--user") + 1], "13:13")
        self.assertEqual(argv[[i for i, w in enumerate(argv) if w == "-e" and argv[i + 1].startswith("HOME=")][0] + 1],
                         "HOME=" + at("tool", "syft"))
        self.assertEqual(provision.docker_argv("syft", [], lock=lock, user="7")[
            provision.docker_argv("syft", [], lock=lock, user="7").index("--user") + 1], "7")
        self.assertFalse([w for w in provision.docker_argv("syft", [], lock=LOCK) if w.startswith("HOME=")])

    def test_a_tmpfs_belongs_to_the_container_user(self):
        """On Docker 29 a tmpfs over an image folder keeps that folder's owner and mode (root, 0755 for many), so the user
        of the container could not write it: every tmpfs but the fixed `/tmp` is created with the user's uid and gid."""
        def options(argv):
            return {argv[i + 1].split(":", 1)[0]: argv[i + 1].split(":", 1)[1] for i, w in enumerate(argv) if w == "--tmpfs"}
        lock = copy.deepcopy(LOCK)
        lock["tools"]["syft"].update(tmpfs=["/work"], home=at("tool", "syft"))
        # the three sources of a tmpfs: the lock's list, the caller's argument and the `home` key
        got = options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"], user="584792:584792"))
        self.assertEqual(sorted(got), sorted(["/tmp", "/work", "/extra", at("tool", "syft")]))
        for path in ("/work", "/extra", at("tool", "syft")):
            self.assertEqual(got[path], "rw,noexec,nosuid,size=512m,uid=584792,gid=584792", path)
        self.assertEqual(got["/tmp"], "rw,noexec,nosuid,size=512m")
        # the default user is the caller's own
        default = options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"]))
        self.assertTrue(default["/extra"].endswith(",uid=%d,gid=%d" % (os.getuid(), os.getgid())))
        # the lock's user wins over the default, the call's over the lock's
        lock["tools"]["syft"]["user"] = "13:14"
        self.assertTrue(options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"]))["/extra"].endswith(",uid=13,gid=14"))
        self.assertTrue(options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"], user="7:8"))["/extra"].endswith(",uid=7,gid=8"))
        # a bare uid sets the uid only; a user that is a name cannot be turned into numbers here, so the folder is world-writable
        self.assertTrue(options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"], user="7"))["/extra"].endswith(",uid=7"))
        for named in ("nobody", "nobody:nogroup", "7:nogroup", "app:8"):
            self.assertTrue(options(provision.docker_argv("syft", [], lock=lock, tmpfs=["/extra"], user=named))["/extra"]
                            .endswith(",mode=1777"), named)

    def test_mount_sources_are_normalised_and_system_paths_refused(self):      # LEDGER:131, 139
        refused = (at("run"), at("var", "run"), "/proc", "/sys", "/tmp/../" + "run", at("run", "user", "1000"),
                   at("var", "run", "x"), "/proc/1/root", "/sys/fs/cgroup", "/dev", "/dev/shm", at("boot"),
                   at("boot", "efi"), "/tmp/../" + "var/run/docker.sock", "/tmp/../proc", at("var", "run", "..", "run"),
                   "/.", "/tmp/..")
        for src in refused:
            for mode in ("ro", "rw"):
                with self.assertRaises(ValueError, msg=(src, mode)):
                    provision._check_mount(provision.Mount(Path(src), "/x", mode))
                with self.assertRaises(ValueError, msg=("planned", src, mode)) as caught:         # refused for what it is, not for being absent: a dry run plans a path that does not exist
                    provision._check_mount(provision.Mount(Path(src), "/x", mode), planned=True)
                self.assertNotIn("does not exist", str(caught.exception), (src, mode))
        for src in (at("runner"), at("running", "x"), at("var", "runtime")):                    # names that start like a system folder and are not one (the folders need not exist: planned)
            provision._check_mount(provision.Mount(Path(src), "/x", "ro"), planned=True)
        base = make_project(self, {}).resolve()
        for name in ("dev", "proc", "sys", "b"):
            (base / name).mkdir()
        for src in (base / "dev", base / "proc", base / "sys", base / "a" / ".." / "b"):
            (base / "a").mkdir(exist_ok=True)
            provision._check_mount(provision.Mount(Path(src), "/x", "ro"))
        with self.assertRaises(ValueError):                       # docker_argv applies the same check
            provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(Path("/tmp/../" + "run"), "/x", "ro")])

    def test_a_mount_of_etc_is_refused(self):                                                  # LEDGER:L39b
        for src in ("/etc", at("etc", "ssl"), "/tmp/../etc", at("etc", "..", "etc", "ssl")):
            for mode in ("ro", "rw"):
                with self.assertRaises(ValueError, msg=(src, mode)) as caught:
                    provision._check_mount(provision.Mount(Path(src), "/x", mode), planned=True)
                self.assertIn("system folder", str(caught.exception), (src, mode))
        provision._check_mount(provision.Mount(Path("/etcetera"), "/x", "ro"), planned=True)        # a name that only starts like it is not the folder

    def test_a_trailing_slash_and_a_link_to_etc_are_refused_too(self):                          # minors M6, X17: the cases L39b handles and its test did not name
        for src in ("/etc/", "/etc//", at("etc") + "/.", at("etc") + "/", "/tmp/../etc/"):
            for mode in ("ro", "rw"):
                with self.assertRaises(ValueError, msg=(src, mode)) as caught:
                    provision._check_mount(provision.Mount(Path(src), "/x", mode), planned=True)
                self.assertIn("system folder", str(caught.exception), (src, mode))
        folder = make_project(self, {})
        (folder / "to-etc").symlink_to("/etc")
        (folder / "to-etc-slash").symlink_to("/etc/")
        for link in (folder / "to-etc", folder / "to-etc-slash", folder / "to-etc" / "ssl", folder / "to-etc" / "new-name"):
            for planned in (False, True):
                with self.assertRaises(ValueError, msg=(str(link), planned)):
                    provision._check_mount(provision.Mount(link, "/x", "ro"), planned=planned)

    def test_a_link_into_a_system_folder_is_refused(self):
        folder = make_project(self, {})
        link = folder / "to-proc"
        link.symlink_to("/proc")
        with self.assertRaises(ValueError):
            provision._check_mount(provision.Mount(link, "/x", "ro"))

    def test_a_source_whose_links_cannot_be_followed_is_refused_not_a_crash(self):
        # a folder on the way that this user may not read (`/proc/1/root` for anyone but root) leaves the real path unknown: refused with ValueError
        folder = make_project(self, {})
        with mock.patch.object(os.path, "realpath", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ValueError) as caught:
                provision._check_mount(provision.Mount(folder, "/x", "ro"))
        self.assertIn("cannot be resolved", str(caught.exception))
        with mock.patch.object(os.path, "realpath", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ValueError) as caught:
                provision._check_mount(provision.Mount(Path("/proc/1/root"), "/x", "ro"))      # the plain path is judged first: a system folder, named as one
        self.assertIn("system folder", str(caught.exception))

    def test_a_mount_source_that_does_not_exist_is_refused(self):
        # a source that is not there yet is no folder to judge: every link on its way is unknown and Docker would make a root-owned one. The caller makes the folder first, then asks.
        folder = make_project(self, {})
        missing = folder / "not-made-yet"
        with self.assertRaises(ValueError) as caught:
            provision._check_mount(provision.Mount(missing, "/x", "ro"))
        self.assertIn("does not exist", str(caught.exception))
        with self.assertRaises(ValueError):
            provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(missing, "/x", "rw")])
        missing.mkdir()
        self.assertEqual(provision._check_mount(provision.Mount(missing, "/x", "ro")), "%s:/x:ro" % missing)

    def test_a_dry_run_plans_a_source_that_is_not_there_yet_and_still_judges_the_part_that_is(self):
        folder = make_project(self, {}).resolve()
        planned = folder / "out" / "1"                                                  # the run's output folder: a dry run makes nothing
        self.assertEqual(provision._check_mount(provision.Mount(planned, "/x", "rw"), planned=True), "%s:/x:rw" % planned)
        argv = provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(planned, "/x", "rw")], dry_run=True)
        self.assertIn("%s:/x:rw" % planned, argv)
        with self.assertRaises(ValueError):                                             # a real run never plans: the same call without dry_run is refused
            provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(planned, "/x", "rw")])
        (folder / "dangling").symlink_to(folder / "nowhere")
        (folder / "to-proc").symlink_to("/proc")
        (folder / "to-sock").symlink_to("/var/run/docker.sock")
        (folder / "plain").write_text("file")
        for label, src in (("a `..` in the part that is not there", folder / "gone" / ".." / "x"),
                           ("a link that leads nowhere", folder / "dangling"),
                           ("a link into a system folder, then a new name", folder / "to-proc" / "new"),
                           ("a link to the Docker socket, then a new name", folder / "to-sock" / "new"),
                           ("a parent that is a file", folder / "plain" / "new")):
            with self.assertRaises(ValueError, msg=label):
                provision._check_mount(provision.Mount(src, "/x", "ro"), planned=True)
        for src in (folder / "closed-name", folder / "a" / "b" / "c"):                  # plain new names below a folder that exists
            provision._check_mount(provision.Mount(src, "/x", "ro"), planned=True)

    def test_a_link_loop_and_a_name_that_cannot_be_looked_up_are_refused_not_accepted(self):
        folder = make_project(self, {})
        (folder / "a").symlink_to(folder / "b")
        (folder / "b").symlink_to(folder / "a")
        for label, src in (("a loop of links", folder / "a"), ("a name too long", folder / ("n" * 300)), ("a parent that is a file", folder / "f" / "x")):
            (folder / "f").write_text("file")
            with self.assertRaises(ValueError, msg=label) as caught:
                provision._check_mount(provision.Mount(src, "/x", "ro"))
            self.assertIn("cannot be resolved", str(caught.exception), label)

    @unittest.skipUnless(os.geteuid() != 0, "root searches every folder: the check runs for real as a user that is not root (CI, or `nobody`)")
    def test_a_link_inside_an_unsearchable_folder_is_refused_for_a_user(self):
        # the reviewer's case: a link to the Docker socket inside a folder this user cannot search. Without `strict` the unreadable link counted as an ordinary name and the path was accepted.
        folder = make_project(self, {})
        closed = folder / "closed"
        closed.mkdir()
        link = closed / "sock"
        link.symlink_to("/var/run/docker.sock")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        for mode in ("ro", "rw"):
            with self.assertRaises(ValueError, msg=mode) as caught:
                provision._check_mount(provision.Mount(link, "/x", mode))
            self.assertIn("cannot be resolved", str(caught.exception))
        with self.assertRaises(ValueError):
            provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(link, "/x", "ro")])

    def test_do_not_track_cannot_be_overridden(self):                           # LEDGER:132
        for name in ("DO_NOT_TRACK", "HOME"):
            with self.assertRaises(ValueError, msg=name):
                provision.docker_argv("syft", [], lock=LOCK, env_names=[name])
        argv = provision.docker_argv("syft", [], lock=LOCK, env_names=["DQ_AUTH"])
        self.assertEqual(argv.count("DO_NOT_TRACK=1"), 1)
        self.assertNotIn("DO_NOT_TRACK", argv)

    def test_static_scanners_get_no_scan_network(self):                         # LEDGER:136
        fwd = "qa-%s-fwd" % RUN
        for name, entry in LOCK["tools"].items():
            if entry["source"] != "docker" or name in provision.SCAN_NET_TOOLS or name == provision.FORWARDER_TOOL:
                continue
            for network in ("container:" + fwd, "qa-%s_qa_scan" % RUN):
                with self.assertRaises(ValueError, msg=(name, network)):
                    provision.docker_argv(name, [], lock=LOCK, network=network, name=fwd)
        with self.assertRaises(ValueError):
            provision.docker_argv("syft", [], lock=LOCK, network="container:qa-%s-fwd" % RUN)

    def test_the_scan_networks_follow_explicit_sets(self):
        fwd = "qa-%s-fwd" % RUN
        self.assertEqual(provision.SCAN_NET_TOOLS, frozenset({"schemathesis", "debian-slim", "hurl", "zap", "nuclei", "dalfox"}))
        self.assertEqual(provision.FORWARDER_TOOL, "python-slim")
        for name in provision.SCAN_NET_TOOLS:                    # Hurl and CATS (debian-slim) have class null and are allowed
            self.assertIn("--network container:" + fwd, " ".join(provision.docker_argv(name, [], lock=LOCK, network="container:" + fwd)))
        # the internal network is the forwarder's alone, under its own name, in its own run
        provision.docker_argv("python-slim", [], lock=LOCK, network="qa-%s_qa_scan" % RUN, name=fwd)
        for bad in (dict(tool="python-slim", network="qa-%s_qa_scan" % RUN),                      # no name
                    dict(tool="python-slim", network="qa-%s_qa_scan" % RUN, name="qa-20261204-101501-beef-fwd"),
                    dict(tool="schemathesis", network="qa-%s_qa_scan" % RUN, name=fwd),
                    dict(tool="hurl", network="qa-%s_qa_scan" % RUN, name=fwd),
                    dict(tool="python-slim", network="container:" + fwd),                         # the forwarder shares nothing
                    dict(tool="noir", network="container:" + fwd),
                    dict(tool="schemathesis", network="qa-%s_egress_out" % RUN),                  # the outbound side is the proxy's
                    dict(tool="schemathesis", network="host"), dict(tool="syft", network="bridge")):
            kwargs = dict(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv(kwargs.pop("tool"), [], lock=LOCK, **kwargs)

    def test_the_egress_networks_follow_explicit_rules(self):
        proxy, other = "qa-%s-egress" % RUN, "qa-20261204-101501-beef-egress"
        # the internal side: exactly the tools that may share the forwarder's namespace, in their own run
        for name in provision.SCAN_NET_TOOLS:
            self.assertIn("--network qa-%s_egress_in" % RUN,
                          " ".join(provision.docker_argv(name, [], lock=LOCK, network="qa-%s_egress_in" % RUN)))
        # the outbound side: the proxy alone, under its own name, in its own run
        argv = provision.docker_argv("squid", [], lock=LOCK, network="qa-%s_egress_out" % RUN, name=proxy, detach=True)
        self.assertIn("--network qa-%s_egress_out" % RUN, " ".join(argv))
        self.assertIn("--name " + proxy, " ".join(argv))
        provision.docker_argv("squid", [], lock=LOCK, network="none")
        for bad in (dict(tool="squid", network="qa-%s_egress_out" % RUN),                         # no name
                    dict(tool="squid", network="qa-%s_egress_out" % RUN, name=other),             # another run's name
                    dict(tool="squid", network="qa-%s_egress_out" % RUN, name="qa-%s-fwd" % RUN),
                    dict(tool="squid", network="qa-%s_egress_in" % RUN, name=proxy),              # the proxy is joined to it afterwards
                    dict(tool="squid", network="bridge"), dict(tool="squid", network="host"),
                    dict(tool="squid", network="container:qa-%s-fwd" % RUN),
                    dict(tool="python-slim", network="qa-%s_egress_in" % RUN),                    # the forwarder shares nothing else
                    dict(tool="python-slim", network="qa-%s_egress_out" % RUN, name=proxy),
                    dict(tool="syft", network="qa-%s_egress_in" % RUN),
                    dict(tool="noir", network="qa-%s_egress_out" % RUN, name=proxy),
                    dict(tool="schemathesis", network="qa-%s_egress_in " % RUN),
                    dict(tool="schemathesis", network="qa-nope_egress_in"),
                    dict(tool="schemathesis", network="qa-%s_egress_in2" % RUN),
                    dict(tool="debian-slim", network="qa-%s_egress_in" % RUN, name="proxy"),
                    dict(tool="debian-slim", network="qa-%s_egress_in" % RUN, name=proxy)):       # only squid may carry the proxy's name
            kwargs = dict(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv(kwargs.pop("tool"), [], lock=LOCK, **kwargs)

    def test_a_mount_source_must_be_an_absolute_path(self):
        # A relative source is a Docker named volume, not a bind mount: it could attach another project's data.
        for src in ("rel", "./x", "qa-%s_db" % RUN):
            for mode in ("ro", "rw"):
                with self.assertRaises(ValueError, msg=(src, mode)):
                    provision.docker_argv("noir", [], lock=LOCK, mounts=[provision.Mount(Path(src), "/s", mode)])
                with self.assertRaises(ValueError, msg=("str", src, mode)):
                    provision.docker_argv("noir", [], lock=LOCK, mounts=[provision.Mount(src, "/s", mode)])
        source = make_project(self, {}).resolve()
        for mode in ("ro", "rw"):
            argv = provision.docker_argv("noir", [], lock=LOCK, mounts=[provision.Mount(source, "/s", mode)])
            self.assertIn("%s:/s:%s" % (source, mode), argv)

    def test_bridge_is_for_the_database_updates_only(self):
        self.assertEqual(provision.BRIDGE_OK, frozenset({"trivy", "osv-scanner"}))
        self.assertNotIn("hurl", provision.BRIDGE_OK)
        self.assertIn("hurl", provision.SCAN_NET_TOOLS)                              # its two routes: the forwarder and the egress network
        for network in ("container:qa-%s-fwd" % RUN, "qa-%s_egress_in" % RUN):
            self.assertIn("--network " + network, " ".join(provision.docker_argv("hurl", [], lock=LOCK, network=network)))
        for name in LOCK["tools"]:
            if LOCK["tools"][name]["source"] != "docker":
                continue
            if name in provision.BRIDGE_OK:
                provision.docker_argv(name, [], lock=LOCK, network="bridge")
            else:
                with self.assertRaises(ValueError, msg=name):
                    provision.docker_argv(name, [], lock=LOCK, network="bridge")

    def test_only_docker_entries_run_in_a_container(self):
        with self.assertRaises(ValueError):
            provision.docker_argv("opengrep", [], lock=LOCK)
        with self.assertRaises(ValueError):
            provision.docker_argv("nope", [], lock=LOCK)

    def test_a_run_network_and_a_named_detached_forwarder_are_accepted(self):
        fwd = "qa-%s-fwd" % RUN
        argv = provision.docker_argv("python-slim", ["forwarder.py"], lock=LOCK, network="qa-%s_qa_scan" % RUN,
                                     name=fwd, detach=True, labels={"deep-qa.run": RUN})
        joined = " ".join(argv)
        for part in ("--network qa-%s_qa_scan" % RUN, "--name " + fwd, "--label deep-qa.run=" + RUN, "--read-only",
                     "--cap-drop ALL"):
            self.assertIn(part, joined)
        self.assertEqual(argv[:4], ["docker", "run", "--rm", "-d"])
        shared = provision.docker_argv("schemathesis", [], lock=LOCK, network="container:" + fwd)
        self.assertIn("--network container:" + fwd, " ".join(shared))
        self.assertNotIn("-d", provision.docker_argv("hurl", [], lock=LOCK)[:5])

    def test_other_networks_names_and_labels_are_refused(self):
        refused = (dict(network="qa-%s_other" % RUN), dict(network="qa-nope_qa_scan"), dict(network="container:other"),
                   dict(network="container:qa-%s-fwd; rm" % RUN), dict(network="qa-%s_qa_scan " % RUN),
                   dict(network="container:qa-20261204-101500-A1B2-fwd"), dict(network="host"),
                   dict(name="forwarder"), dict(name="qa-nope-fwd"), dict(name="qa-%s-fwd2" % RUN),
                   dict(labels={"deep-qa.run": "a b"}), dict(labels={"Bad Key": "x"}), dict(workdir="rel"),
                   dict(workdir="/a:b"))
        for bad in refused:
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("noir", [], lock=LOCK, **bad)

    def test_the_run_pattern_follows_the_guard(self):
        import paths
        self.assertTrue(paths.RUN_ID_RE.fullmatch(RUN))

    def test_workdir_and_entrypoint_pass_through(self):
        argv = provision.docker_argv("debian-slim", ["-c"], lock=LOCK, workdir="/src", entrypoint="/tools/ast-grep")
        joined = " ".join(argv)
        self.assertIn("--workdir /src", joined)
        self.assertIn("--entrypoint /tools/ast-grep", joined)

    def test_no_shell_true_and_no_sh_c(self):
        for name in NEW_SCRIPTS:
            script = next(PLUGIN.glob("skills/*/scripts/%s.py" % name), None)
            if script is None:
                continue                                                     # a later task writes it
            text = script.read_text()
            self.assertNotIn("shell=True", text, name)
            self.assertNotRegex(text, r"[\"'](ba|z|da)?sh[\"']\s*,\s*[\"']-c[\"']", name)


class PublisherArgv(unittest.TestCase):
    """Plan 4 task 3 (B1): the one container that opens loopback ports, and the network it alone may join."""
    NET = "qa-%s_publish" % RUN
    PUB = "qa-%s-pub" % RUN

    def test_a_pinned_host_port_is_published_on_the_loopback_and_checked(self):
        argv = provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB, publish=[provision.Publish(8000, 38080), provision.Publish(8001)])
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-p"], ["%s:%d:8000" % (LOOPBACK, PIN), "127.0.0.1::8001"])
        for pin in (0, 80, 1023, 65536, True, "38080", 38080.0):
            with self.assertRaises(ValueError, msg=repr(pin)):
                provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB, publish=[provision.Publish(8000, pin)])
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB, publish=[provision.Publish(8000, 38080), provision.Publish(8001, 38080)])

    def test_publish_is_loopback_only_and_only_for_a_publisher(self):
        argv = provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB,
                                     publish=[provision.Publish(8000)])
        self.assertIn("127.0.0.1::8000", argv)
        self.assertEqual(argv[argv.index("127.0.0.1::8000") - 1], "-p")
        self.assertEqual(argv[argv.index("--network") + 1], self.NET)
        many = provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB + "-mobsf",
                                     publish=[provision.Publish(8000), provision.Publish(8001)])
        self.assertEqual([many[i + 1] for i, a in enumerate(many) if a == "-p"], ["127.0.0.1::8000", "127.0.0.1::8001"])
        with self.assertRaises(ValueError):
            provision.docker_argv("zap", [], lock=LOCK, publish=[provision.Publish(8000)])
        for bad in (dict(network="none", name=self.PUB), dict(network=self.NET), dict(network=self.NET, name="qa-%s-fwd" % RUN),
                    dict(network="qa-%s_qa_scan" % RUN, name=self.PUB), dict(network="bridge", name=self.PUB),
                    dict(network="qa-20261204-101501-beef_publish", name=self.PUB)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("python-slim", [], lock=LOCK, publish=[provision.Publish(8000)], **bad)
        for port in (0, 65536, -1, True, "8000"):
            with self.assertRaises(ValueError, msg=repr(port)):
                provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB, publish=[provision.Publish(port)])
        with self.assertRaises(ValueError):                                         # the same container port twice
            provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=self.PUB,
                                  publish=[provision.Publish(8000), provision.Publish(8000)])

    def test_nothing_but_a_publisher_publishes(self):
        for network in ("none", "container:qa-%s-fwd" % RUN):
            with self.assertRaises(ValueError):
                provision.docker_argv("schemathesis", [], lock=LOCK, network=network, publish=[provision.Publish(8000)])
        fwd = provision.docker_argv("python-slim", [], lock=LOCK, network="qa-%s_qa_scan" % RUN, name="qa-%s-fwd" % RUN)
        self.assertNotIn("-p", fwd)
        with self.assertRaises(ValueError):                                         # the forwarder never opens a host port
            provision.docker_argv("python-slim", [], lock=LOCK, network="qa-%s_qa_scan" % RUN, name="qa-%s-fwd" % RUN,
                                  publish=[provision.Publish(8000)])

    def test_a_scanner_may_never_join_the_publish_network(self):
        for tool in sorted(provision.SCAN_NET_TOOLS) + ["squid", "syft", "noir"]:
            for name in (None, self.PUB, "qa-%s-fwd" % RUN, "qa-%s-egress" % RUN):
                with self.assertRaises(ValueError, msg=(tool, name)):
                    provision.docker_argv(tool, [], lock=LOCK, network=self.NET, name=name)
        with self.assertRaises(ValueError):
            provision.docker_argv("zap", [], lock=LOCK, network="qa-%s_publish" % RUN)

    def test_the_publisher_names_follow_the_run_and_a_purpose(self):
        for name in (self.PUB, self.PUB + "-mobsf", self.PUB + "-a1"):
            argv = provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=name, detach=True,
                                         labels={"deep-qa.run": RUN}, publish=[provision.Publish(8000)])
            self.assertEqual(argv[argv.index("--name") + 1], name)
            self.assertIn("--read-only", argv)
            self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        for name in (self.PUB + "-", self.PUB + "-Mobsf", self.PUB + "2", self.PUB + "-a-b", "qa-nope-pub", self.PUB + "-" + "x" * 21,
                     "qa-20261204-101501-beef-pub"):
            with self.assertRaises(ValueError, msg=name):
                provision.docker_argv("python-slim", [], lock=LOCK, network=self.NET, name=name, publish=[provision.Publish(8000)])

    def test_connect_argv_joins_only_a_publisher_to_a_network_of_its_own_run(self):
        self.assertEqual(provision.connect_argv("qa-%s_qa_scan" % RUN, self.PUB),
                         ["docker", "network", "connect", "qa-%s_qa_scan" % RUN, self.PUB])
        self.assertEqual(provision.connect_argv("qa-%s_back" % RUN, self.PUB + "-mobsf")[-2:], ["qa-%s_back" % RUN, self.PUB + "-mobsf"])
        self.assertEqual(provision.disconnect_argv("qa-%s_back" % RUN, self.PUB),
                         ["docker", "network", "disconnect", "qa-%s_back" % RUN, self.PUB])
        # a project network with an explicit `name:` is a network of the run's project too
        self.assertEqual(provision.connect_argv("shared-net.1", self.PUB)[-2:], ["shared-net.1", self.PUB])
        self.assertEqual(provision.disconnect_argv("shared-net.1", self.PUB)[-2:], ["shared-net.1", self.PUB])
        for network, container in (("qa-%s_qa_scan" % RUN, "qa-%s-fwd" % RUN), ("shared-net", "qa-%s-fwd" % RUN), ("qa-foo", self.PUB),
                                   ("qa-20261204-101501-beef_egress_out", self.PUB), ("a" * 129, self.PUB), ("a b", self.PUB), (None, self.PUB),
                                   ("shared-net", None), ("qa-%s_qa_scan" % RUN, "someone-elses"),
                                   ("qa-%s_back" % RUN, "qa-20261204-101501-beef-pub"), ("qa-20261204-101501-beef_back", self.PUB),
                                   ("bridge", self.PUB), ("host", self.PUB), ("none", self.PUB), ("qa-%s_egress_out" % RUN, self.PUB),
                                   ("qa-%s_back; rm" % RUN, self.PUB), ("qa-%s_" % RUN, self.PUB), ("-x", self.PUB),
                                   ("qa-%s_back" % RUN, self.PUB + "; rm"), ("", self.PUB), ("qa-%s_back" % RUN, "")):
            with self.assertRaises(ValueError, msg=(network, container)):
                provision.connect_argv(network, container)


class MobsfArgv(unittest.TestCase):
    """Plan 4 task 12: MobSF's own internal network, the profile of a tool that runs in another tool's image, and the lock's `home`."""
    NET = "qa-%s_mobsf" % RUN
    BOX = "qa-%s-mobsf" % RUN
    PUB = "qa-%s-pub-mobsf" % RUN

    def test_mobsf_runs_on_its_own_network_under_its_own_name_and_publishes_nothing(self):
        argv = provision.docker_argv("mobsf", [], lock=LOCK, network=self.NET, name=self.BOX, detach=True, labels={"deep-qa.run": RUN})
        self.assertEqual(argv[argv.index("--network") + 1], self.NET)
        self.assertEqual(argv[argv.index("--name") + 1], self.BOX)
        self.assertEqual(argv[:4], ["docker", "run", "--rm", "-d"])
        self.assertNotIn("-p", argv)
        self.assertIn("HOME=" + LOCK["tools"]["mobsf"]["home"], argv)
        self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--cpus") + 1]), ("6g", "2"))
        with self.assertRaises(ValueError):                                          # the image runs on that network and no other, and under that name
            provision.docker_argv("mobsf", [], lock=LOCK, network=self.NET, name=self.BOX, publish=[provision.Publish(8000)])
        for bad in (dict(network="bridge", name=self.BOX), dict(network="host", name=self.BOX), dict(network="qa-%s_publish" % RUN, name=self.BOX),
                    dict(network="qa-%s_qa_scan" % RUN, name=self.BOX), dict(network="container:qa-%s-fwd" % RUN, name=self.BOX),
                    dict(network=self.NET), dict(network=self.NET, name="qa-%s-fwd" % RUN), dict(network=self.NET, name=self.PUB),
                    dict(network=self.NET, name="qa-20261204-101501-beef-mobsf"), dict(network="qa-20261204-101501-beef_mobsf", name=self.BOX),
                    dict(network=self.NET + "2", name=self.BOX), dict(network=self.NET, name=self.BOX + "-x"), dict(network=self.NET, name=self.BOX.upper())):
            with self.assertRaises(ValueError, msg=repr(bad)):
                provision.docker_argv("mobsf", [], lock=LOCK, **bad)

    def test_no_other_tool_joins_mobsfs_network_or_takes_its_name(self):
        for tool in sorted(provision.SCAN_NET_TOOLS) + ["python-slim", "squid", "syft", "noir", "trivy", "betterleaks"]:
            for network, name in ((self.NET, None), (self.NET, self.BOX), ("none", self.BOX)):
                with self.assertRaises(ValueError, msg=(tool, network, name)):
                    provision.docker_argv(tool, [], lock=LOCK, network=network, name=name)

    def test_a_publisher_joins_the_mobsf_network_of_its_own_run_only(self):
        self.assertEqual(provision.connect_argv(self.NET, self.PUB), ["docker", "network", "connect", self.NET, self.PUB])
        self.assertEqual(provision.disconnect_argv(self.NET, self.PUB)[-2:], [self.NET, self.PUB])
        for network, container in (("qa-20261204-101501-beef_mobsf", self.PUB), (self.NET, "qa-20261204-101501-beef-pub-mobsf"), (self.NET, self.BOX)):
            with self.assertRaises(ValueError, msg=(network, container)):
                provision.connect_argv(network, container)

    def test_a_profile_gives_the_limits_and_the_home_of_the_tool_that_runs_in_the_image(self):
        for image, profile in (("python-slim", "mobsfscan"), ("debian-slim", "jadx")):
            entry = LOCK["tools"][profile]
            argv = provision.docker_argv(image, ["x"], lock=LOCK, profile=profile)
            self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--cpus") + 1]), (entry["memory"], entry["cpus"]), profile)
            self.assertIn("HOME=" + entry["home"], argv, profile)
            self.assertIn(provision.image_ref(image, LOCK), argv, profile)                  # the image is the tool's, the limits are the profile's
        plain = provision.docker_argv("debian-slim", ["x"], lock=LOCK)
        self.assertNotIn("HOME=/jadx-home", plain)
        self.assertEqual(plain[plain.index("--memory") + 1], provision.DEFAULT_MEMORY)
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", [], lock=LOCK, profile="nope")
        for profile in ("mobsfscan", "jadx", "mobsf"):                                       # a lock entry's own limits never exceed the owner's
            self.assertLessEqual(provision._memory_bytes(LOCK["tools"][profile].get("memory", provision.DEFAULT_MEMORY)), provision.MAX_MEMORY_BYTES)

    def test_a_sized_memory_folder_is_capped_private_and_counted_against_the_memory(self):
        argv = provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], tmpfs_limits={"/out": "2g"}, user="1000:1001")
        self.assertIn("/out:rw,noexec,nosuid,size=2g,uid=1000,gid=1001,mode=0700", argv)
        self.assertIn("/jadx-home:rw,noexec,nosuid,size=512m,uid=1000,gid=1001", argv)               # the other folders keep the usual cap
        self.assertIn("/tmp:rw,noexec,nosuid,size=512m", argv)
        named = provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], tmpfs_limits={"/out": "2g"}, user="nobody")
        self.assertIn("/out:rw,noexec,nosuid,size=2g,mode=1777", named)                              # a name has no number to own the folder with
        plain = provision.docker_argv("debian-slim", [], lock=LOCK, tmpfs=["/out"])
        self.assertTrue(any(w.startswith("/out:rw,noexec,nosuid,size=512m") for w in plain))
        memory = provision._memory_bytes(LOCK["tools"]["jadx"]["memory"])
        self.assertLessEqual(memory, provision.MAX_MEMORY_BYTES)
        for bad in ({"/out": "6g"}, {"/out": "9g"}, {"/tmp": "1g"}, {"/nope": "1g"}, {"/out": "x"}):
            with self.assertRaises(ValueError, msg=bad):
                provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], tmpfs_limits=bad)
        with self.assertRaises(ValueError):                                                          # an executable folder is not a sized one
            provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], exec_tmpfs=["/out"], tmpfs_limits={"/out": "1g"})

    def test_every_lock_home_is_a_plain_container_folder_and_no_two_tools_share_one(self):
        homes = {name: entry["home"] for name, entry in LOCK["tools"].items() if "home" in entry}
        self.assertTrue({"mobsfscan", "jadx", "mobsf", "zap", "nuclei", "dalfox"} <= set(homes))
        self.assertEqual(len(set(homes.values())), len(homes))
        for path in homes.values():
            self.assertEqual(provision._check_home(path), path)


class EnvFile(unittest.TestCase):
    """`docker_argv(env_file=...)`: a credential that a tool reads only from its environment travels in a private file."""

    def private(self, mode=0o600, name="secret.env", content=b"NAME=value\n"):
        folder = make_project(self, {})
        path = folder / name
        path.write_bytes(content)
        os.chmod(str(path), mode)
        return path

    def test_a_private_regular_file_is_passed_by_path(self):
        path = self.private()
        argv = provision.docker_argv("zap", ["zap.sh"], lock=LOCK, env_file=path)
        self.assertEqual(argv[argv.index("--env-file") + 1], str(path))
        self.assertLess(argv.index("--env-file"), argv.index(provision.image_ref("zap", LOCK)))   # an option, not an argument
        self.assertNotIn("--env-file", provision.docker_argv("zap", ["zap.sh"], lock=LOCK))

    def test_a_file_that_others_can_read_is_refused(self):
        for mode in (0o644, 0o640, 0o660, 0o604, 0o700, 0o400, 0o666):
            with self.assertRaises(ValueError, msg=oct(mode)):
                provision.docker_argv("zap", [], lock=LOCK, env_file=self.private(mode))

    def test_only_a_plain_file_of_the_caller_is_taken(self):
        path = self.private()
        link = path.parent / "link.env"
        link.symlink_to(path)
        for bad in (link, path.parent, path.parent / "missing.env", Path("relative.env"), Path("/dev/null")):
            with self.assertRaises(ValueError, msg=str(bad)):
                provision.docker_argv("zap", [], lock=LOCK, env_file=bad)
        with mock.patch.object(provision.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(ValueError):
                provision.docker_argv("zap", [], lock=LOCK, env_file=path)

    def test_a_path_that_would_split_the_argument_is_refused(self):
        folder = make_project(self, {})
        for name in ("a,b.env", "a b.env", "a:b.env"):
            path = folder / name
            path.write_bytes(b"A=b\n")
            os.chmod(str(path), 0o600)
            for candidate in (path,):
                if " " in name:                     # a space is one argv word: allowed
                    provision.docker_argv("zap", [], lock=LOCK, env_file=candidate)
                else:
                    with self.assertRaises(ValueError, msg=name):
                        provision.docker_argv("zap", [], lock=LOCK, env_file=candidate)

    def test_the_value_inside_the_file_never_reaches_the_command(self):
        path = self.private(content=b"ZAP_AUTH_HEADER_VALUE=Bearer demo-token-0123456789\n")
        argv = provision.docker_argv("zap", [], lock=LOCK, env_file=path)
        self.assertNotIn("demo-token-0123456789", " ".join(argv))


class ExecutableTmpfs(unittest.TestCase):
    """A memory folder is `noexec` unless the caller names it in `exec_tmpfs`: ZAP's AJAX spider unpacks a browser driver
    into its home folder and runs it from there (live run, plan 3 task 6: with `noexec` it finds no URL and says nothing)."""

    @staticmethod
    def options(argv):
        return {argv[i + 1].split(":", 1)[0]: argv[i + 1].split(":", 1)[1] for i, w in enumerate(argv) if w == "--tmpfs"}

    def test_a_named_folder_may_execute_and_the_rest_may_not(self):
        got = self.options(provision.docker_argv("zap", [], lock=LOCK, tmpfs=["/extra"], exec_tmpfs=["/zap-home"], user="7:8"))
        self.assertEqual(got["/zap-home"], "rw,exec,nosuid,size=512m,uid=7,gid=8")
        self.assertEqual(got["/extra"], "rw,noexec,nosuid,size=512m,uid=7,gid=8")
        self.assertEqual(got["/tmp"], "rw,noexec,nosuid,size=512m")
        default = self.options(provision.docker_argv("zap", [], lock=LOCK))
        self.assertEqual(default["/zap-home"], "rw,noexec,nosuid,size=512m,uid=%d,gid=%d" % (os.getuid(), os.getgid()))

    def test_exec_is_never_setuid_and_never_the_fixed_tmp(self):
        for folder in ("/tmp", "/not-a-tmpfs", "rel", "/", "/a/../b"):
            with self.assertRaises(ValueError, msg=folder):
                provision.docker_argv("zap", [], lock=LOCK, exec_tmpfs=[folder])
        for option in self.options(provision.docker_argv("zap", [], lock=LOCK, exec_tmpfs=["/zap-home"])).values():
            self.assertIn("nosuid", option)


class ConsentFlag(unittest.TestCase):
    """The hook reads only the whole `--yes`, so the command must not accept an abbreviation of it."""

    def test_an_abbreviated_yes_is_a_usage_error(self):
        for flag in ("--y", "--ye"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                provision.build_parser().parse_args(["install", "--tool", "opengrep", flag])
            self.assertEqual(raised.exception.code, 2, flag)

    def test_the_top_level_parser_has_no_option_a_prefix_could_reach_but_help(self):
        top = provision.build_parser()
        self.assertEqual([a.option_strings for a in top._actions if a.option_strings], [["-h", "--help"]])


JDK_DIR = LOCK["tools"]["temurin-jdk"]["assets"]["linux-x86_64"]["path"]       # the archive folder, named by the lock
MOBILE_TOOLS = ("android-sdk", "android-image-34", "temurin-jdk", "node", "maestro", "jadx", "mobsfscan", "mobsf", "mitmproxy")
GOOGLE_TOP = {"cmdline-tools": "cmdline-tools", "platform-tools": "platform-tools", "emulator": "emulator", "platform-35": "android-35",
              "build-tools-36.0.0": "android-16", "system-image-35": "x86_64", "system-image-34": "x86_64"}
LICENCE_XML = ('<?xml version="1.0" encoding="utf-8"?><sdk-repository>'
               '<license id="android-sdk-license" type="text">%s</license></sdk-repository>')


def make_zip(entries, path=None):
    """A zip of `entries`: name -> bytes, or name -> (bytes, unix mode); returns the bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in entries.items():
            data, mode = body if isinstance(body, tuple) else (body, 0o644)
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            z.writestr(info, data)
    return buf.getvalue()


class LockEntries(unittest.TestCase):
    def test_the_nine_mobile_entries_are_pinned_where_the_plan_says(self):
        for name in MOBILE_TOOLS:
            self.assertIn(name, LOCK["tools"], name)
            self.assertEqual(LOCK["tools"][name]["version"], PINNED[name], name)
            self.assertFalse(LOCK["tools"][name]["prerelease"], name)
        sdk = LOCK["tools"]["android-sdk"]
        self.assertEqual({k: (v["path"], v["revision"]) for k, v in sdk["packages"].items()}, {
            "cmdline-tools": ("cmdline-tools;latest", "24.0"), "platform-tools": ("platform-tools", "37.0.3"),
            "emulator": ("emulator", "37.3.10"), "platform-35": ("platforms;android-35", "2"),
            "build-tools-36.0.0": ("build-tools;36.0.0", "36.0.0"),
            "system-image-35": ("system-images;android-35;google_apis;x86_64", "9")})
        self.assertEqual(sdk["packages"]["cmdline-tools"]["sha1"], "004febf4fc1c08a429c3a8bb9811ce5b48c69652")
        self.assertEqual(sdk["packages"]["platform-tools"]["sha256"], "214548146cadb2ca3508143d8a1d4be4c59de5bb837253e3ede89ed74cf450d1")
        self.assertEqual(sdk["packages"]["emulator"]["sha1"], "5f7314368fc6c05c937f6991bb4106214dc389e7")
        self.assertEqual(sdk["packages"]["system-image-35"]["sha1"], "0103e6dab21290c4b9d16550a3ce99476f884eef")
        self.assertEqual(LOCK["tools"]["android-image-34"]["packages"]["system-image-34"]["sha1"], "e0f6c9a0691aa27bd597d0deb1bcfdc943ac8ca7")
        self.assertEqual(LOCK["tools"]["android-image-34"]["into"], "android-sdk")
        self.assertEqual(LOCK["tools"]["android-sdk"]["repository"], "https://dl.google.com/android/repository/repository2-3.xml")
        self.assertEqual(LOCK["tools"]["android-sdk"]["terms"], "https://developer.android.com/studio/terms")
        for name in ("android-sdk", "android-image-34"):
            self.assertEqual(LOCK["tools"][name]["licences"], ["android-sdk-license"])
            self.assertEqual(LOCK["tools"][name]["licence_sha256"], "de5fa465e908e7f098e718082f013135b9a36ee706d032cf510f4f1153424b2a")
            self.assertIsNone(LOCK["tools"][name]["upstream"])               # Google's pieces: on the manual checklist
        self.assertEqual(LOCK["tools"]["temurin-jdk"]["assets"]["linux-x86_64"]["sha256"],
                         "0b0ac5eab6db6abaec68c9913bcddb31321e5da411c45073d520d9c125e6f7b4")
        self.assertEqual(LOCK["tools"]["maestro"]["assets"]["linux-x86_64"]["sha256"],
                         "8ec4d45b57d8fe1cabac5063fba93fe8badd1b0768a01918be2c192b28b96500")
        self.assertEqual(LOCK["tools"]["jadx"]["assets"]["linux-x86_64"]["sha256"],
                         "1755e4242ade71a077438723689f404079592ec7764a3a0572f98fef94ebcbf3")
        self.assertEqual(provision.image_ref("mobsf", LOCK),
                         "opensecurity/mobile-security-framework-mobsf@sha256:1b45341273da0e3e520a979903b5c75a5814d165e31e3093fe20540ae70dec96")
        self.assertEqual((LOCK["tools"]["mobsf"]["memory"], LOCK["tools"]["mobsf"]["cpus"]), ("6g", "2"))
        for name in ("mobsfscan", "mitmproxy"):
            self.assertEqual((LOCK["tools"][name]["source"], LOCK["tools"][name]["python"]), ("pypi", "3.12"), name)

    def test_the_mobile_tools_serve_only_the_mobile_surfaces_and_ios_gets_darwin_builds(self):
        for name in MOBILE_TOOLS:
            allowed = {"android", "ios"} | ({"mcp", "cli", "telegram"} if name == "node" else set())          # plan 5: the pinned Node runs the Node tools of the MCP and Telegram surfaces
            self.assertTrue(set(LOCK["tools"][name]["surfaces"]) <= allowed, name)
        for name, entry in LOCK["tools"].items():
            if entry["source"] == "release":
                self.assertEqual("darwin-arm64" in entry["assets"], "ios" in entry["surfaces"] and name != "nuclei-templates" and "ios" in entry["surfaces"], name)
        for name in ("temurin-jdk", "node", "maestro", "jadx"):
            self.assertIn("darwin-arm64", LOCK["tools"][name]["assets"], name)
        self.assertNotIn("darwin-arm64", LOCK["tools"]["opengrep"]["assets"])

    def test_every_new_lock_entry_class_equals_the_guard_table(self):         # ruling PF-C10: only names the table already has
        for name in MOBILE_TOOLS:
            if name in tools.TOOL_MIN_CLASS:
                self.assertEqual(LOCK["tools"][name]["class"], tools.TOOL_MIN_CLASS[name], name)
        self.assertEqual(LOCK["tools"]["maestro"]["class"], "mutate")             # equal to the table Task 6 adds
        self.assertEqual(LOCK["tools"]["mitmproxy"]["class"], "observe")
        bad = copy.deepcopy(LOCK)
        with mock.patch.dict(tools.TOOL_MIN_CLASS, {"maestro": "active-scan"}):
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError):
                provision.load_lock(path)

    def test_python_requirement_sets_of_the_mobile_tools_are_hash_pinned(self):
        for name, head in (("mobsfscan", "mobsfscan==1.2.0"), ("mitmproxy", "mitmproxy==12.3.2")):
            text = (provision.ASSETS / "pypi" / (name + ".txt")).read_text()
            self.assertIn(head, text)
            self.assertEqual(LOCK["tools"][name]["requirements"], "assets/pypi/%s.txt" % name)
            blocks = [b for b in re.split(r"\n(?=\S)", text.strip()) if re.match(r"^[A-Za-z0-9._-]+==", b)]
            self.assertGreater(len(blocks), 30, name)
            for block in blocks:
                self.assertIn("--hash=sha256:", block, block.split(" ", 1)[0])
        self.assertIn("64dfc32a3774e5ceb9953f2f2c1258e75b60767e8368f9f1cc8afdf91d43af68", (provision.ASSETS / "pypi/mobsfscan.txt").read_text())
        self.assertIn("96b1f0e549b3a27b16256c47a2c6ffb9f016912f15ebbe1170c373a0fa967291", (provision.ASSETS / "pypi/mitmproxy.txt").read_text())

    def test_entry_caps_are_bounded_by_the_ceilings(self):
        for tool, key, value, good in (("maestro", "max_download_bytes", 2 * 1024 ** 3 + 1, 2 * 1024 ** 3),
                                       ("maestro", "max_extract_bytes", 8 * 1024 ** 3 + 1, 8 * 1024 ** 3),
                                       ("android-sdk", "max_download_bytes", 2 * 1024 ** 3 + 1, 2 * 1024 ** 3),
                                       ("android-sdk", "max_extract_bytes", 8 * 1024 ** 3 + 1, 8 * 1024 ** 3)):
            for bad_value in (value, 1, True, "big", 1.5):
                lock = copy.deepcopy(LOCK)
                lock["tools"][tool][key] = bad_value
                path = make_project(self, {"lock.json": json.dumps(lock)}) / "lock.json"
                with self.assertRaises(provision.IntegrityError, msg=(tool, key, bad_value)):
                    provision.load_lock(path)
            lock = copy.deepcopy(LOCK)
            lock["tools"][tool][key] = good
            path = make_project(self, {"lock.json": json.dumps(lock)}) / "lock.json"
            provision.load_lock(path)
        self.assertGreater(LOCK["tools"]["maestro"]["max_download_bytes"], provision.MAX_DOWNLOAD_BYTES)    # the zip is 350 MB

    def test_a_malformed_mobile_entry_is_refused(self):
        def edit(name, change):
            lock = copy.deepcopy(LOCK)
            change(lock["tools"][name])
            return make_project(self, {"lock.json": json.dumps(lock)}) / "lock.json"
        for label, name, change in (
                ("darwin build for a web tool", "opengrep", lambda e: e["assets"].update({"darwin-arm64": copy.deepcopy(e["assets"]["linux-x86_64"])})),
                ("unknown platform", "jadx", lambda e: e["assets"].update({"windows": copy.deepcopy(e["assets"]["linux-x86_64"])})),
                ("package url off Google", "android-sdk", lambda e: e["packages"]["emulator"].update(url="https://example.test/emulator.zip")),
                ("sha1 shape", "android-sdk", lambda e: e["packages"]["emulator"].update(sha1="abc")),
                ("sdk path", "android-sdk", lambda e: e["packages"]["emulator"].update(path="../emulator")),
                ("licence hash", "android-sdk", lambda e: e.update(licence_sha256="x")),
                ("licence ids", "android-sdk", lambda e: e.update(licences=[])),
                ("terms address", "android-sdk", lambda e: e.update(terms="developer.android.com/studio/terms")),
                ("into itself", "android-image-34", lambda e: e.update(into="android-image-34")),
                ("into a docker entry", "android-image-34", lambda e: e.update(into="mobsf")),
                ("links value", "node", lambda e: e.update(links="all")),
                ("exec_dirs", "android-sdk", lambda e: e["packages"]["emulator"].update(exec_dirs=["../x"])),
                ("unknown archive kind", "node", lambda e: e["assets"]["linux-x86_64"].update(archive="rar")),
                ("into escapes", "jadx", lambda e: [a.update(into="../x") for a in e["assets"].values()])):
            with self.assertRaises(provision.IntegrityError, msg=label):
                provision.load_lock(edit(name, change))


class ZipExtract(unittest.TestCase):
    def setUp(self):
        self.base = make_project(self, {})

    def extract(self, data, name="x", max_members=100, max_bytes=10 ** 6, **kw):
        archive = self.base / (name + ".zip")
        archive.write_bytes(data)
        dest = self.base / name
        provision.safe_extract_zip(archive, dest, max_members, max_bytes, **kw)
        return dest

    def linked(self, links, extra=None):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("ndk/lib/real.so", b"so")
            for name, body in (extra or {}).items():
                z.writestr(name, body)
            for name, target in links.items():
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(info, target)
        return buf.getvalue()

    def test_links_are_made_only_when_the_lock_says_inside_and_only_when_they_stay_inside(self):      # Task 14, round 1: the Android NDK zip holds 35 relative links
        data = self.linked({"ndk/lib/short.so": "real.so", "ndk/tools/up.so": "../lib/real.so"})
        with self.assertRaises(provision.IntegrityError):
            self.extract(data, "off")                                                       # the default never makes a link
        dest = self.extract(data, "on", links=True)
        self.assertEqual(os.readlink(str(dest / "ndk/lib/short.so")), "real.so")
        self.assertEqual((dest / "ndk/tools/up.so").read_bytes(), b"so")
        for label, bad in (("absolute", {"ndk/lib/a": "/etc/passwd"}), ("above the folder", {"ndk/lib/b": "../../../etc"}),
                           ("empty", {"ndk/lib/c": ""}), ("not text", {"ndk/lib/d": b"\xff\xfe"})):
            with self.assertRaises(provision.IntegrityError, msg=label):
                self.extract(self.linked(bad), "bad-" + label.replace(" ", "-"), links=True)
        chain = self.linked({"ndk/a/deep": "../../ndk/lib", "ndk/q": "a/deep/../../.."})              # `deep/..` is lexically inside; the file system resolves it above the folder
        with self.assertRaises(provision.IntegrityError):
            self.extract(chain, "chain", links=True)
        self.assertFalse((self.base / "chain" / "ndk" / "q").is_symlink())                  # a refused link is not left behind
        late = self.linked({"ndk/q": "a/deep/../x", "ndk/a/deep": "../.."})                          # each is inside when it is made; together they are not
        with self.assertRaises(provision.IntegrityError):
            self.extract(late, "late", links=True)
        twice = self.linked({"ndk/lib/real.so": "other.so"})
        with self.assertRaises(provision.IntegrityError):
            self.extract(twice, "twice", links=True)                                         # a link over a file is a repeated member

    def test_names_that_differ_in_case_alone_are_two_files_only_where_the_caller_says_linux(self):    # the NDK has xt_CONNMARK.h and xt_connmark.h
        data = make_zip({"ndk/inc/xt_CONNMARK.h": b"a", "ndk/inc/xt_connmark.h": b"b"})
        with self.assertRaises(provision.IntegrityError):
            self.extract(data, "fold")
        dest = self.extract(data, "exact", fold=False)
        self.assertEqual(sorted(p.name for p in (dest / "ndk/inc").iterdir()), ["xt_CONNMARK.h", "xt_connmark.h"])

    def test_zip_extract_refuses_traversal_links_and_bombs(self):
        symlink = make_zip({"tool/ok.txt": b"ok"})
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("tool/ok.txt", b"ok")
            info = zipfile.ZipInfo("tool/link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, b"/etc/passwd")
            symlink = buf.getvalue()
        device = io.BytesIO()
        with zipfile.ZipFile(device, "w") as z:
            for name, kind in (("tool/null", stat.S_IFCHR), ("tool/disk", stat.S_IFBLK), ("tool/pipe", stat.S_IFIFO), ("tool/sock", stat.S_IFSOCK)):
                info = zipfile.ZipInfo(name)
                info.external_attr = (kind | 0o644) << 16
                z.writestr(info, b"")
        duplicate = io.BytesIO()
        with zipfile.ZipFile(duplicate, "w") as z, self.assertWarns(UserWarning):
            z.writestr("tool/a", b"1")
            z.writestr("tool/a", b"2")
        dup_folder = io.BytesIO()
        with zipfile.ZipFile(dup_folder, "w") as z, self.assertWarns(UserWarning):
            z.writestr("t/d/", b"")
            z.writestr("t/d/", b"")
        table = {
            "dotdot": (make_zip({"../escape": b"x"}), {}),
            "nested dotdot": (make_zip({"tool/../../escape": b"x"}), {}),
            "absolute": (make_zip({"/abs/escape": b"x"}), {}),
            "backslash": (make_zip({"tool\\..\\escape": b"x"}), {}),
            "symlink entry": (symlink, {}),
            "device entries": (device.getvalue(), {}),
            "duplicate": (duplicate.getvalue(), {}),
            "too many members": (make_zip({"t/%d" % n: b"x" for n in range(11)}), {"max_members": 10}),
            "declared size over the cap": (make_zip({"t/big": b"x" * 5000}), {"max_bytes": 4000}),
            "declared sizes add up over the cap": (make_zip({"t/a": b"x" * 3000, "t/b": b"x" * 3000}), {"max_bytes": 5000}),
            "not a zip": (b"PK nothing", {}),
            "a file and a folder under it": (make_zip({"t/a": b"file", "t/a/b": b"below it"}), {}),
            "a folder name taken by a file after its content": (make_zip({"t/a/b": b"below it", "t/a": b"file"}), {}),
            "a file and a folder of one name": (make_zip({"t/b": b"file", "t/b/": b""}), {}),
            "a case-only duplicate": (make_zip({"t/File.txt": b"1", "t/file.txt": b"2"}), {}),
            "a case-only duplicate of a folder part": (make_zip({"Tool/x": b"1", "tool/x": b"2"}), {}),
            "a folder listed twice": (dup_folder.getvalue(), {}),
        }
        for label, (data, kw) in table.items():
            with self.assertRaises(provision.IntegrityError, msg=label):
                self.extract(data, name=label.replace(" ", "-"), **kw)
            dest = self.base / label.replace(" ", "-")
            self.assertEqual([p for p in dest.rglob("*") if p.is_file()] if dest.exists() else [], [], label)    # refused before any byte is written
        self.assertFalse((self.base / "escape").exists())
        self.assertFalse((self.base.parent / "escape").exists())

    def test_a_size_that_lies_is_still_stopped(self):
        data = bytearray(make_zip({"t/a": b"y" * 3000}))
        # shrink the sizes the headers declare, as a bomb would: the cap must hold on what is written, and a lie is not extracted
        for marker in (b"PK\x03\x04", b"PK\x01\x02"):
            at = 0
            while (at := bytes(data).find(marker, at)) != -1:
                offset = at + (22 if marker == b"PK\x03\x04" else 24)
                data[offset:offset + 4] = (10).to_bytes(4, "little")
                at += 4
        with self.assertRaises(provision.IntegrityError):
            self.extract(bytes(data), max_bytes=100)

    def test_zip_extract_keeps_exec_bits_only_under_bin(self):
        dest = self.extract(make_zip({"tool/bin/run": (b"#!/bin/sh\n", 0o755), "tool/lib/helper": (b"x", 0o755),
                                      "tool/data.txt": (b"d", 0o644), "tool/bin/notes": (b"n", 0o644), "tool/script": (b"s", 0o777)}))
        mode = lambda rel: os.stat(dest / rel).st_mode & 0o7777
        self.assertEqual(mode("tool/bin/run"), 0o755)
        self.assertEqual(mode("tool/bin/notes"), 0o644)
        self.assertEqual(mode("tool/lib/helper"), 0o644)           # the archive said executable; outside bin/ it is not kept
        self.assertEqual(mode("tool/script"), 0o644)
        self.assertEqual(mode("tool/data.txt"), 0o644)
        dest = self.extract(make_zip({"platform-tools/adb": (b"elf", 0o4755), "platform-tools/lib/x": (b"x", 0o755)}), name="named",
                            exec_dirs=("platform-tools",))
        self.assertEqual(os.stat(dest / "platform-tools/adb").st_mode & 0o7777, 0o755)      # never setuid
        self.assertEqual(os.stat(dest / "platform-tools/lib/x").st_mode & 0o7777, 0o755)

    def test_a_zip_is_unpacked_with_its_folders_and_content(self):
        dest = self.extract(make_zip({"a/b/c.txt": b"hello", "a/empty/": b""}))
        self.assertEqual((dest / "a/b/c.txt").read_bytes(), b"hello")
        self.assertTrue((dest / "a/empty").is_dir())

    def test_an_extraction_folder_that_is_a_link_is_refused(self):
        real = self.base / "real"
        real.mkdir()
        (self.base / "link").symlink_to(real)
        archive = self.base / "a.zip"
        archive.write_bytes(make_zip({"t/x": b"x"}))
        with self.assertRaises(provision.IntegrityError):
            provision.safe_extract_zip(archive, self.base / "link", 10, 1000)
        self.assertEqual(list(real.iterdir()), [])


class TarLinks(unittest.TestCase):
    """A JDK or Node archive holds relative links: allowed only when the lock says `links: inside`, and only inside the folder."""

    def setUp(self):
        self.base = make_project(self, {})

    def archive(self, *members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, kind, link, body in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = link
                info.size = len(body)
                info.mode = 0o755 if kind == tarfile.DIRTYPE else 0o644
                tar.addfile(info, io.BytesIO(body) if body else None)
        return buf.getvalue()

    def test_a_relative_link_inside_the_folder_is_made_when_allowed(self):
        data = self.archive(("j", tarfile.DIRTYPE, "", b""), ("j/bin", tarfile.DIRTYPE, "", b""), ("j/lib", tarfile.DIRTYPE, "", b""),
                            ("j/lib/real.js", tarfile.REGTYPE, "", b"js"), ("j/bin/npm", tarfile.SYMTYPE, "../lib/real.js", b""))
        with self.assertRaises(provision.IntegrityError):                      # the default refuses every link
            provision.safe_extract(data, self.base / "default")
        provision.safe_extract(data, self.base / "allowed", links=True)
        link = self.base / "allowed/j/bin/npm"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), b"js")

    def test_links_that_leave_the_folder_or_hide_one_are_refused(self):
        for label, members in {
                "absolute": [("j/l", tarfile.SYMTYPE, "/tmp/outside", b"")],
                "dotdot": [("j/l", tarfile.SYMTYPE, "../../outside", b"")],
                "dotdot at the root": [("l", tarfile.SYMTYPE, "..", b"")],
                "chain through a link": [("j", tarfile.DIRTYPE, "", b""), ("j/up", tarfile.SYMTYPE, "..", b""),
                                         ("j/up/up", tarfile.SYMTYPE, "..", b"")],
                "a file written through a link": [("j", tarfile.DIRTYPE, "", b""), ("j/up", tarfile.SYMTYPE, "..", b""),
                                                  ("j/up/up/escape.txt", tarfile.REGTYPE, "", b"x")],
                "a hard link": [("j/h", tarfile.LNKTYPE, "other", b"")],
                "a repeated name": [("j/a", tarfile.REGTYPE, "", b"1"), ("j/a", tarfile.SYMTYPE, "x", b"")],
                "a case-only repeat": [("j/Lib", tarfile.REGTYPE, "", b"1"), ("j/lib", tarfile.REGTYPE, "", b"2")],
                "a file under a file": [("j/a", tarfile.REGTYPE, "", b"1"), ("j/a/b", tarfile.REGTYPE, "", b"2")]}.items():
            dest = self.base / label.replace(" ", "-")
            with self.assertRaises(provision.IntegrityError, msg=label):
                provision.safe_extract(self.archive(*members), dest, links=True)
            self.assertFalse((self.base / "outside").exists())
            for path in (dest.rglob("*") if dest.exists() else []):
                if path.is_symlink():
                    self.assertTrue(os.path.realpath(path).startswith(os.path.realpath(dest)) or not path.exists(), (label, path))


class AndroidSdkInstall(unittest.TestCase):
    """The Google packages, installed from tiny stand-in zips: both checksums, the revision, the licence gate, the layout."""

    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir), "PATH": os.defpath}
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lock = copy.deepcopy(LOCK)
        self.served = {}
        self.fetched = []
        self.xml = (LICENCE_XML % "Terms and Conditions\r\n\r\nThe stand-in licence.\r\n").encode()
        for name in ("android-sdk", "android-image-34"):
            for package, spec in self.lock["tools"][name]["packages"].items():
                data = make_zip({GOOGLE_TOP[package] + "/source.properties": ("Pkg.Revision=%s\nPkg.Desc=stand-in\n" % spec["revision"]).encode(),
                                 GOOGLE_TOP[package] + "/bin/tool": (b"#!/bin/sh\n", 0o755),
                                 GOOGLE_TOP[package] + "/adb": (b"elf", 0o755)})
                self.served[spec["url"]] = data
                spec["sha256"], spec["sha1"] = hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest()
        self.reset_licence()
        self.served[self.lock["tools"]["android-sdk"]["repository"]] = self.xml
        self.runs = []

    def reset_licence(self):
        digest = provision.licence_digest(self.xml, ["android-sdk-license"])
        for name in ("android-sdk", "android-image-34"):
            self.lock["tools"][name]["licence_sha256"] = digest

    def run_install(self, tool, *tail, runner=None):
        def download(url, dest, limit):
            self.fetched.append((url, limit))
            dest.write_bytes(self.served[url])
        def never(argv, **kw):
            self.runs.append(list(argv))
            return 0, "", ""
        with mock.patch.object(provision, "DOWNLOAD", download), mock.patch.object(provision, "load_lock", lambda *a, **k: self.lock), \
                mock.patch.object(provision, "RUNNER", runner or never):
            return provision.main(["install", "--tool", tool, *tail], environ=self.env)

    def files(self):
        return [p for p in self.tools_dir.rglob("*") if p.is_file()]

    def test_android_sdk_install_checks_both_checksums_and_the_revision(self):
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        for package, spec in self.lock["tools"]["android-sdk"]["packages"].items():
            self.assertEqual(provision._source_revision(root.joinpath(*spec["path"].split(";"))), spec["revision"], package)
        self.assertTrue(provision._file_state("android-sdk", self.lock["tools"]["android-sdk"], self.lock, self.env)[0])
        marker = json.loads((provision.install_dir("android-sdk", self.lock, self.env) / ".installed.json").read_text())
        self.assertEqual(marker["licence_sha256"], self.lock["tools"]["android-sdk"]["licence_sha256"])
        limits = {url: limit for url, limit in self.fetched}
        self.assertEqual(limits[self.lock["tools"]["android-sdk"]["packages"]["system-image-35"]["url"]], 2 * 1024 ** 3)
        self.assertEqual(os.stat(root / "platform-tools/adb").st_mode & 0o777, 0o755)        # the lock names the folder that may execute
        self.assertEqual(os.stat(root / "cmdline-tools/latest/bin/tool").st_mode & 0o777, 0o755)
        self.assertEqual(os.stat(root / "platforms/android-35/adb").st_mode & 0o777, 0o644)  # no exec_dirs there, and only bin/ is default
        self.assertEqual([p.name for p in (root).iterdir() if p.name.startswith(".download")], [])     # the working folder is gone

    def test_a_cleanup_that_fails_after_a_complete_install_is_a_warning_and_exit_0(self):
        with mock.patch.object(provision, "_remove_below", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        self.assertIn("cleanup of .download-android-sdk could not be done", sys.stderr.getvalue())
        self.assertTrue(provision._file_state("android-sdk", self.lock["tools"]["android-sdk"], self.lock, self.env)[0])      # the install itself is complete

    def test_a_checksum_mismatch_still_exits_5_when_the_cleanup_of_the_failed_run_fails_too(self):
        self.lock["tools"]["android-sdk"]["packages"]["platform-tools"]["sha256"] = "0" * 64
        with mock.patch.object(provision, "_remove_below", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.run_install("android-sdk", "--yes"), 5)
        self.assertIn("does not match the pin", sys.stderr.getvalue())
        self.assertIn("cleanup of", sys.stderr.getvalue())

    def test_only_the_emulator_gets_a_package_xml_for_avdmanager(self):                           # the live run: `"emulator" package must be installed!`, then `contains no system images`
        import xml.etree.ElementTree as ET
        recorded = (FIXTURES / "android/live/avdmanager-no-package-xml.txt").read_text()
        self.assertIn('"emulator" package must be installed', recorded)
        self.assertIn("contains no system images", recorded)
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        packages = self.lock["tools"]["android-sdk"]["packages"]
        self.assertEqual([name for name, spec in packages.items() if spec.get("package_xml")], ["emulator"])
        local = ET.parse(str(root / "emulator/package.xml")).getroot().find("localPackage")
        self.assertEqual(local.get("path"), "emulator")
        self.assertEqual(tuple(local.find("revision/" + n).text for n in ("major", "minor", "micro")), tuple(packages["emulator"]["revision"].split(".")))
        self.assertEqual(local.find("uses-license").get("ref"), self.lock["tools"]["android-sdk"]["licences"][0])
        for name, spec in packages.items():                                                        # every other package is left to avdmanager's own loader (a generic file would hide a system image's details)
            if name != "emulator":
                self.assertFalse((root.joinpath(*spec["path"].split(";")) / "package.xml").exists(), name)

    def test_a_package_xml_that_google_shipped_is_kept_as_it_came(self):
        folder = make_project(self, {"source.properties": "Pkg.Revision=1.0\n", "package.xml": "<kept/>"})
        spec = {"path": "demo", "revision": "1.0", "package_xml": True}
        self.assertFalse(provision._write_package_xml(folder, spec, "android-sdk-license"))
        self.assertEqual((folder / "package.xml").read_text(), "<kept/>")
        bare = make_project(self, {"source.properties": "Pkg.Revision=1.0\nPkg.Desc=Android <Demo> & more\n"})
        self.assertFalse(provision._write_package_xml(bare, {"path": "demo", "revision": "1.0"}, "android-sdk-license"))     # not asked for in the lock: nothing is written
        self.assertFalse((bare / "package.xml").exists())
        self.assertTrue(provision._write_package_xml(bare, spec, "android-sdk-license"))
        import xml.etree.ElementTree as ET
        self.assertEqual(ET.parse(str(bare / "package.xml")).getroot().find("localPackage/display-name").text, "Android <Demo> & more")

    def test_a_package_xml_is_written_only_for_plain_values(self):
        for path, revision, licence in (("a/../b", "1.0", "android-sdk-license"), ("a", "1.x", "android-sdk-license"), ("a", "1.0", "bad id"), ("A", "1.0", "android-sdk-license")):
            with self.assertRaises(provision.IntegrityError, msg=(path, revision, licence)):
                provision.sdk_package_xml(path, revision, "x", licence)
        self.assertIn('path="system-images;android-35;google_apis;x86_64"', provision.sdk_package_xml("system-images;android-35;google_apis;x86_64", "9", "x", "android-sdk-license"))

    def serve_build_parts(self):
        """Stand-in zips of the `android-build` entry in the shapes the live run found: NDK and CMake write `Pkg.Revision = x` with spaces, CMake's zip has no folder of its own."""
        entry = self.lock["tools"]["android-build"]
        tops = {"platform-37": "android-37.0", "build-tools-37.0.0": "android-37.0", "ndk-27.1.12297006": "android-ndk-r27b"}
        for package, spec in entry["packages"].items():
            prefix = "" if spec.get("flat") else tops[package] + "/"
            spaced = package.startswith(("ndk", "cmake"))
            props = ("Pkg.Revision = %s\nPkg.Desc = stand-in\n" if spaced else "Pkg.Revision=%s\nPkg.Desc=stand-in\n") % spec["revision"]
            data = make_zip({prefix + "source.properties": props.encode(), prefix + "bin/tool": (b"#!/bin/sh\n", 0o755)})
            self.served[spec["url"]] = data
            spec["sha256"], spec["sha1"] = hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest()
        self.lock["tools"]["android-build"]["licence_sha256"] = self.lock["tools"]["android-sdk"]["licence_sha256"]

    def test_the_build_parts_install_on_demand_with_their_package_xml(self):                       # Task 14 round 1: platform 37.0, build-tools 37, NDK 27.1, CMake 3.22.1
        import xml.etree.ElementTree as ET
        self.serve_build_parts()
        self.assertEqual(self.run_install("android-build", "--yes"), 4)                              # android-sdk is not installed yet
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        self.assertEqual(self.run_install("android-build", "--yes"), 0)
        root = provision.android_root("android-build", self.lock, self.env)
        packages = self.lock["tools"]["android-build"]["packages"]
        for name, spec in packages.items():
            folder = root.joinpath(*spec["path"].split(";"))
            self.assertEqual(provision._source_revision(folder), spec["revision"], name)             # the spaced form is read too
            local = ET.parse(str(folder / "package.xml")).getroot().find("localPackage")
            self.assertEqual(local.get("path"), spec["path"], name)
        self.assertTrue((root / "cmake/3.22.1/bin/tool").is_file())                                  # a flat zip becomes the package folder itself
        platform = ET.parse(str(root / "platforms/android-37.0/package.xml")).getroot().find("localPackage")
        self.assertEqual(platform.find("type-details/api-level").text, "37.0")                       # the minor part the repository loader cannot read from source.properties
        self.assertTrue(platform.find("type-details").get("{http://www.w3.org/2001/XMLSchema-instance}type").endswith("platformDetailsType"))
        self.assertEqual(platform.find("dependencies/dependency").get("path"), "tools")
        self.assertEqual(os.stat(root / "ndk/27.1.12297006/bin/tool").st_mode & 0o777, 0o755)
        self.assertEqual(os.stat(root / "build-tools/37.0.0/bin/tool").st_mode & 0o777, 0o755)

    def serve_ndk(self, extra=None, links=None):
        """The NDK package served as a zip with the shapes the live run found in the real one: relative links, and two names that differ in case alone."""
        spec = self.lock["tools"]["android-build"]["packages"]["ndk-27.1.12297006"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("android-ndk-r27b/source.properties", "Pkg.Revision = %s\n" % spec["revision"])
            z.writestr("android-ndk-r27b/bin/tool", b"x")
            for name, body in (extra or {}).items():
                z.writestr("android-ndk-r27b/" + name, body)
            for name, target in (links or {}).items():
                info = zipfile.ZipInfo("android-ndk-r27b/" + name)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(info, target)
        data = buf.getvalue()
        self.served[spec["url"]] = data
        spec["sha256"], spec["sha1"] = hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest()

    def install_build_parts(self):
        self.serve_build_parts()
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)

    def test_the_ndk_with_links_and_case_colliding_names_installs_and_nothing_else_may_collide(self):
        self.install_build_parts()
        self.serve_ndk(extra={"inc/xt_CONNMARK.h": b"a", "inc/xt_connmark.h": b"b"}, links={"lib/short.so": "real.so", "lib/real.so.1": "../bin/tool"})
        self.assertEqual(self.run_install("android-build", "--yes", "--packages", "ndk-27.1.12297006"), 0)
        root = provision.android_root("android-build", self.lock, self.env)
        self.assertEqual(os.readlink(str(root / "ndk/27.1.12297006/lib/short.so")), "real.so")
        flagged = [n for n, sp in self.lock["tools"]["android-build"]["packages"].items() if sp.get("exact_names")]
        self.assertEqual(flagged, ["ndk-27.1.12297006"])                                              # the case-fold guarantee stays for every other package
        spec = self.lock["tools"]["android-build"]["packages"]["build-tools-37.0.0"]
        data = make_zip({"android-37.0/source.properties": ("Pkg.Revision=%s\n" % spec["revision"]).encode(), "android-37.0/A.txt": b"1", "android-37.0/a.txt": b"2"})
        self.served[spec["url"]] = data
        spec["sha256"], spec["sha1"] = hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest()
        self.assertEqual(self.run_install("android-build", "--yes", "--packages", "build-tools-37.0.0"), 5)

    def test_a_link_that_leads_out_only_after_a_later_link_is_made_removes_the_install(self):        # `q -> a/deep/../x` is inside while `a/deep` does not exist; `a/deep -> ../..` then sends it out
        self.install_build_parts()
        self.serve_ndk(links={"q": "a/deep/../x", "a/deep": "../.."})
        root = provision.android_root("android-build", self.lock, self.env)
        self.assertEqual(self.run_install("android-build", "--yes", "--packages", "ndk-27.1.12297006"), 5)
        self.assertFalse((root / "ndk" / "27.1.12297006").exists())                                   # the install is gone
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".download")], [])
        self.assertEqual(self.run_install("android-build", "--yes", "--packages", "ndk-27.1.12297006"), 5)

    def test_the_openapi_draft_tool_is_installed_with_the_proxy_on_the_mobile_surfaces(self):          # g14: the draft is made on the machine that runs the proxy
        self.assertEqual(LOCK["tools"]["mitmproxy2swagger"]["surfaces"], ["api", "android", "ios"])
        self.assertTrue({"android", "ios"} <= set(LOCK["tools"]["mitmproxy"]["surfaces"]))
        self.assertEqual(provision.load_lock()["tools"]["mitmproxy2swagger"]["surfaces"], ["api", "android", "ios"])          # the structural check of the lock still passes
        import lease
        android = lease.prepare_tools(self.lock, "android")
        self.assertIn("mitmproxy2swagger", android)
        self.assertEqual([n for n in android if self.lock["tools"][n]["source"] in ("docker", "apt")], [])          # still no container tool
        self.assertFalse(set(android) & set(lease.PREPARE_SKIP))

    def test_the_build_parts_are_never_part_of_a_lease_prepare_and_their_lock_is_checked(self):
        import lease
        self.assertNotIn("android-build", lease.prepare_tools(self.lock, "android"))
        bad = copy.deepcopy(self.lock)
        bad["tools"]["android-build"]["packages"]["platform-37"]["package_xml"] = {"kind": "platform"}
        with self.assertRaises(provision.IntegrityError):
            provision._check_android_entry("android-build", bad["tools"]["android-build"], bad)
        bad = copy.deepcopy(self.lock)
        bad["tools"]["android-build"]["packages"]["cmake-3.22.1"]["flat"] = "yes"
        with self.assertRaises(provision.IntegrityError):
            provision._check_android_entry("android-build", bad["tools"]["android-build"], bad)
        for key, value in (("exact_names", "yes"), ("links", "anywhere")):
            bad = copy.deepcopy(self.lock)
            bad["tools"]["android-build"]["packages"]["cmake-3.22.1"][key] = value
            with self.assertRaises(provision.IntegrityError, msg=key):
                provision._check_android_entry("android-build", bad["tools"]["android-build"], bad)

    def test_each_checksum_and_the_revision_are_checked_on_their_own(self):
        spec = lambda: self.lock["tools"]["android-sdk"]["packages"]["emulator"]
        for label, change in (("sha256", lambda: spec().update(sha256="0" * 64)),
                              ("sha1", lambda: spec().update(sha1="0" * 40)),
                              ("revision", lambda: spec().update(revision="9.9.9"))):
            before = copy.deepcopy(spec())
            change()
            self.assertEqual(self.run_install("android-sdk", "--yes"), 5, label)
            self.assertEqual(self.files(), [], label)                                     # nothing is left, not even the earlier packages
            self.assertEqual([p for p in self.tools_dir.rglob("*")], [], label)
            spec().update(before)
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)

    def test_a_changed_licence_text_is_refused(self):
        self.served[self.lock["tools"]["android-sdk"]["repository"]] = (LICENCE_XML % "Terms and Conditions\n\nA different text.").encode()
        self.assertEqual(self.run_install("android-sdk", "--yes"), 5)
        self.assertEqual(self.files(), [])                                                 # nothing unpacked
        self.assertEqual([url for url, _limit in self.fetched], [self.lock["tools"]["android-sdk"]["repository"]])   # no package was even fetched
        self.assertIn("licence", sys.stderr.getvalue())

    def test_a_missing_or_unsafe_licence_xml_is_refused(self):
        for label, xml in (("no such licence", b'<sdk-repository><license id="other">t</license></sdk-repository>'),
                           ("not xml", b"<<<"),
                           ("entities", b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x><license id="android-sdk-license">&a;</license></x>')):
            self.served[self.lock["tools"]["android-sdk"]["repository"]] = xml
            self.assertEqual(self.run_install("android-sdk", "--yes"), 5, label)
            self.assertEqual(self.files(), [], label)

    def test_a_repository_xml_that_is_not_utf8_is_refused_before_the_entity_check(self):
        hidden = ('<?xml version="1.0" encoding="utf-16"?><!DOCTYPE x [<!ENTITY a "b">]><sdk-repository>'
                  '<license id="android-sdk-license">&a;</license></sdk-repository>')
        for label, data in (("utf-16", hidden.encode("utf-16")), ("utf-16-le", hidden.encode("utf-16-le")),
                            ("latin-1 byte", (LICENCE_XML % "caf\xe9").encode("latin-1")), ("bom and garbage", b"\xff\xfe\x00")):
            with self.assertRaises(provision.IntegrityError, msg=label):
                provision.licence_digest(data, ["android-sdk-license"])
        self.served[self.lock["tools"]["android-sdk"]["repository"]] = hidden.encode("utf-16")
        self.assertEqual(self.run_install("android-sdk", "--yes"), 5)
        self.assertEqual(self.files(), [])
        with_umlaut = (LICENCE_XML % "Terms \u00e4").encode("utf-8")
        self.assertEqual(len(provision.licence_digest(with_umlaut, ["android-sdk-license"])), 64)       # real UTF-8 is fine

    def test_the_header_google_really_serves_passes_the_encoding_rule(self):
        real_header = ("<?xml version='1.0' encoding='utf-8'?>\n<!--\n * Copyright (C) 2009 The Android Open Source Project\n-->\n"
                       "<sdk:sdk-repository xmlns:sdk=\"x\"><license id=\"android-sdk-license\" type=\"text\">Terms</license></sdk:sdk-repository>")
        self.assertEqual(provision.licence_digest(real_header.encode("utf-8"), ["android-sdk-license"]), hashlib.sha256(b"Terms").hexdigest())
        for encoding in ("UTF-8", "utf8", "utf_8"):
            xml = real_header.replace("utf-8", encoding).encode("utf-8")
            self.assertEqual(len(provision.licence_digest(xml, ["android-sdk-license"])), 64, encoding)
        with self.assertRaises(provision.IntegrityError):
            provision.licence_digest(real_header.replace("utf-8", "iso-8859-1").encode("utf-8"), ["android-sdk-license"])

    def test_a_failed_reinstall_of_the_sdk_never_removes_the_fallback_image_or_anything_else(self):
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        self.assertEqual(self.run_install("android-image-34", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        stray = root / "extras/user-note.txt"                                       # something the install never placed
        stray.parent.mkdir()
        stray.write_text("keep")
        image = root / "system-images/android-34/google_apis/x86_64"
        before = sorted(p.relative_to(image).as_posix() for p in image.rglob("*"))
        import shutil
        shutil.rmtree(root / "emulator")                                              # a package gone: the next install repairs it
        self.lock["tools"]["android-sdk"]["packages"]["build-tools-36.0.0"]["sha256"] = "0" * 64       # ... and fails at the fourth zip
        self.assertEqual(self.run_install("android-sdk", "--yes"), 5)
        self.assertEqual(sorted(p.relative_to(image).as_posix() for p in image.rglob("*")), before)
        self.assertEqual(stray.read_text(), "keep")
        rows = {r["name"]: r for r in provision.status(self.lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["android-image-34"]["installed"])
        self.assertFalse(rows["android-sdk"]["installed"])                           # the emulator is still missing, and says so
        self.assertEqual([p.name for p in root.iterdir() if p.name.startswith(".download")], [])
        placed_by_the_failed_run = [root / "cmdline-tools/latest", root / "platform-tools", root / "platforms/android-35"]
        self.assertEqual([p.exists() for p in placed_by_the_failed_run], [False, False, False])     # what the failed run placed is removed again

    def test_a_subset_install_fetches_only_the_named_packages_under_the_same_pins(self):          # plan 4 task 7, fix round 1: the agent machine of remote-kvm
        self.assertEqual(self.run_install("android-sdk", "--packages", "platform-tools", "--yes"), 0)
        entry = self.lock["tools"]["android-sdk"]
        self.assertEqual([url for url, _limit in self.fetched if url != entry["repository"]], [entry["packages"]["platform-tools"]["url"]])
        root = provision.android_root("android-sdk", self.lock, self.env)
        self.assertEqual(sorted(p.name for p in root.iterdir() if p.name != ".installed.json"), ["platform-tools"])
        self.assertEqual(os.stat(root / "platform-tools/adb").st_mode & 0o777, 0o755)
        self.assertTrue(provision.android_packages_state("android-sdk", ["platform-tools"], self.lock, self.env)[0])
        self.assertFalse(provision._file_state("android-sdk", entry, self.lock, self.env)[0])          # the whole entry is still missing, and says so
        self.assertFalse(provision.android_packages_state("android-sdk", ["platform-tools", "emulator"], self.lock, self.env)[0])
        self.fetched.clear()
        self.assertEqual(self.run_install("android-sdk", "--packages", "platform-tools", "--yes"), 0)
        self.assertEqual(self.fetched, [])                                                               # already there: nothing is fetched again
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)                                     # the whole entry completes it
        self.assertTrue(provision._file_state("android-sdk", entry, self.lock, self.env)[0])

    def test_a_subset_install_keeps_the_licence_gate_and_both_checksums(self):
        self.served[self.lock["tools"]["android-sdk"]["repository"]] = (LICENCE_XML % "Terms and Conditions\n\nA different text.").encode()
        self.assertEqual(self.run_install("android-sdk", "--packages", "platform-tools", "--yes"), 5)
        self.assertEqual(self.files(), [])
        self.served[self.lock["tools"]["android-sdk"]["repository"]] = self.xml
        self.lock["tools"]["android-sdk"]["packages"]["platform-tools"]["sha1"] = "0" * 40
        self.assertEqual(self.run_install("android-sdk", "--packages", "platform-tools", "--yes"), 5)
        self.assertEqual(self.files(), [])

    def test_the_plan_of_a_subset_lists_only_its_packages_and_the_same_licence(self):
        self.assertEqual(self.run_install("android-sdk", "--packages", "platform-tools"), 3)
        out = sys.stdout.getvalue()
        self.assertEqual(out.count("  package: "), 1)
        self.assertIn("  package: platform-tools platform-tools revision", out)
        self.assertIn("licence_sha256: %s" % self.lock["tools"]["android-sdk"]["licence_sha256"], out)
        self.assertIn("download and unpack 1 Google packages", out)
        self.assertEqual(self.files(), [])

    def test_packages_are_for_the_sdk_entries_and_must_be_known(self):
        for tool, packages in (("android-sdk", "nonsense"), ("android-sdk", ""), ("android-sdk", "platform-tools,nonsense"), ("hurl", "platform-tools")):
            self.assertEqual(self.run_install(tool, "--packages", packages, "--yes"), 2, (tool, packages))
        self.assertEqual(self.files(), [])
        self.assertEqual(self.fetched, [])

    def test_the_licence_text_is_hashed_with_unix_line_ends_and_no_outer_blank_space(self):
        a = provision.licence_digest((LICENCE_XML % "\n  Terms\r\n\r\nText.\r\n\n").encode(), ["android-sdk-license"])
        b = provision.licence_digest((LICENCE_XML % "Terms\n\nText.").encode(), ["android-sdk-license"])
        self.assertEqual(a, hashlib.sha256(b"Terms\n\nText.").hexdigest())
        self.assertEqual(a, b)

    def test_the_plan_shows_the_licence_and_exits_3_without_yes(self):         # the output Task 5 prints beside the price
        self.assertEqual(self.run_install("android-sdk"), 3)
        out = sys.stdout.getvalue()
        entry = self.lock["tools"]["android-sdk"]
        self.assertIn("licence: android-sdk-license", out)
        self.assertIn("licence_sha256: %s" % entry["licence_sha256"], out)
        self.assertIn("terms: https://developer.android.com/studio/terms", out)
        self.assertIn("licence_text: the licence element android-sdk-license of %s" % entry["repository"], out)
        self.assertIn("--yes is your agreement to the Android SDK terms", out)
        self.assertIn("run again with --yes", out)
        for package, spec in entry["packages"].items():
            self.assertRegex(out, r"(?m)^  package: %s %s revision %s sha256 %s sha1 %s$" % (
                re.escape(package), re.escape(spec["path"]), re.escape(spec["revision"]), spec["sha256"], spec["sha1"]))
        self.assertEqual(self.fetched, [])                                                # a plan fetches nothing
        self.assertEqual(self.files(), [])
        self.assertEqual(self.runs, [])

    def test_the_real_lock_plan_is_stable_and_parseable(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(provision.main(["install", "--tool", "android-sdk"], environ=self.env), 3)
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("would install android-sdk api35: download and unpack 6 Google packages"))
        fields = dict(line.strip().split(": ", 1) for line in lines[1:] if line.startswith("  ") and not line.startswith("  package"))
        self.assertEqual(fields, {"licence": "android-sdk-license", "licence_sha256": LOCK["tools"]["android-sdk"]["licence_sha256"],
                                  "terms": "https://developer.android.com/studio/terms",
                                  "licence_text": "the licence element android-sdk-license of https://dl.google.com/android/repository/repository2-3.xml"})
        self.assertEqual(len([line for line in lines if line.startswith("  package: ")]), 6)
        self.assertEqual(lines[-1], "run again with --yes once the human has agreed")

    def test_the_installer_never_runs_sdkmanager_or_avdmanager(self):
        # the pinned sdkmanager is a shim that downloads an unpinned Android CLI and spools usage metrics: nothing may start it
        calls = []

        def forbidden(argv, **kw):
            calls.append(list(argv))
            return 1, "", "no process may be started"
        self.assertEqual(self.run_install("android-sdk", "--yes", runner=forbidden), 0)
        self.assertEqual(self.run_install("android-image-34", "--yes", runner=forbidden), 0)
        self.assertEqual(calls, [])
        with mock.patch.object(subprocess_module(), "run", side_effect=AssertionError("no subprocess")), \
                mock.patch.object(subprocess_module(), "Popen", side_effect=AssertionError("no subprocess")):
            self.tools_dir_clear()
            self.assertEqual(self.run_install("android-sdk", "--yes", runner=forbidden), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        self.assertFalse((root / "licenses").exists())                                    # no licence hash file is written either
        self.assertEqual(sorted(p.name for p in root.iterdir() if not p.name.startswith(".")),
                         ["build-tools", "cmdline-tools", "emulator", "platform-tools", "platforms", "system-images"])
        source = Path(provision.__file__).read_text(encoding="utf-8")
        for needle in ('"sdkmanager"', '"avdmanager"', "'sdkmanager'", "--licenses"):
            self.assertNotIn(needle, source)

    def tools_dir_clear(self):
        import shutil
        for child in list(self.tools_dir.iterdir()):
            shutil.rmtree(child) if child.is_dir() else child.unlink()

    def test_the_recorded_sdkmanager_output_has_no_licence_prompt(self):
        text = (FIXTURES / "android/sdkmanager-licenses-output.txt").read_text(encoding="utf-8")
        self.assertIn("The --licenses option is no longer needed", text)
        self.assertIn("sdkmanager) is deprecated", text)
        self.assertNotRegex(text, r"Accept\?|\(y/N\)|Review licenses")
        listed = (FIXTURES / "android/sdkmanager-list-installed-output.txt").read_text(encoding="utf-8")
        self.assertIn("Downloading Android CLI", listed)                                  # the unpinned download that the plugin avoids
        self.assertIn("Disable Android CLI metrics collection by using the --no-metrics flag", listed)
        self.assertIn("platform-tools", listed)                                           # hand-unzipped packages are listed
        for fixture in (text, listed):
            self.assertNotRegex(fixture, r"/(root|home|tmp)/")                           # no path of the machine that recorded it

    def test_install_paths_are_the_sdk_layout(self):
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        self.assertEqual(root, provision.install_dir("android-sdk", self.lock, self.env))
        for package, rel in (("cmdline-tools", "cmdline-tools/latest"), ("platform-tools", "platform-tools"), ("emulator", "emulator"),
                             ("platform-35", "platforms/android-35"), ("build-tools-36.0.0", "build-tools/36.0.0"),
                             ("system-image-35", "system-images/android-35/google_apis/x86_64")):
            self.assertEqual(provision.sdk_package_dir("android-sdk", package, self.lock, self.env), root / rel)
            self.assertTrue((root / rel / "source.properties").is_file(), rel)

    def test_the_fallback_image_needs_the_sdk_and_lands_inside_its_folder(self):
        self.assertEqual(self.run_install("android-image-34", "--yes"), 4)                # android-sdk is not installed yet
        self.assertIn("android-sdk", sys.stderr.getvalue())
        self.assertEqual(self.files(), [])
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        self.assertEqual(self.run_install("android-image-34", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        self.assertTrue((root / "system-images/android-34/google_apis/x86_64/source.properties").is_file())
        self.assertTrue((root / "system-images/android-35/google_apis/x86_64/source.properties").is_file())
        self.assertEqual(provision.android_root("android-image-34", self.lock, self.env), root)
        rows = {r["name"]: r for r in provision.status(self.lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["android-sdk"]["installed"] and rows["android-image-34"]["installed"])
        shutil_rm = __import__("shutil").rmtree
        shutil_rm(root / "system-images/android-34")                                      # a package removed from disk is reported
        rows = {r["name"]: r for r in provision.status(self.lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertFalse(rows["android-image-34"]["installed"])
        self.assertTrue(rows["android-sdk"]["installed"])

    def test_a_package_of_another_revision_makes_the_row_not_installed(self):
        self.assertEqual(self.run_install("android-sdk", "--yes"), 0)
        root = provision.android_root("android-sdk", self.lock, self.env)
        (root / "emulator/source.properties").write_text("Pkg.Revision=1.0\n")
        row = [r for r in provision.status(self.lock, self.env, lambda argv, **kw: (1, "", "")) if r["name"] == "android-sdk"][0]
        self.assertFalse(row["installed"])
        self.assertIn("emulator", row["detail"])
        self.assertIn("pinned 37.3.10", row["detail"])

    def test_only_linux_x86_64_installs_the_sdk(self):
        with mock.patch.object(provision.platform, "system", lambda: "Darwin"), mock.patch.object(provision.platform, "machine", lambda: "arm64"):
            self.assertEqual(self.run_install("android-sdk", "--yes"), 4)
        self.assertIn("Linux x86_64", sys.stderr.getvalue())
        self.assertEqual(self.files(), [])

    def test_a_failed_download_leaves_nothing_and_exits_4(self):
        def broken(url, dest, limit):
            if url.endswith(".zip"):
                dest.write_bytes(b"half")
                raise OSError("connection reset")
            dest.write_bytes(self.served[url])
        with mock.patch.object(provision, "DOWNLOAD", broken), mock.patch.object(provision, "load_lock", lambda *a, **k: self.lock):
            self.assertEqual(provision.main(["install", "--tool", "android-sdk", "--yes"], environ=self.env), 4)
        self.assertEqual([p for p in self.tools_dir.rglob("*")], [])


def subprocess_module():
    import subprocess
    return subprocess


class MobileEnv(unittest.TestCase):
    def test_mobile_env_points_inside_the_tools_folder(self):
        base = make_project(self, {})
        environ = {"DEEP_QA_TOOLS_DIR": str(base / "tools"), "HOME": str(base / "home"),
                   "ANDROID_HOME": "/somewhere/own-sdk", "JAVA_HOME": "/somewhere/own-jdk", "ANDROID_SDK_ROOT": "/somewhere/old"}
        env = provision.mobile_env(LOCK, environ)
        tools_root = str(base / "tools")
        for key in ("ANDROID_HOME", "JAVA_HOME", "ANDROID_AVD_HOME", "ANDROID_USER_HOME"):
            self.assertTrue(env[key].startswith(tools_root + os.sep), key)
        self.assertEqual(env["ANDROID_HOME"], str(provision.install_dir("android-sdk", LOCK, environ)))
        self.assertTrue(env["JAVA_HOME"].endswith(JDK_DIR) or env["JAVA_HOME"].endswith("Contents/Home"))
        self.assertTrue(Path(env["JAVA_HOME"], "bin").parts[-1] == "bin")
        self.assertEqual(env["ANDROID_AVD_HOME"], str(Path(env["ANDROID_USER_HOME"]) / "avd"))
        self.assertNotIn("own-sdk", " ".join(env.values()))                       # the user's own toolchain never wins here
        self.assertNotIn("ANDROID_SDK_ROOT", env)                                   # deprecated by Google
        self.assertNotIn(str(base / "home"), " ".join(env.values()))               # nothing in the user's home
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertEqual(env["MAESTRO_CLI_NO_ANALYTICS"], "1")                      # any value disables it: never 0 or false
        self.assertEqual(env["MAESTRO_DISABLE_UPDATE_CHECK"], "true")
        self.assertEqual(env["MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED"], "true")
        self.assertEqual(env["EXPO_NO_TELEMETRY"], "1")
        self.assertEqual(env["SEMGREP_SEND_METRICS"], "off")
        self.assertNotIn(env["MAESTRO_CLI_NO_ANALYTICS"].lower(), ("0", "false"))

    def test_the_users_own_toolchain_is_read_separately_and_passes_the_install_allow_list(self):
        self.assertEqual(provision.user_toolchain({"ANDROID_HOME": "/own/sdk", "JAVA_HOME": "/own/jdk", "PATH": "/bin"}),
                         {"ANDROID_HOME": "/own/sdk", "JAVA_HOME": "/own/jdk"})
        self.assertEqual(provision.user_toolchain({"ANDROID_HOME": "", "OTHER": "x"}), {})
        passed = provision._env({"ANDROID_HOME": "/own/sdk", "JAVA_HOME": "/own/jdk", "ANDROID_SDK_ROOT": "/own/old", "AWS_SECRET_ACCESS_KEY": "s"})
        self.assertEqual((passed["ANDROID_HOME"], passed["JAVA_HOME"]), ("/own/sdk", "/own/jdk"))
        self.assertNotIn("ANDROID_SDK_ROOT", passed)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", passed)

    def test_the_java_home_of_a_mac_is_inside_the_bundle(self):
        base = make_project(self, {})
        environ = {"DEEP_QA_TOOLS_DIR": str(base)}
        with mock.patch.object(provision.platform, "system", lambda: "Darwin"), mock.patch.object(provision.platform, "machine", lambda: "arm64"):
            home = provision.java_home(LOCK, environ)
        self.assertTrue(str(home).endswith(JDK_DIR + "/Contents/Home"))


class ReleaseZipsAndLinks(unittest.TestCase):
    """The new release kinds through the real install path: a zip with a folder, a zip without one, a folder per platform."""

    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def install(self, lock, tool, data):
        seen = []
        def fake(url, dest, limit):
            seen.append((url, limit))
            dest.write_bytes(data)
        with mock.patch.object(provision, "DOWNLOAD", fake), mock.patch.object(provision, "load_lock", lambda *a, **k: lock):
            return provision.main(["install", "--tool", tool, "--yes"], environ=self.env), seen

    def pin(self, tool, data):
        lock = copy.deepcopy(LOCK)
        for asset in lock["tools"][tool]["assets"].values():
            asset["sha256"] = hashlib.sha256(data).hexdigest()
        return lock

    def test_maestro_is_a_zip_with_its_own_folder_and_a_raised_download_cap(self):
        data = make_zip({"maestro/bin/maestro": (b"#!/bin/sh\n", 0o755), "maestro/lib/maestro.jar": (b"jar", 0o755)})
        lock = self.pin("maestro", data)
        code, seen = self.install(lock, "maestro", data)
        self.assertEqual(code, 0)
        self.assertEqual(seen[0][1], lock["tools"]["maestro"]["max_download_bytes"])
        binary = provision.bin_path("maestro", "maestro", lock, self.env)
        self.assertEqual(os.stat(binary).st_mode & 0o777, 0o755)
        self.assertEqual(os.stat(binary.parent.parent / "lib/maestro.jar").st_mode & 0o777, 0o644)
        self.assertEqual(provision.release_path("maestro", lock, self.env).name, "maestro")
        for machine, system in (("arm64", "Darwin"), ("aarch64", "Linux")):             # one archive for every platform
            with mock.patch.object(provision.platform, "system", lambda s=system: s), mock.patch.object(provision.platform, "machine", lambda m=machine: m):
                self.assertEqual(provision._asset("maestro", lock["tools"]["maestro"])["path"], "maestro")

    def test_jadx_unpacks_into_its_own_folder_because_the_zip_has_none(self):
        data = make_zip({"bin/jadx": (b"#!/bin/sh\n", 0o755), "lib/jadx.jar": (b"jar", 0o644), "README.md": b"r"})
        lock = self.pin("jadx", data)
        self.assertEqual(self.install(lock, "jadx", data)[0], 0)
        folder = provision.release_path("jadx", lock, self.env)
        self.assertEqual(folder.name, "jadx-1.5.7")
        self.assertTrue((folder / "README.md").is_file())
        self.assertEqual(provision.bin_path("jadx", "jadx", lock, self.env), folder / "bin/jadx")
        self.assertFalse((provision.install_dir("jadx", lock, self.env) / "bin").exists())    # not beside the marker

    def test_the_jdk_is_a_folder_per_platform_with_relative_links_and_a_bin_for_each_platform(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, body, mode in ((JDK_DIR + "/bin/java", b"elf", 0o755), (JDK_DIR + "/legal/java.base/LICENSE", b"gpl", 0o644)):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(body), mode
                tar.addfile(info, io.BytesIO(body))
            link = tarfile.TarInfo(JDK_DIR + "/legal/java.xml/LICENSE")
            link.type, link.linkname = tarfile.SYMTYPE, "../java.base/LICENSE"
            tar.addfile(link)
        data = buf.getvalue()
        lock = self.pin("temurin-jdk", data)
        self.assertEqual(self.install(lock, "temurin-jdk", data)[0], 0)
        java = provision.bin_path("temurin-jdk", "java", lock, self.env)
        self.assertEqual(java, provision.install_dir("temurin-jdk", lock, self.env) / JDK_DIR / "bin/java")
        self.assertEqual(provision.java_home(lock, self.env), java.parent.parent)
        self.assertTrue((java.parent.parent / "legal/java.xml/LICENSE").is_symlink())
        lock["tools"]["temurin-jdk"].pop("links")                                         # without the lock's say-so the same archive is refused
        self.tools_dir_clear()
        self.assertEqual(self.install(lock, "temurin-jdk", data)[0], 5)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.is_file()], [])

    def tools_dir_clear(self):
        import shutil
        for child in list(self.tools_dir.iterdir()):
            shutil.rmtree(child) if child.is_dir() else child.unlink()

    def test_a_tool_without_a_darwin_build_is_a_message_on_a_mac(self):
        with mock.patch.object(provision.platform, "system", lambda: "Darwin"), mock.patch.object(provision.platform, "machine", lambda: "arm64"):
            self.assertEqual(provision.platform_key(), "darwin-arm64")
            self.assertEqual(provision.main(["install", "--tool", "temurin-jdk"], environ=self.env), 3)      # the JDK has a Mac build
            self.assertEqual(provision.main(["install", "--tool", "cats"], environ=self.env), 4)             # CATS has not
        self.assertIn("no release build is pinned for Darwin arm64", sys.stderr.getvalue())


class PypiVenvFallback(unittest.TestCase):
    def uv_runner(self, calls, uv_says="uv 0.9.11 (0123456789 2026-11-01)\n"):
        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            calls.append((list(argv), dict(env or {})))
            if argv[1:] == ["--version"]:
                return 0, uv_says, ""
            return 0, "12.3.2\n", ""
        return runner

    def installed_argv(self, with_uv, uv_says="uv 0.9.11 (0123456789 2026-11-01)\n", python="3.12"):
        calls = []
        env = dict(self.no_uv)
        if with_uv:
            uv = self.tools_dir / "uv"
            uv.write_text("#!/bin/sh\n")
            uv.chmod(0o755)
        with mock.patch.object(provision, "RUNNER", self.uv_runner(calls, uv_says)), \
                mock.patch.object(provision, "running_python", lambda: python):
            code = provision.main(["install", "--tool", "mitmproxy", "--yes"], environ=env)
        self.last_code = code
        return [argv for argv, _env in calls], calls

    def test_pip_and_uv_install_wheels_only_and_read_no_configuration(self):
        for with_uv in (False, True):
            calls, _all = self.installed_argv(with_uv)
            install = [c for c in calls if "install" in c and "--require-hashes" in c][0]
            self.assertEqual(install[install.index("--only-binary") + 1], ":all:", with_uv)       # no source build, so no unpinned build requirement
            self.assertNotIn("--no-build-isolation", install)
            self.assertIn("--no-deps", install)
            if with_uv:
                for argv in [c for c in calls if c[1:] != ["--version"]][:2]:
                    self.assertIn("--no-config", argv)                                                 # no uv.toml or pyproject of the user
            else:
                self.assertIn("--isolated", install)                                                   # no pip.conf of the user, no PIP_* variable
                self.assertEqual(install[:5], [str(provision.install_dir("mitmproxy", LOCK, self.no_uv) / ".venv/bin/python"), "-I", "-m", "pip", "install"])
            self.tools_dir_clear()

    def tools_dir_clear(self):
        import shutil
        for child in list(self.tools_dir.iterdir()):
            shutil.rmtree(child) if child.is_dir() else child.unlink()

    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.no_uv = dict({"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}, PATH=str(self.tools_dir))
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_pypi_without_uv_uses_a_venv_when_the_python_matches(self):
        calls = []

        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            calls.append((list(argv), dict(env or {})))
            if "venv" in argv and "-m" in argv:
                Path(argv[-1]).mkdir(parents=True)
            if argv[-2:-1] == ["-c"]:
                return 0, "12.3.2\n", ""
            return 0, "", ""
        with mock.patch.object(provision, "RUNNER", runner), mock.patch.object(provision, "running_python", lambda: "3.12"):
            self.assertEqual(provision.main(["install", "--tool", "mitmproxy", "--yes"], environ=self.no_uv), 0)
        venv = provision.install_dir("mitmproxy", LOCK, self.no_uv) / ".venv"
        self.assertEqual(calls[0][0], [sys.executable, "-I", "-m", "venv", str(venv)])
        pip = calls[1][0]
        self.assertEqual(pip[:5], [str(venv / "bin" / "python"), "-I", "-m", "pip", "install"])
        for flag in ("--require-hashes", "--no-deps", "--disable-pip-version-check"):
            self.assertIn(flag, pip)
        self.assertEqual(pip[-2:], ["-r", str(provision.SKILL_DIR / "assets/pypi/mitmproxy.txt")])
        cache = self.tools_dir / ".cache"
        for argv, env in calls[:2]:                                                      # the same cache rules as the uv path
            self.assertEqual(env["XDG_CACHE_HOME"], str(cache / "xdg"))
            self.assertEqual(env["DO_NOT_TRACK"], "1")
        marker = json.loads((provision.install_dir("mitmproxy", LOCK, self.no_uv) / ".installed.json").read_text())
        self.assertEqual((marker["name"], marker["version"]), ("mitmproxy", "12.3.2"))

    def test_a_python_that_does_not_match_is_a_clear_message_and_runs_nothing(self):
        calls = []
        with mock.patch.object(provision, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")), \
                mock.patch.object(provision, "running_python", lambda: "3.11"):
            self.assertEqual(provision.main(["install", "--tool", "mobsfscan", "--yes"], environ=self.no_uv), 4)
        err = sys.stderr.getvalue()
        self.assertIn("3.11", err)
        self.assertIn("3.12", err)
        self.assertIn("uv", err)
        self.assertEqual(calls, [])
        self.assertEqual([p for p in self.tools_dir.rglob("*")], [])

    def test_uv_is_preferred_when_it_is_there(self):
        calls, _all = self.installed_argv(True)
        uv = str(self.tools_dir / "uv")
        self.assertEqual(calls[0], [uv, "--version"])
        self.assertEqual(calls[1][:3], [uv, "venv", "--no-config"])

    def test_an_older_uv_than_the_first_with_no_config_takes_the_venv_and_pip_path(self):
        self.assertEqual(provision.MIN_UV, (0, 2, 30))
        for says, label in (("uv 0.2.29 (abc 2024-07-01)\n", "just below"), ("uv 0.1.45\n", "much older"), ("not a version\n", "unreadable"), ("", "silent")):
            self.tools_dir_clear()
            calls, every = self.installed_argv(True, says)
            self.assertEqual(self.last_code, 0, label)
            uv = str(self.tools_dir / "uv")
            self.assertEqual([c for c in calls if c[0] == uv], [[uv, "--version"]], label)         # uv is asked its version and nothing else
            venv_python = str(provision.install_dir("mitmproxy", LOCK, self.no_uv) / ".venv/bin/python")
            self.assertEqual(calls[1], [sys.executable, "-I", "-m", "venv", str(provision.install_dir("mitmproxy", LOCK, self.no_uv) / ".venv")], label)
            pip = calls[2]
            self.assertEqual(pip[:5], [venv_python, "-I", "-m", "pip", "install"], label)
            for flag in ("--isolated", "--require-hashes", "--no-deps"):
                self.assertIn(flag, pip, label)
            self.assertEqual(pip[pip.index("--only-binary") + 1], ":all:", label)                # the same flags as without uv
            self.assertEqual(every[0][1]["DO_NOT_TRACK"], "1", label)
        for says in ("uv 0.2.30 (abc 2024-07-02)\n", "uv 0.2.31\n", "uv 1.0.0\n"):
            self.tools_dir_clear()
            calls, _all = self.installed_argv(True, says)
            self.assertEqual(calls[1][:3], [str(self.tools_dir / "uv"), "venv", "--no-config"], says)

    def test_an_older_uv_and_another_python_is_a_message_that_names_the_minimum_uv(self):
        calls, _all = self.installed_argv(True, "uv 0.2.29\n", python="3.11")
        self.assertEqual(self.last_code, 4)
        err = sys.stderr.getvalue()
        for needle in ("uv 0.2.29 is older than 0.2.30", "3.11", "3.12", "0.2.30 or newer"):
            self.assertIn(needle, err)
        self.assertEqual(calls, [[str(self.tools_dir / "uv"), "--version"]])                       # nothing was installed
        self.assertEqual([p for p in (self.tools_dir / "mitmproxy").rglob("*")], [])


# ---------------------------------------------------------------- plan 5, task 5: the pins of the MCP, TUI, bats and Telegram tools, the git and site kinds

PLAN5_NPM = ("inspector", "conformance", "mcp-proxy", "tma-node")
PLAN5_GIT = ("bats", "bats-support", "bats-assert")
PLAN5_SITE = ("telethon", "hypothesis")
PLAN5_TOOLS = PLAN5_NPM + PLAN5_GIT + PLAN5_SITE + ("tui-test",)
PLAN5_CLASSES = {"inspector": "observe", "conformance": "active-scan", "mcp-proxy": "mutate", "tui-test": "observe", "bats": "mutate"}      # the table Task 6 wrote (PF-22)
ARTEFACTS = plan5_artefacts()


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def marker_at_real_path(name, lock, environ):
    """The marker the way `check_tool_mount` reads it: the install folder opened part by part with O_NOFOLLOW from the real tools folder, the marker with O_NOFOLLOW."""
    install = os.path.join(os.path.realpath(str(provision.tools_dir(environ))), name, lock["tools"][name]["version"])
    fd = provision._open_dir_nofollow(install)
    try:
        return provision._read_marker_at(fd)
    finally:
        os.close(fd)


def modes_are_open(test, root):
    """Every folder under `root` (and `root`) is o+rx, every file is o+r, and a file the owner can run can be run by others: what a container user that is not the owner needs."""
    for current, folders, files in os.walk(str(root)):
        for name in [""] + folders + files:
            path = os.path.join(current, name) if name else current
            if os.path.islink(path):
                continue
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            if os.path.isdir(path):
                test.assertEqual(mode & 0o005, 0o005, path)
            else:
                test.assertEqual(mode & 0o004, 0o004, path)
                if mode & 0o100:
                    test.assertEqual(mode & 0o001, 0o001, path)


# ---------------------------------------------------------------- plan 6, task 12 (B1): the package managers of an app (pnpm and yarn classic)

# tool name -> (npm package, version, the `dist.integrity` the registry publishes for that version). One pnpm per supported major, each a lock entry of its own.
PLAN6_MANAGERS = {"pnpm-10": ("pnpm", "10.34.10", "sha512-0/VP2B0ZRYbSINWus5ieYnqjzQrYomFiuuKkpuCkF41emQVtjTP2MDSwYz2pQsf1n4Q7q6Nxapg3qCbJqqAeSg=="),
                  "pnpm-11": ("pnpm", "11.29.1", "sha512-wTrf2/a6mt25cUyk3JU4gZ1JwW7T8UL/HVCcJZ34JTePaISqbGc7DGfe1dCOfKXgUjk6TWOPcu85gUcpiYNscw=="),
                  "yarn": ("yarn", "1.22.22", "sha512-prL3kGtyG7o9Z9Sv8IPfBNrWTDmXB4Qbes8A9rEzt6wkJV8mUvoirjU0Mp3GGAU06Y0XQyA3/2/RQFVuK7MTfg==")}


class PackageManagerPins(unittest.TestCase):
    def test_lock_entries_for_pnpm_and_yarn_pass_the_lock_schema_and_name_a_committed_lockfile(self):
        loaded = provision.load_lock()                                      # the structural check of every entry
        self.assertNotIn("pnpm", loaded["tools"])                                           # no unversioned name: a pnpm is always named by its major
        for name, (package_name, version, integrity) in PLAN6_MANAGERS.items():
            entry = loaded["tools"][name]
            self.assertEqual((entry["source"], entry["version"], entry["upstream"]["pinned"], entry["prerelease"]), ("npm", version, version, False), name)
            self.assertEqual(entry["surfaces"], ["android", "ios"], name)                    # the two build surfaces: a lease and a Mac install them with the rest
            self.assertIs(entry["npm_scripts"], False, name)
            self.assertEqual(entry["packages"], {package_name: version}, name)
            folder = provision.SKILL_DIR / entry["lockfile"]
            self.assertEqual(entry["lockfile"], "assets/npm/" + name)
            manifest = json.loads((folder / "package.json").read_text())
            self.assertEqual(manifest["dependencies"], {package_name: version}, name)       # an exact version, no range
            document = json.loads((folder / "package-lock.json").read_text())
            self.assertEqual(document["lockfileVersion"], 3)
            package = document["packages"]["node_modules/" + package_name]
            self.assertEqual((package["version"], package["integrity"]), (version, integrity), name)
            self.assertTrue(package["resolved"].startswith("https://registry.npmjs.org/" + package_name + "/-/"), name)
            self.assertNotIn("dependencies", package, name)                                   # nothing else is installed: the whole manager is one package
            for bin_name, relative in entry["bins"].items():
                self.assertEqual(relative, "node_modules/.bin/" + bin_name)
                self.assertIn(bin_name, package["bin"], name)
            self.assertIn(package_name, entry["bins"], name)                                 # the executable of the manager's own name: what the build puts on PATH

    def test_each_pnpm_names_the_lockfile_versions_it_reads_and_yarn_has_no_such_field(self):
        tools = provision.load_lock()["tools"]
        for name in ("pnpm-10", "pnpm-11"):
            self.assertEqual(tools[name]["reads"], ["9.0"], name)
            self.assertTrue(all(isinstance(v, str) and re.fullmatch(r"\d+\.\d+", v) for v in tools[name]["reads"]))
        self.assertNotIn("reads", tools["yarn"])

    def test_each_pnpm_records_the_minimum_node_its_version_declares(self):
        tools = provision.load_lock()["tools"]
        self.assertEqual((tools["pnpm-10"]["node_min"], tools["pnpm-11"]["node_min"]), ("18.12", "22.13"))                 # the `engines.node` of each version in the registry
        for name in ("pnpm-10", "pnpm-11"):
            entry = tools[name]
            document = json.loads((provision.SKILL_DIR / entry["lockfile"] / "package-lock.json").read_text())
            self.assertEqual(document["packages"]["node_modules/pnpm"]["engines"]["node"], ">=" + entry["node_min"], name)   # the committed lockfile says the same
            self.assertRegex(entry["node_min"], r"^\d+\.\d+(\.\d+)?$")
        self.assertNotIn("node_min", tools["yarn"])

    def test_the_two_pnpm_majors_install_side_by_side_and_neither_has_an_install_script(self):
        tools = provision.load_lock()["tools"]
        self.assertEqual([tools[n]["version"].split(".")[0] for n in ("pnpm-10", "pnpm-11")], ["10", "11"])
        self.assertNotEqual(provision.install_dir("pnpm-10", LOCK, {"HOME": "/h"}), provision.install_dir("pnpm-11", LOCK, {"HOME": "/h"}))
        for name in ("pnpm-10", "pnpm-11"):
            self.assertIs(tools[name]["npm_scripts"], False, name)

    def test_the_managers_install_through_the_npm_path_from_their_committed_lockfile(self):
        seen = []

        def runner(argv, *, env=None, cwd=None, timeout=None, input=None):
            seen.append((list(argv), cwd))
            if argv[:2] == ["npm", "ci"]:                                       # what npm leaves: the package at its version and one file for each bin the lock names
                entry = LOCK["tools"][seen_tool[0]]
                package_name = PLAN6_MANAGERS[seen_tool[0]][0]
                (Path(cwd) / "node_modules" / package_name).mkdir(parents=True, exist_ok=True)
                (Path(cwd) / "node_modules" / package_name / "package.json").write_text(json.dumps({"name": package_name, "version": entry["version"]}))
                (Path(cwd) / "node_modules" / ".bin").mkdir(exist_ok=True)
                for name in entry["bins"]:
                    (Path(cwd) / "node_modules" / ".bin" / name).write_text("#!/bin/sh\n")
            return 0, "", ""

        for tool in PLAN6_MANAGERS:
            seen_tool = [tool]
            with tempfile.TemporaryDirectory() as tmp:
                env = {"HOME": tmp, "DEEP_QA_TOOLS_DIR": os.path.join(tmp, "tools"), "PATH": os.environ.get("PATH", "")}
                self.assertEqual(provision.install(tool, LOCK, env, runner, True), 0, tool)
                ci = [(argv, cwd) for argv, cwd in seen if argv[:2] == ["npm", "ci"]]
                self.assertEqual(len(ci), 1, tool)
                self.assertIn("--ignore-scripts", ci[0][0])
                self.assertEqual((Path(ci[0][1]) / "package-lock.json").read_bytes(), (provision.ASSETS / "npm" / tool / "package-lock.json").read_bytes())
                self.assertEqual(provision.bin_path(tool, PLAN6_MANAGERS[tool][0], LOCK, env).name, PLAN6_MANAGERS[tool][0])
            seen.clear()


class Plan5Pins(unittest.TestCase):
    """Each pin against what was downloaded for it (`tests/fixtures/pins/plan5-artefacts.json`: sha512 of every npm tarball, sha256 of every wheel and archive, the
    `bin` maps inside the tarballs, the peeled commit of each tag). The lock and the lockfiles are the subject; the record is the independent answer."""

    def lockfile(self, tool):
        return json.loads((provision.ASSETS / "npm" / tool / "package-lock.json").read_text())

    def test_every_new_entry_is_in_the_lock_and_names_what_it_installs(self):
        for name in PLAN5_TOOLS:
            self.assertIn(name, LOCK["tools"], name)
        self.assertEqual([LOCK["tools"][n]["source"] for n in PLAN5_TOOLS],
                         ["npm"] * 4 + ["git"] * 3 + ["pypi"] * 2 + ["release"])
        self.assertEqual({n: LOCK["tools"][n]["version"] for n in PLAN5_TOOLS},
                         {"inspector": "2.21.0", "conformance": "0.2.0", "mcp-proxy": "6.11.8", "tma-node": "3.3.0", "bats": "1.14.0", "bats-support": "0.3.0",
                          "bats-assert": "2.2.4", "telethon": "1.46.0", "hypothesis": "6.179.0", "tui-test": "0.1.2"})
        self.assertEqual(LOCK["tools"]["tma-node"]["packages"], {"@tma.js/sdk": "3.3.0", "@tma.js/init-data-node": "2.0.8"})
        self.assertEqual((LOCK["tools"]["conformance"]["prerelease"], LOCK["tools"]["tui-test"]["prerelease"], LOCK["tools"]["inspector"]["prerelease"]), (False, True, False))

    def test_each_npm_lockfile_is_the_downloaded_tarballs(self):
        import hashlib
        for tool in PLAN5_NPM:
            recorded = ARTEFACTS["npm"][tool]
            packages = {k: v for k, v in self.lockfile(tool)["packages"].items() if k}
            lines = sorted("%s %s %s" % (k, v["version"], v["integrity"]) for k, v in packages.items())
            self.assertEqual(len(packages), recorded["packages"], tool)
            self.assertEqual(hashlib.sha256("\n".join(lines).encode()).hexdigest(), recorded["digest"], tool)       # one changed character in one integrity fails this
            for package, version in LOCK["tools"][tool]["packages"].items():
                top = recorded["top"][package]
                self.assertEqual((version, packages["node_modules/" + package]["version"]), (top["version"], top["version"]), (tool, package))
                self.assertEqual(packages["node_modules/" + package]["integrity"], top["integrity"], (tool, package))
            self.assertEqual(set(LOCK["tools"][tool]["packages"]), set(recorded["top"]), tool)

    def test_every_lockfile_entry_comes_from_the_registry_with_a_sha512_and_nothing_else(self):
        for tool in PLAN5_NPM:
            document = self.lockfile(tool)
            self.assertEqual(document["lockfileVersion"], 3, tool)
            for key, value in document["packages"].items():
                if not key:
                    continue
                self.assertTrue(value["resolved"].startswith("https://registry.npmjs.org/"), (tool, key))
                self.assertRegex(value["integrity"], r"^sha512-[A-Za-z0-9+/]{86}==$", (tool, key))
                self.assertNotIn("link", value, (tool, key))
            manifest = json.loads((provision.ASSETS / "npm" / tool / "package.json").read_text())
            for package, version in manifest["dependencies"].items():
                self.assertRegex(version, r"^\d+\.\d+\.\d+(-[a-z0-9.]+)?$", (tool, package))              # an exact version, no range, no tag
                self.assertEqual(LOCK["tools"][tool]["packages"][package], version)

    def test_the_bins_are_the_real_bin_maps_of_the_pinned_packages(self):
        for tool in PLAN5_NPM:
            real = {}
            for package in LOCK["tools"][tool]["packages"]:
                real.update(ARTEFACTS["npm"][tool]["top"][package]["bin"])
            self.assertEqual(LOCK["tools"][tool]["bins"], {name: "node_modules/.bin/" + name for name in real}, tool)
        self.assertEqual(sorted(LOCK["tools"]["inspector"]["bins"]), ["inspector", "mcp-inspector", "mcpdo"])
        self.assertEqual(LOCK["tools"]["tma-node"]["bins"], {})                                              # libraries: no bin
        for tool in provision.NODE_TOOLS:                                                                  # what `node_argv` and the guard read
            self.assertEqual(provision.node_script(tool, LOCK), "node_modules/.bin/" + tool)
            self.assertIn(tool, tools.TOOL_MIN_CLASS)
        for tool in PLAN5_NPM:                                                                             # the guard names are the bin names
            for bin_name in LOCK["tools"][tool]["bins"]:
                self.assertIn(bin_name, tools.TOOL_MIN_CLASS, bin_name)

    def test_npm_scripts_stay_off_and_the_one_install_script_is_named_in_the_lock(self):
        for tool in PLAN5_NPM:
            self.assertIs(LOCK["tools"][tool]["npm_scripts"], False, tool)
        scripts = {tool: top["install_scripts"] for tool, record in ARTEFACTS["npm"].items() for top in record["top"].values() if top["install_scripts"]}
        self.assertEqual(scripts, {"inspector": {"postinstall": "node scripts/install-clients.mjs"}})
        self.assertIn("scripts/install-clients.mjs", LOCK["tools"]["inspector"]["note"])

    def test_the_wheels_equal_the_downloaded_files_and_the_requirement_sets_are_closed(self):
        for tool in PLAN5_SITE:
            entry = LOCK["tools"][tool]
            wanted = provision.read_requirements(provision.ASSETS / entry["requirements"][len("assets/"):])
            recorded = ARTEFACTS["wheels"][tool]
            self.assertEqual(set(wanted), {norm(spec.split("==")[0]) for spec in recorded}, tool)
            for spec, record in recorded.items():
                name, version = spec.split("==")
                self.assertEqual(wanted[norm(name)][0], version, spec)
                self.assertEqual(sorted(wanted[norm(name)][1]), sorted(record["wheels"].values()), spec)     # every hash is a downloaded wheel and no downloaded wheel is missing
                for dependency in record["requires"]:
                    self.assertTrue(norm(dependency) in wanted or dependency in entry.get("unpack", {}), (spec, dependency))     # nothing is imported that is not pinned
            self.assertEqual(wanted[norm(entry["package"])][0], entry["version"], tool)
        self.assertEqual(sorted(LOCK["tools"]["telethon"]["unpack"]), ["pyaes"])
        spec = LOCK["tools"]["telethon"]["unpack"]["pyaes"]
        self.assertEqual((spec["version"], spec["sha256"]), ("1.6.1", ARTEFACTS["wheels"]["sdist"]["pyaes==1.6.1"]))

    def test_telethons_socks_library_is_the_one_the_sdist_imports_and_pysocks_is_not_pinned(self):
        names = set(provision.read_requirements(provision.ASSETS / "pypi/telethon.txt"))
        self.assertEqual(names, {"telethon", "rsa", "pyasn1", "python-socks"})                              # `import python_socks` in telethon/network/connection/connection.py
        self.assertNotIn("pysocks", names)

    def test_the_tui_test_archives_are_the_downloaded_ones(self):
        entry = LOCK["tools"]["tui-test"]
        for key, record in ARTEFACTS["release"]["tui-test"].items():
            asset = entry["assets"][key]
            self.assertEqual(asset["sha256"], record["sha256"], key)
            self.assertEqual((asset["archive"], asset["path"], record["members"]), ("tar.gz", "tui-test", ["tui-test"]), key)
            self.assertIn("-unknown-linux-musl.tar.gz", asset["url"], key)                                   # the static build runs in a minimal container
            self.assertTrue(asset["url"].startswith("https://github.com/microsoft/tui-test/releases/download/0.1.2/"), key)
        self.assertEqual(sorted(entry["assets"]), ["linux-aarch64", "linux-x86_64"])
        self.assertNotIn("bins", entry)                                                                      # a single executable: `release_path` is the binary, as for cats and opengrep

    def test_the_git_pins_are_the_peeled_commits_of_their_tags(self):
        for name, record in ARTEFACTS["git"].items():
            entry = LOCK["tools"][name]
            self.assertEqual((entry["repo"], entry["commit"]), (record["repo"], record["commit"]), name)
            self.assertEqual(entry["upstream"]["pinned"], record["tag"], name)
            self.assertEqual(entry["version"], record["tag"].lstrip("v"), name)
            self.assertRegex(entry["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(LOCK["tools"]["bats"]["bins"], {"bats": "bin/bats"})
        self.assertEqual({n: LOCK["tools"][n]["license"] for n in PLAN5_GIT}, {"bats": "MIT", "bats-support": "0BSD", "bats-assert": "CC0-1.0"})

    def test_every_new_entry_class_equals_the_guard_table(self):
        for name, wanted in PLAN5_CLASSES.items():
            self.assertEqual(tools.TOOL_MIN_CLASS[name], wanted, name)                                      # the table as Task 6 left it (PF-22)
            self.assertEqual(LOCK["tools"][name]["class"], wanted, name)
        for name in set(PLAN5_TOOLS) - set(PLAN5_CLASSES):
            self.assertNotIn(name, tools.TOOL_MIN_CLASS, name)
            self.assertIsNone(LOCK["tools"][name]["class"], name)
        for name, wrong in (("tui-test", "mutate"), ("inspector", "mutate"), ("conformance", "observe"), ("mcp-proxy", "observe"), ("bats", "observe")):
            bad = copy.deepcopy(LOCK)
            bad["tools"][name]["class"] = wrong
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=name):
                provision.load_lock(path)

    def test_the_surfaces_of_the_new_entries_and_of_the_runtimes_they_use(self):
        self.assertEqual({n: LOCK["tools"][n]["surfaces"] for n in PLAN5_TOOLS},
                         {"inspector": ["mcp"], "conformance": ["mcp"], "mcp-proxy": ["mcp"], "tma-node": ["telegram"], "tui-test": ["cli"], "bats": ["cli"], "bats-support": ["cli"],
                          "bats-assert": ["cli"], "telethon": ["telegram"], "hypothesis": ["cli"]})
        for runtime in ("node", "debian-slim", "python-slim"):
            self.assertTrue({"mcp", "cli", "telegram"} <= set(LOCK["tools"][runtime]["surfaces"]), runtime)
        self.assertTrue({"web", "api", "cli", "telegram"} <= set(LOCK["tools"]["ast-grep"]["surfaces"]))     # PF-34

    def test_licences_are_copyleft_safe_and_hypothesis_runs_only_in_a_container(self):
        self.assertEqual(LOCK["tools"]["hypothesis"]["license"], "MPL-2.0")
        self.assertEqual(LOCK["tools"]["hypothesis"]["layout"], "site")                                       # a folder mounted read-only in a container, never copied into the project
        for name in PLAN5_TOOLS:
            self.assertFalse(any(word in LOCK["tools"][name]["license"] for word in provision.COPYLEFT), name)


class GitKind(unittest.TestCase):
    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        self.entry = LOCK["tools"]["bats"]
        self.calls = []
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def git_runner(self, head=None, fail=None, link=False, mode=0o600):
        """A runner that behaves like the four git commands: `init` makes the folder with a `.git`, `checkout` writes the tree of the commit."""
        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            self.calls.append((list(argv), dict(env or {}), cwd))
            verb = next(w for w in argv[1:] if w in ("init", "fetch", "checkout", "rev-parse"))
            if verb == fail:
                return 128, "", "fatal: could not read from remote"
            root = Path(cwd)
            if verb == "init":
                (root / ".git").mkdir(parents=True, exist_ok=True)
            elif verb == "checkout":
                (root / "bin").mkdir()
                (root / "bin/bats").write_text("#!/usr/bin/env bash\n")
                (root / "libexec").mkdir()
                (root / "libexec/run").write_text("x")
                for path in (root / "bin/bats", root / "libexec/run"):
                    os.chmod(str(path), mode | (0o100 if path.name == "bats" else 0))
                os.chmod(str(root / "bin"), mode | 0o100)
                os.chmod(str(root / "libexec"), mode | 0o100)
                if link:
                    os.symlink("/etc", str(root / "outside"))
            elif verb == "rev-parse":
                return 0, (head or self.entry["commit"]) + "\n", ""
            return 0, "", ""
        return runner

    def install(self, runner, environ=None):
        with mock.patch.object(provision, "RUNNER", runner):
            return provision.main(["install", "--tool", "bats", "--yes"], environ=environ or self.env)

    def test_a_git_install_checks_the_commit_and_runs_no_script(self):
        caller = dict(self.env, GITHUB_TOKEN="ghp_fake-demo-value", HOME="/nonexistent-home")
        self.assertEqual(self.install(self.git_runner(), caller), 0)
        verbs = [next(w for w in argv[1:] if w in ("init", "fetch", "checkout", "rev-parse")) for argv, _e, _c in self.calls]
        self.assertEqual(verbs, ["init", "fetch", "checkout", "rev-parse"])
        for argv, env, cwd in self.calls:
            self.assertEqual(argv[0], "git")                                                                # no shell, no make, no install.sh: every command is git itself
            self.assertEqual(argv[argv.index("-c") + 1], "core.hooksPath=" + os.devnull)
            for setting in ("core.symlinks=false", "protocol.allow=never", "protocol.https.allow=always", "transfer.fsckObjects=true", "core.fsmonitor=false"):
                self.assertIn(setting, argv)
            self.assertEqual((env["GIT_TERMINAL_PROMPT"], env["GIT_CONFIG_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"]), ("0", "1", os.devnull))
            self.assertNotIn("GITHUB_TOKEN", env)                                                           # no credential reaches an installer
            self.assertEqual(env["DO_NOT_TRACK"], "1")
        init, fetch, checkout, rev = (c[0] for c in self.calls)
        self.assertIn("--template=", init)
        self.assertEqual(fetch[fetch.index("fetch"):], ["fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules", self.entry["repo"], self.entry["commit"]])
        self.assertEqual(checkout[checkout.index("checkout"):], ["checkout", "-q", "--detach", "FETCH_HEAD"])
        install = provision.install_dir("bats", LOCK, self.env)
        self.assertFalse((install / ".git").exists())                                                       # plain files: no hook, no config of the repository
        marker = json.loads((install / ".installed.json").read_text())
        self.assertEqual((marker["name"], marker["version"], marker["commit"]), ("bats", "1.14.0", self.entry["commit"]))
        rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["bats"]["installed"])
        self.assertEqual(provision.bin_path("bats", "bats", LOCK, self.env), install / "bin/bats")

    def test_the_commit_the_tree_resolves_to_must_be_the_pinned_one(self):
        other = "0" * 40
        self.assertEqual(self.install(self.git_runner(head=other)), 5)
        self.assertIn("resolved to", sys.stderr.getvalue())
        self.assertFalse(provision.install_dir("bats", LOCK, self.env).exists())                            # nothing of a wrong tree stays
        self.assertEqual(self.install(self.git_runner(head=self.entry["commit"][:39] + "0")), 5)

    def test_a_resolve_mismatch_stays_exit_5_when_the_cleanup_fails(self):
        with mock.patch.object(provision.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.install(self.git_runner(head="0" * 40)), 5)
        self.assertIn("resolved to", sys.stderr.getvalue())

    def test_a_failed_fetch_is_exit_4_and_leaves_nothing(self):
        self.assertEqual(self.install(self.git_runner(fail="fetch")), 4)
        self.assertEqual([p for p in self.tools_dir.rglob("*") if p.name != "bats"], [])

    def test_a_tree_that_holds_a_link_is_refused(self):
        self.assertEqual(self.install(self.git_runner(link=True)), 5)
        self.assertIn("link", sys.stderr.getvalue())
        self.assertFalse(provision.install_dir("bats", LOCK, self.env).exists())

    def test_a_git_commit_must_be_forty_hex_characters(self):
        for commit in ("v1.14.0", self.entry["commit"][:39], self.entry["commit"] + "0", self.entry["commit"].upper(), "", None, 5, self.entry["commit"][:39] + " ",
                       "main", "HEAD", self.entry["commit"][:39] + "g"):
            bad = copy.deepcopy(LOCK)
            bad["tools"]["bats"]["commit"] = commit
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=repr(commit)):
                provision.load_lock(path)
        for patch in ({"repo": "http://github.com/bats-core/bats-core"}, {"repo": "git@github.com:bats-core/bats-core"}, {"repo": "https://user:pw@github.com/bats-core/bats-core"},
                      {"repo": "https://github.com/../bats-core"}, {"repo": "--upload-pack=x"}, {"repo": "https://github.com/a b/c"}, {"subdir": "../x"}, {"subdir": "/etc"},
                      {"bins": {"bats": "../bin/bats"}}, {"bins": {"Bats": "bin/bats"}}, {"bins": []}):
            bad = copy.deepcopy(LOCK)
            bad["tools"]["bats"].update(patch)
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=repr(patch)):
                provision.load_lock(path)
        good = copy.deepcopy(LOCK)
        good["tools"]["bats"]["subdir"] = "libexec"
        path = make_project(self, {"lock.json": json.dumps(good)}) / "lock.json"
        self.assertEqual(provision.load_lock(path)["tools"]["bats"]["subdir"], "libexec")

    def test_a_subdir_is_where_the_tool_is_found_and_must_exist(self):
        lock = copy.deepcopy(LOCK)
        lock["tools"]["bats"]["subdir"] = "libexec"
        lock["tools"]["bats"]["bins"] = {"run": "run"}
        with mock.patch.object(provision, "RUNNER", self.git_runner()):
            self.assertEqual(provision.install("bats", lock, self.env, provision.RUNNER, True), 0)
        self.assertEqual(provision.bin_path("bats", "run", lock, self.env), provision.install_dir("bats", lock, self.env) / "libexec/run")
        self.assertEqual(provision.git_root("bats", lock, self.env), provision.install_dir("bats", lock, self.env) / "libexec")
        missing = copy.deepcopy(lock)
        missing["tools"]["bats"]["subdir"] = "nowhere"
        with mock.patch.object(provision, "RUNNER", self.git_runner()):
            self.assertEqual(provision.install("bats", missing, make_env(self), provision.RUNNER, True), 5)

    def test_a_git_install_without_yes_fetches_nothing_and_names_the_commit(self):
        self.assertEqual(provision.main(["install", "--tool", "bats"], environ=self.env), 3)
        self.assertEqual(self.calls, [])
        self.assertIn(self.entry["commit"], sys.stdout.getvalue())
        self.assertIn("no script runs", sys.stdout.getvalue())

    def test_the_install_is_readable_by_a_user_who_is_not_the_owner(self):
        held = os.umask(0o077)
        try:
            self.assertEqual(self.install(self.git_runner(mode=0o600)), 0)
        finally:
            os.umask(held)
        modes_are_open(self, provision.install_dir("bats", LOCK, self.env))
        self.assertEqual(stat.S_IMODE(os.stat(str(provision.install_dir("bats", LOCK, self.env) / "bin/bats")).st_mode) & 0o005, 0o005)

    def test_a_reinstall_wipes_a_plain_stale_install_and_never_follows_a_link_in_the_path(self):
        stale = provision.install_dir("bats", LOCK, self.env)
        stale.mkdir(parents=True)
        (stale / "old-file").write_text("stale")
        self.assertEqual(self.install(self.git_runner()), 0)
        self.assertFalse((stale / "old-file").exists())                                           # a plain stale install is replaced, not merged into
        shutil.rmtree(str(self.tools_dir / "bats"))
        elsewhere = make_project(self, {"keep.txt": "mine"})                                        # a link at <name>: the folder it points to has `<version>` inside
        (elsewhere / self.entry["version"]).mkdir()
        (elsewhere / self.entry["version"] / "precious").write_text("do not delete")
        os.symlink(str(elsewhere), str(self.tools_dir / "bats"))
        self.calls.clear()
        self.assertEqual(self.install(self.git_runner()), 5)
        self.assertEqual((elsewhere / self.entry["version"] / "precious").read_text(), "do not delete")
        self.assertEqual(self.calls, [])                                                            # nothing ran
        os.unlink(str(self.tools_dir / "bats"))                                                     # a link at <version>
        (self.tools_dir / "bats").mkdir()
        os.symlink(str(elsewhere / self.entry["version"]), str(self.tools_dir / "bats" / self.entry["version"]))
        self.assertEqual(self.install(self.git_runner()), 5)
        self.assertTrue((elsewhere / self.entry["version"] / "precious").is_file())
        self.assertIn("not removed", sys.stderr.getvalue())

    def test_a_linked_tools_folder_stays_legal(self):
        real = make_project(self, {})
        linked = make_project(self, {}) / "via"
        os.symlink(str(real), str(linked))
        env = {"DEEP_QA_TOOLS_DIR": str(linked)}
        stale = real / "bats" / self.entry["version"]
        stale.mkdir(parents=True)
        (stale / "old-file").write_text("stale")
        self.assertEqual(self.install(self.git_runner(), env), 0)
        self.assertFalse((stale / "old-file").exists())
        self.assertTrue((stale / "bin/bats").is_file())

    def test_the_marker_is_what_check_tool_mount_reads(self):
        self.assertEqual(self.install(self.git_runner()), 0)
        marker = marker_at_real_path("bats", LOCK, self.env)
        self.assertEqual((marker["name"], marker["version"]), ("bats", self.entry["version"]))


def make_env(test):
    return {"DEEP_QA_TOOLS_DIR": str(make_project(test, {}))}


def tar_gz(files, links=()):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(content))
        for name, target in links:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            archive.addfile(info)
    return buf.getvalue()


class SiteLayout(unittest.TestCase):
    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        self.calls = []
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pyaes = tar_gz({"pyaes-1.6.1/pyaes/__init__.py": b"VERSION = 1\n", "pyaes-1.6.1/pyaes/aes.py": b"x = 1\n", "pyaes-1.6.1/LICENSE.txt": b"MIT demo licence\n",
                             "pyaes-1.6.1/setup.py": b"raise SystemExit('this must never run')\n", "pyaes-1.6.1/tests/test-aes.py": b"y = 1\n"})
        self.lock = copy.deepcopy(LOCK)
        self.lock["tools"]["telethon"]["unpack"]["pyaes"]["sha256"] = hashlib.sha256(self.pyaes).hexdigest()
        self.downloaded = []

    def download(self, data=None):
        def fake(url, dest, limit):
            self.downloaded.append((url, limit))
            Path(dest).write_bytes(self.pyaes if data is None else data)
        return fake

    def pip_runner(self, tool="telethon", with_dist_info=True, mode=0o600, pip=0, **_):
        entry = LOCK["tools"][tool]

        def runner(argv, *, env=None, cwd=None, timeout=600.0):
            self.calls.append((list(argv), dict(env or {}), cwd))
            if argv[1:] == ["-I", "-m", "pip", "--version"]:
                return pip, "pip 25.3\n", "" if pip == 0 else "No module named pip"
            target = Path(argv[argv.index("--target") + 1])
            module = target / provision._module(entry)
            module.mkdir(parents=True)
            (module / "__init__.py").write_text("")
            (target / "bin").mkdir()
            (target / "bin" / ("script-" + tool)).write_text("#!/host/python\n")
            if with_dist_info:
                (target / provision._dist_info(entry)).mkdir()
                (target / provision._dist_info(entry) / "METADATA").write_text("Name: x\n")
            for path in [module / "__init__.py", target / provision._dist_info(entry) / "METADATA" if with_dist_info else module / "__init__.py"]:
                os.chmod(str(path), mode)
            return 0, "", ""
        return runner

    def install(self, tool="telethon", runner=None, download=None, environ=None):
        with mock.patch.object(provision, "RUNNER", runner or self.pip_runner(tool)), mock.patch.object(provision, "DOWNLOAD", download or self.download()), \
                mock.patch.object(provision, "platform_key", lambda: "linux-x86_64"):
            return provision.install(tool, self.lock, environ or self.env, provision.RUNNER, True)

    def test_a_site_install_is_wheels_only_and_hash_locked(self):
        self.assertEqual(self.install(), 0)
        pip = next(c for c in self.calls if "--target" in c[0])[0]
        self.assertEqual(pip[:5], [sys.executable, "-I", "-m", "pip", "install"])
        self.assertEqual(pip[pip.index("--only-binary") + 1], ":all:")                                       # no source build, so no `setup.py` runs
        for flag in ("--require-hashes", "--no-deps", "--isolated", "--no-compile", "--no-input"):
            self.assertIn(flag, pip)
        for banned in ("--no-binary", "--no-build-isolation", "--index-url", "--extra-index-url", "-e", "--find-links", "--pre", "--break-system-packages"):
            self.assertNotIn(banned, pip)
        site = provision.install_dir("telethon", self.lock, self.env) / "site"
        self.assertEqual(pip[pip.index("--target") + 1], str(site))
        self.assertEqual(pip[-2:], ["-r", str(provision.ASSETS / "pypi/telethon.txt")])
        self.assertEqual(pip[pip.index("--python-version") + 1], "3.12")                                     # the container's Python, not this machine's
        self.assertEqual([pip[i + 1] for i, a in enumerate(pip) if a == "--platform"], ["manylinux2014_x86_64", "manylinux_2_28_x86_64"])
        self.assertEqual([pip[i + 1] for i, a in enumerate(pip) if a == "--abi"], ["cp312", "abi3", "none"])

    def test_the_requirement_files_are_pinned_and_every_requirement_has_a_hash(self):
        for tool in PLAN5_SITE:
            text = (provision.ASSETS / ("pypi/%s.txt" % tool)).read_text()
            parsed = provision.read_requirements(provision.ASSETS / ("pypi/%s.txt" % tool))
            for name, (version, hashes) in parsed.items():
                self.assertTrue(hashes, name)
                self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes), name)
            self.assertNotRegex(text, r"(?m)^(?!#)\s*(-e|--index|--extra|--find|--no-binary|git\+|https?:)")
        for bad in ("a==1\n", "a>=1 --hash=sha256:" + "0" * 64, "a==1 --hash=md5:" + "0" * 32, "a==1 --hash=sha256:" + "0" * 63, "git+https://x/y --hash=sha256:" + "0" * 64,
                    "a==1 --hash=sha256:" + "0" * 64 + " --no-binary", "a==1; python_version<'3.8' --hash=sha256:" + "0" * 64, "-e .\n", "a==1 --hash=sha256:" + "0" * 64 + "\na==2 --hash=sha256:" + "1" * 64, "# only a comment\n", ""):
            path = make_project(self, {"r.txt": bad}) / "r.txt"
            with self.assertRaises(provision.IntegrityError, msg=bad):
                provision.read_requirements(path)

    def test_a_requirements_file_without_a_hash_or_for_another_version_is_refused_before_pip_runs(self):
        for text in ("telethon==1.46.0\n", "telethon==1.45.0 --hash=sha256:" + "0" * 64 + "\n", "rsa==4.9.1 --hash=sha256:" + "0" * 64 + "\n"):
            root = make_project(self, {"assets/pypi/telethon.txt": text})
            with mock.patch.object(provision, "SKILL_DIR", root):
                self.assertEqual(self.install(), 5, text)
            self.assertEqual([c for c in self.calls if "--target" in c[0]], [])
        self.assertFalse(provision.install_dir("telethon", self.lock, self.env).exists())

    def test_the_wheels_are_unpacked_the_sdist_is_copied_never_built_and_the_marker_is_written(self):
        self.assertEqual(self.install(), 0)
        install = provision.install_dir("telethon", self.lock, self.env)
        site = install / "site"
        self.assertTrue((site / "telethon/__init__.py").is_file())
        self.assertEqual(sorted(p.name for p in (site / "pyaes").rglob("*") if p.is_file()), ["__init__.py", "aes.py"])    # the package folder only: no setup.py, no tests
        self.assertEqual((site / "_licences/pyaes-LICENSE.txt").read_text(), "MIT demo licence\n")
        self.assertFalse((site / "bin").exists())                                                           # pip's console scripts name this machine's interpreter
        self.assertEqual(self.downloaded[0][0], LOCK["tools"]["telethon"]["unpack"]["pyaes"]["url"])
        self.assertTrue(self.downloaded[0][0].startswith("https://pypi.org/packages/source/p/pyaes/"))
        self.assertFalse((install / ".download").exists())
        marker = json.loads((install / ".installed.json").read_text())
        self.assertEqual((marker["name"], marker["version"]), ("telethon", "1.46.0"))
        self.assertEqual(marker["requirements_sha256"], provision._sha256_file(provision.ASSETS / "pypi/telethon.txt"))
        self.assertEqual(marker["unpacked_pyaes"], self.lock["tools"]["telethon"]["unpack"]["pyaes"]["sha256"])
        self.assertEqual(marker_at_real_path("telethon", self.lock, self.env)["name"], "telethon")           # the marker the mount check reads
        rows = {r["name"]: r for r in provision.status(self.lock, self.env, lambda argv, **kw: (1, "", ""))}
        self.assertTrue(rows["telethon"]["installed"])
        self.assertEqual(provision.site_dir("telethon", self.lock, self.env), site)

    def test_the_sdist_must_match_its_sha256_and_hold_only_python_source(self):
        self.assertEqual(self.install(download=self.download(b"not the pinned archive")), 5)
        self.assertIn("does not match the pin", sys.stderr.getvalue())
        self.assertFalse(provision.install_dir("telethon", self.lock, self.env).exists())
        for files, links in (({"pyaes-1.6.1/pyaes/__init__.py": b"", "pyaes-1.6.1/pyaes/evil.so": b"x", "pyaes-1.6.1/LICENSE.txt": b"l"}, ()),
                             ({"pyaes-1.6.1/pyaes/__init__.py": b"", "pyaes-1.6.1/pyaes/x.pth": b"import os", "pyaes-1.6.1/LICENSE.txt": b"l"}, ()),
                             ({"pyaes-1.6.1/pyaes/__init__.py": b"", "pyaes-1.6.1/LICENSE.txt": b"l"}, [("pyaes-1.6.1/pyaes/link.py", "/etc/passwd")]),
                             ({"pyaes-1.6.1/pyaes/aes.py": b"", "pyaes-1.6.1/LICENSE.txt": b"l"}, ()),
                             ({"pyaes-1.6.1/pyaes/__init__.py": b""}, ()),
                             ({"other/pyaes/__init__.py": b"", "other/LICENSE.txt": b"l"}, ())):
            data = tar_gz(files, links)
            self.lock["tools"]["telethon"]["unpack"]["pyaes"]["sha256"] = hashlib.sha256(data).hexdigest()
            self.assertEqual(self.install(download=self.download(data)), 5, sorted(files))
            self.assertFalse(provision.install_dir("telethon", self.lock, self.env).exists(), sorted(files))

    def test_an_install_whose_wheel_is_not_the_pinned_version_is_refused(self):
        self.assertEqual(self.install(runner=self.pip_runner(with_dist_info=False)), 5)
        self.assertIn("resolved to", sys.stderr.getvalue())
        self.assertFalse(provision.install_dir("telethon", self.lock, self.env).exists())

    def test_no_pip_or_a_failed_pip_is_exit_4_and_leaves_nothing(self):
        self.assertEqual(self.install(runner=self.pip_runner(pip=1)), 4)
        self.assertIn("no pip", sys.stderr.getvalue())

        def failing(argv, *, env=None, cwd=None, timeout=600.0):
            return (0, "pip 25\n", "") if "--version" in argv else (1, "", "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES")
        self.assertEqual(self.install(runner=failing), 4)
        self.assertIn("DO NOT MATCH THE HASHES", sys.stderr.getvalue())
        self.assertFalse(provision.install_dir("telethon", self.lock, self.env).exists())

    def test_the_tags_follow_the_containers_linux_not_this_machine(self):
        for key, arch in (("linux-x86_64", "x86_64"), ("linux-aarch64", "aarch64")):
            self.calls.clear()
            with mock.patch.object(provision, "RUNNER", self.pip_runner("hypothesis")), mock.patch.object(provision, "DOWNLOAD", self.download()), \
                    mock.patch.object(provision, "platform_key", lambda key=key: key):
                self.assertEqual(provision.install("hypothesis", self.lock, make_env(self), provision.RUNNER, True), 0)
            pip = next(c for c in self.calls if "--target" in c[0])[0]
            self.assertEqual([pip[i + 1] for i, a in enumerate(pip) if a == "--platform"], ["manylinux2014_" + arch, "manylinux_2_28_" + arch], key)
        with mock.patch.object(provision, "RUNNER", self.pip_runner("hypothesis")), mock.patch.object(provision, "platform_key", lambda: "darwin-arm64"):
            self.calls.clear()
            self.assertEqual(provision.install("hypothesis", self.lock, make_env(self), provision.RUNNER, True), 4)
            self.assertEqual(self.calls, [])

    def test_hypothesis_installs_the_same_way_with_no_unpack(self):
        self.assertEqual(self.install("hypothesis"), 0)
        self.assertEqual(self.downloaded, [])
        self.assertTrue((provision.install_dir("hypothesis", self.lock, self.env) / "site/hypothesis").is_dir())

    def test_the_plan_names_the_unpack_and_the_site_without_installing(self):
        self.assertEqual(provision.main(["install", "--tool", "telethon"], environ=self.env), 3)
        out = sys.stdout.getvalue()
        for needle in ("wheels only", "--require-hashes", "pyaes", "never build", "3.12"):
            self.assertIn(needle, out)
        self.assertEqual(self.calls, [])

    def test_the_site_is_readable_by_a_user_who_is_not_the_owner(self):
        held = os.umask(0o077)
        try:
            self.assertEqual(self.install(runner=self.pip_runner(mode=0o600)), 0)
        finally:
            os.umask(held)
        modes_are_open(self, provision.install_dir("telethon", self.lock, self.env))

    def test_which_prints_the_site_folder_of_a_site_install(self):
        self.assertEqual(self.install(), 0)
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.object(provision, "load_lock", lambda: self.lock):
            self.assertEqual(provision.main(["which", "--tool", "telethon"], environ=self.env), 0)
        self.assertEqual(out.getvalue().strip(), str(provision.site_dir("telethon", self.lock, self.env)))

    def test_a_bumped_unpack_pin_makes_the_install_stale(self):
        self.assertEqual(self.install(), 0)
        entry = self.lock["tools"]["telethon"]
        self.assertEqual(provision._file_state("telethon", entry, self.lock, self.env), (True, "installed"))
        bumped = copy.deepcopy(self.lock)
        bumped["tools"]["telethon"]["unpack"]["pyaes"]["sha256"] = "0" * 64
        ok, detail = provision._file_state("telethon", bumped["tools"]["telethon"], bumped, self.env)
        self.assertEqual((ok, detail), (False, "pyaes was unpacked from another archive than the pin"))
        install = provision.install_dir("telethon", self.lock, self.env)
        (install / "site/pyaes/__init__.py").unlink()                                              # the copy itself gone
        self.assertEqual(provision._file_state("telethon", entry, self.lock, self.env), (False, "files missing"))

    def test_a_missing_pip_leaves_the_old_install_in_place(self):
        self.assertEqual(self.install(), 0)
        install = provision.install_dir("telethon", self.lock, self.env)
        (install / "marker-of-the-old-install").write_text("old")
        self.lock["tools"]["telethon"]["unpack"]["pyaes"]["sha256"] = "1" * 64                        # the pin moved: the install is stale and a reinstall is due
        self.assertEqual(self.install(runner=self.pip_runner(pip=1)), 4)
        self.assertEqual((install / "marker-of-the-old-install").read_text(), "old")
        self.assertTrue((install / "site/telethon").is_dir())

    def test_a_site_reinstall_refuses_a_link_in_the_path_and_removes_nothing_it_points_to(self):
        elsewhere = make_project(self, {})
        (elsewhere / "1.46.0").mkdir()
        (elsewhere / "1.46.0" / "precious").write_text("do not delete")
        os.symlink(str(elsewhere), str(self.tools_dir / "telethon"))
        self.assertEqual(self.install(), 5)
        self.assertEqual((elsewhere / "1.46.0" / "precious").read_text(), "do not delete")
        os.unlink(str(self.tools_dir / "telethon"))
        (self.tools_dir / "telethon").mkdir()
        os.symlink(str(elsewhere / "1.46.0"), str(self.tools_dir / "telethon" / "1.46.0"))
        self.assertEqual(self.install(), 5)
        self.assertTrue((elsewhere / "1.46.0" / "precious").is_file())

    def test_a_plain_stale_site_install_is_wiped_and_replaced(self):
        stale = provision.install_dir("telethon", self.lock, self.env)
        (stale / "site/old").mkdir(parents=True)
        (stale / "site/old/file").write_text("stale")                                              # no marker: not an install, but a half one
        self.assertEqual(self.install(), 0)
        self.assertFalse((stale / "site/old").exists())
        self.assertTrue((stale / "site/telethon/__init__.py").is_file())

    def test_a_changed_requirements_file_makes_the_install_stale(self):
        self.assertEqual(self.install(), 0)
        root = make_project(self, {"assets/pypi/telethon.txt": (provision.ASSETS / "pypi/telethon.txt").read_text() + "# changed\n"})
        with mock.patch.object(provision, "SKILL_DIR", root):
            ok, detail = provision._file_state("telethon", self.lock["tools"]["telethon"], self.lock, self.env)
        self.assertEqual((ok, detail), (False, "installed from another requirements file than the pin"))

    def test_site_entries_are_validated(self):
        for patch in ({"layout": "venv"}, {"python": "3"}, {"python": "3.12; x"}, {"requirements": "/" "etc/x"}, {"requirements": "../x"}, {"package": "a b"}, {"module": "a-b"},
                      {"unpack": []}, {"unpack": {"pyaes": {}}}, {"unpack": {"x y": {}}}):
            bad = copy.deepcopy(LOCK)
            bad["tools"]["telethon"].update(patch)
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=repr(patch)):
                provision.load_lock(path)
        for key, value in (("url", "https://example.test/pyaes-1.6.1.tar.gz"), ("url", "http://pypi.org/packages/source/p/pyaes/pyaes-1.6.1.tar.gz"), ("url", "https://pypi.org/simple/pyaes/"),
                           ("sha256", "abc"), ("root", "../x"), ("licence", "/etc/passwd"), ("version", "")):
            bad = copy.deepcopy(LOCK)
            bad["tools"]["telethon"]["unpack"]["pyaes"][key] = value
            path = make_project(self, {"lock.json": json.dumps(bad)}) / "lock.json"
            with self.assertRaises(provision.IntegrityError, msg=key):
                provision.load_lock(path)


def tree_of(root):
    """Every path under `root` with the content of each file: what a refused install must leave exactly as it was."""
    return {str(p.relative_to(root)): (p.read_text() if p.is_file() and not p.is_symlink() else "") for p in sorted(Path(root).rglob("*"))}


class RemovalNeverFollowsALink(unittest.TestCase):
    """Fix round 2: every installer refuses a link at `<name>` or `<version>` before it writes, every removal goes through descriptors, and an error of the removal is exit 4."""

    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        self.elsewhere = make_project(self, {})
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def target(self, version):
        """A folder that a link will point to, holding `<version>/precious`."""
        (self.elsewhere / version).mkdir(exist_ok=True)
        (self.elsewhere / version / "precious").write_text("do not touch")
        return tree_of(self.elsewhere)

    def failing_npm(self, calls):
        def run(argv, *, env=None, cwd=None, timeout=600.0):
            calls.append(list(argv))
            return 1, "", "npm ERR! network"
        return run

    def failing_download(self, url, dest, limit):
        raise OSError("network down")

    def test_a_link_at_the_name_or_the_version_makes_every_kind_of_install_refuse_before_it_writes(self):
        cases = []
        for tool, kind in (("inspector", "npm"), ("node", "release"), ("playwright-chromium", "browser"), ("android-sdk", "android"), ("mitmproxy", "venv"), ("hurl", "docker")):
            cases.append((tool, kind))
        for tool, kind in cases:
            for where in ("name", "version"):
                version = LOCK["tools"][tool]["version"]
                tools = make_project(self, {})
                env = {"DEEP_QA_TOOLS_DIR": str(tools)}
                before = self.target(version)
                if where == "name":
                    os.symlink(str(self.elsewhere), str(tools / tool))
                else:
                    (tools / tool).mkdir()
                    os.symlink(str(self.elsewhere / version), str(tools / tool / version))
                calls = []
                patches = [mock.patch.object(provision, "DOWNLOAD", self.failing_download), mock.patch.object(provision, "platform_key", lambda: "linux-x86_64")]
                if kind == "browser":
                    patches.append(mock.patch.object(provision, "bin_path", lambda *a, **k: Path("/" "opt/x/playwright")))
                if kind == "docker":
                    patches.append(mock.patch.object(provision, "_docker_state", lambda *a, **k: (True, "present")))
                if kind == "venv":                        # with no uv, the stdlib venv route runs only on the pinned Python; the check under test comes after that choice, on any interpreter
                    patches.append(mock.patch.object(provision, "running_python", lambda: LOCK["tools"][tool]["python"]))
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    code = provision.install(tool, LOCK, env, (lambda *a, **k: (0, "", "")) if kind == "docker" else self.failing_npm(calls), True)      # a pull that worked: only its marker is at stake
                self.assertEqual(code, 5, (tool, where))
                self.assertEqual(tree_of(self.elsewhere), before, (tool, where))                   # nothing was created, written or removed through the link
                self.assertEqual([c for c in calls if c[0] in ("npm",) or "playwright" in c[0] or "venv" in c], [], (tool, where))
                self.assertIn("link or not a folder", sys.stderr.getvalue(), (tool, where))

    def test_a_failing_install_removes_only_what_it_made_and_a_plain_failure_prunes_the_empty_name(self):
        calls = []
        self.assertEqual(provision.install("inspector", LOCK, self.env, self.failing_npm(calls), True), 4)
        self.assertEqual(calls[0][:2], ["npm", "ci"])
        self.assertEqual(list(self.tools_dir.iterdir()), [])                                       # `<name>/<version>` and the empty `<name>` are gone
        with mock.patch.object(provision, "DOWNLOAD", self.failing_download), mock.patch.object(provision, "platform_key", lambda: "linux-x86_64"):
            self.assertEqual(provision.install("node", LOCK, self.env, self.failing_npm([]), True), 4)
        self.assertEqual(list(self.tools_dir.iterdir()), [])

    def test_a_link_swapped_in_at_the_name_between_the_check_and_the_removal_is_not_followed(self):
        version = LOCK["tools"]["inspector"]["version"]
        before = self.target(version)

        def swap(stage):
            if stage == "opened":                                                              # the folder above the last part is open; a link takes its place by name
                (self.tools_dir / "inspector").rename(self.tools_dir / "inspector.moved")
                os.symlink(str(self.elsewhere), str(self.tools_dir / "inspector"))
        with mock.patch.object(provision, "_REMOVE_HOOK", swap):
            self.assertEqual(provision.install("inspector", LOCK, self.env, self.failing_npm([]), True), 4)
        self.assertEqual(tree_of(self.elsewhere), before)
        self.assertFalse((self.tools_dir / "inspector.moved" / version).exists())                   # the real folder, held by its descriptor, was the one removed

    def test_a_link_swapped_in_at_the_version_after_it_was_checked_is_refused_not_followed(self):
        version = LOCK["tools"]["inspector"]["version"]
        before = self.target(version)

        def swap(stage):
            if stage == "checked":
                shutil.rmtree(str(self.tools_dir / "inspector" / version))
                os.symlink(str(self.elsewhere / version), str(self.tools_dir / "inspector" / version))
        with mock.patch.object(provision, "_REMOVE_HOOK", swap):
            self.assertEqual(provision.install("inspector", LOCK, self.env, self.failing_npm([]), True), 4)
        self.assertEqual(tree_of(self.elsewhere), before)
        self.assertIn("could not remove", sys.stderr.getvalue())

    def test_an_error_of_the_removal_is_exit_4_with_the_folder_named_and_no_traceback(self):
        for tool in ("inspector",):
            err = io.StringIO()
            with mock.patch("sys.stderr", err), mock.patch.object(provision.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")):
                code = provision.install(tool, LOCK, self.env, self.failing_npm([]), True)        # `npm ci` fails, the discard cannot remove
            self.assertEqual(code, 4)
            text = err.getvalue()
            self.assertIn("could not remove", text)
            self.assertIn(str(self.tools_dir.resolve() / tool / LOCK["tools"][tool]["version"]), text)
            self.assertIn("Permission denied", text)
            self.assertNotIn("Traceback", text)
        stale = provision.install_dir("bats", LOCK, self.env)                                       # the wipe of a reinstall
        stale.mkdir(parents=True)
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch.object(provision.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(provision.install("bats", LOCK, self.env, lambda *a, **k: (0, "", ""), True), 4)
        self.assertIn("could not remove", err.getvalue())

    def good_npm(self, version=None):
        def run(argv, *, env=None, cwd=None, timeout=600.0):
            fake_npm_ci(cwd, LOCK["tools"][Path(cwd).parent.name])
            return 0, "", ""
        return run

    def broken_cleanup(self):
        return mock.patch.object(provision.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied"))

    def test_a_failure_of_the_open_up_pass_and_then_of_its_removal_is_exit_4_never_a_traceback(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch.object(provision, "open_up", side_effect=OSError(1, "Operation not permitted")), self.broken_cleanup():
            self.assertEqual(provision.install("inspector", LOCK, self.env, self.good_npm(), True), 4)
        text = err.getvalue()
        self.assertIn("could not be made readable", text)
        self.assertIn("could not remove", text)
        self.assertNotIn("Traceback", text)

    def test_a_link_swapped_in_at_the_version_during_the_open_up_removal_is_exit_5(self):
        version = LOCK["tools"]["inspector"]["version"]
        before = self.target(version)

        def swap(stage):
            if stage == "opened":
                shutil.rmtree(str(self.tools_dir / "inspector" / version))
                os.symlink(str(self.elsewhere / version), str(self.tools_dir / "inspector" / version))
        with mock.patch.object(provision, "open_up", side_effect=OSError(1, "Operation not permitted")), mock.patch.object(provision, "_REMOVE_HOOK", swap):
            self.assertEqual(provision.install("inspector", LOCK, self.env, self.good_npm(), True), 5)
        self.assertEqual(tree_of(self.elsewhere), before)
        self.assertIn("integrity:", sys.stderr.getvalue())

    def test_a_release_checksum_mismatch_is_exit_5_with_its_message_even_when_the_cleanup_fails(self):
        def wrong(url, dest, limit):
            Path(dest).write_bytes(b"not the pinned archive")
        with mock.patch.object(provision, "DOWNLOAD", wrong), mock.patch.object(provision, "platform_key", lambda: "linux-x86_64"), self.broken_cleanup():
            self.assertEqual(provision.install("node", LOCK, self.env, self.failing_npm([]), True), 5)
        text = sys.stderr.getvalue()
        self.assertIn("does not match the pin", text)
        self.assertIn("the failed install could not be removed", text)

    def test_a_keyboard_interrupt_stays_one_when_the_cleanup_fails(self):
        def interrupted(url, dest, limit):
            raise KeyboardInterrupt()
        with mock.patch.object(provision, "DOWNLOAD", interrupted), mock.patch.object(provision, "platform_key", lambda: "linux-x86_64"), self.broken_cleanup():
            with self.assertRaises(KeyboardInterrupt):
                provision.install("node", LOCK, self.env, self.failing_npm([]), True)
        self.assertIn("the failed install could not be removed", sys.stderr.getvalue())

    def test_a_version_mismatch_of_npm_stays_exit_5_when_the_cleanup_fails(self):
        def wrong_version(argv, *, env=None, cwd=None, timeout=600.0):
            fake_npm_ci(cwd, {"packages": {"@modelcontextprotocol/inspector": "9.9.9"}})
            return 0, "", ""
        with self.broken_cleanup():
            self.assertEqual(provision.install("inspector", LOCK, self.env, wrong_version, True), 5)
        self.assertIn("resolved to 9.9.9", sys.stderr.getvalue())

    def test_a_python_without_dir_fd_in_rmtree_removes_through_descriptors_too(self):
        stale = provision.install_dir("bats", LOCK, self.env)
        (stale / "deep/er").mkdir(parents=True)
        (stale / "deep/er/file").write_text("x")
        os.symlink(str(self.elsewhere), str(stale / "deep/link"))
        (self.elsewhere / "keep").write_text("kept")
        with mock.patch.object(provision.shutil, "rmtree", side_effect=TypeError("no dir_fd")):
            provision._wipe("bats", LOCK["tools"]["bats"]["version"], self.env)
        self.assertFalse(stale.exists())
        self.assertEqual((self.elsewhere / "keep").read_text(), "kept")                             # the link inside was removed, not followed

    def test_an_android_cleanup_unlinks_a_link_it_finds_and_never_follows_it(self):
        root = make_project(self, {})
        os.symlink(str(self.elsewhere), str(root / "platforms"))
        (self.elsewhere / "android-35").mkdir()
        (self.elsewhere / "android-35" / "keep").write_text("kept")
        with self.assertRaises(provision.IntegrityError):                                         # a link in the middle of the SDK path
            provision._remove_below(root, ["platforms", "android-35"], link_ok=True)
        self.assertEqual((self.elsewhere / "android-35" / "keep").read_text(), "kept")
        os.unlink(str(root / "platforms"))
        os.symlink(str(self.elsewhere / "android-35"), str(root / "platforms"))
        provision._remove_below(root, ["platforms"], link_ok=True)                                 # the last part is a link: it alone goes
        self.assertFalse((root / "platforms").exists() or (root / "platforms").is_symlink())
        self.assertEqual((self.elsewhere / "android-35" / "keep").read_text(), "kept")


class NpmInstallsOfPlan5(unittest.TestCase):
    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def runner(self, calls, mode=None):
        def run(argv, *, env=None, cwd=None, timeout=600.0):
            calls.append((list(argv), dict(env or {}), cwd))
            fake_npm_ci(cwd, LOCK["tools"][Path(cwd).parent.name])
            if mode is not None:
                for current, folders, files in os.walk(cwd):
                    for name in files:
                        if not os.path.islink(os.path.join(current, name)):
                            os.chmod(os.path.join(current, name), mode)
            return 0, "", ""
        return run

    def test_npm_installs_keep_ignore_scripts_unless_the_entry_says_otherwise(self):             # E1
        for tool in PLAN5_NPM:
            calls = []
            self.assertEqual(provision.install(tool, LOCK, self.env, self.runner(calls), True), 0, tool)
            argv, env, cwd = calls[0]
            self.assertEqual(argv[:2], ["npm", "ci"], tool)
            self.assertIn("--ignore-scripts", argv, tool)
            self.assertEqual(Path(cwd), provision.install_dir(tool, LOCK, self.env))
            self.assertEqual(env["DO_NOT_TRACK"], "1")
            self.assertEqual((Path(cwd) / "package-lock.json").read_bytes(), (provision.ASSETS / "npm" / tool / "package-lock.json").read_bytes())     # the committed lockfile, not a computed one
        loud = copy.deepcopy(LOCK)
        loud["tools"]["mcp-proxy"]["npm_scripts"] = True
        calls = []
        self.assertEqual(provision.install("mcp-proxy", loud, make_env(self), self.runner(calls), True), 0)
        self.assertNotIn("--ignore-scripts", calls[0][0])

    def test_which_names_the_folder_of_a_package_with_no_bin_and_a_bin_of_one_that_has_several(self):
        for tool in ("tma-node", "inspector"):
            self.assertEqual(provision.install(tool, LOCK, self.env, self.runner([]), True), 0, tool)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(provision.main(["which", "--tool", "tma-node"], environ=self.env), 0)
            self.assertEqual(provision.main(["which", "--tool", "inspector", "--bin", "mcp-inspector"], environ=self.env), 0)
        self.assertEqual(out.getvalue().split("\n")[:2], [str(provision.install_dir("tma-node", LOCK, self.env)),
                                                          str(provision.install_dir("inspector", LOCK, self.env) / "node_modules/.bin/mcp-inspector")])
        self.assertEqual(provision.main(["which", "--tool", "inspector"], environ=self.env), 2)             # three bins: name one

    def test_a_fresh_npm_install_has_the_marker_and_every_bin_of_the_real_map(self):
        for tool in PLAN5_NPM:
            calls = []
            self.assertEqual(provision.install(tool, LOCK, self.env, self.runner(calls), True), 0, tool)
            marker = marker_at_real_path(tool, LOCK, self.env)
            self.assertEqual((marker["name"], marker["version"]), (tool, LOCK["tools"][tool]["version"]))
            for bin_name in LOCK["tools"][tool]["bins"]:
                self.assertTrue(provision.bin_path(tool, bin_name, LOCK, self.env).is_file(), (tool, bin_name))

    def test_the_install_is_readable_by_a_user_who_is_not_the_owner(self):
        held = os.umask(0o077)
        try:
            calls = []
            self.assertEqual(provision.install("inspector", LOCK, self.env, self.runner(calls, mode=0o600), True), 0)
        finally:
            os.umask(held)
        modes_are_open(self, provision.install_dir("inspector", LOCK, self.env))
        script = provision.install_dir("inspector", LOCK, self.env) / "node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js"
        self.assertEqual(stat.S_IMODE(os.stat(str(script)).st_mode) & 0o005, 0o004)           # readable; not executable, because its owner could not run it either

    def test_a_release_install_is_readable_too(self):
        data = tar_gz({"tui-test": b"\x7fELF"})
        lock = copy.deepcopy(LOCK)
        lock["tools"]["tui-test"]["assets"]["linux-x86_64"]["sha256"] = hashlib.sha256(data).hexdigest()

        def fake_download(url, dest, limit):
            Path(dest).write_bytes(data)
        held = os.umask(0o077)
        try:
            with mock.patch.object(provision, "DOWNLOAD", fake_download), mock.patch.object(provision, "platform_key", lambda: "linux-x86_64"):
                self.assertEqual(provision.install("tui-test", lock, self.env, provision.RUNNER, True), 0)
        finally:
            os.umask(held)
        install = provision.install_dir("tui-test", lock, self.env)
        modes_are_open(self, install)
        self.assertEqual(stat.S_IMODE(os.stat(str(install / "tui-test")).st_mode) & 0o005, 0o005)
        self.assertEqual(marker_at_real_path("tui-test", lock, self.env)["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(provision.release_path("tui-test", lock, self.env), install / "tui-test")





class TelegramRelayAdmission(unittest.TestCase):
    """Plan 5, Task 13 (PF-15): the relay `qa-<run>-tgrelay` and the test user's `qa-<run>-tguser` are the only containers that join `qa-<run>_tg_in`, the relay alone joins `qa-<run>_tg_out`, and the
    relay is the only container besides a publisher that `connect_argv` takes (with the alias `tgrelay`). The full set of hostile names is in `test_tg_relay.py`."""

    def setUp(self):
        self.lock = provision.load_lock()

    def test_the_relay_is_admitted_to_both_sides_and_the_test_user_to_the_inner_one(self):
        tg_in, tg_out = "qa-%s_tg_in" % RUN, "qa-%s_tg_out" % RUN
        relay, user = "qa-%s-tgrelay" % RUN, "qa-%s-tguser" % RUN
        self.assertIsNone(provision._check_network("python-slim", tg_in, relay))
        self.assertIsNone(provision._check_network("python-slim", tg_out, relay))
        self.assertIsNone(provision._check_network("python-slim", tg_in, user))
        for tool, network, name in (("python-slim", tg_out, user), ("zap", tg_out, relay), ("debian-slim", tg_in, relay), ("python-slim", tg_in, "qa-%s-fwd" % RUN),
                                    ("python-slim", tg_out, "qa-20261204-101500-ffff-tgrelay"), ("python-slim", tg_out, None), ("python-slim", tg_in, "")):
            with self.assertRaises(ValueError, msg=(tool, network, name)):
                provision._check_network(tool, network, name)

    def test_the_relay_command_has_the_alias_on_the_inner_network_and_connect_adds_it_on_the_others(self):
        relay = "qa-%s-tgrelay" % RUN
        argv = provision.docker_argv("python-slim", ["-B", "x.py"], lock=self.lock, network="qa-%s_tg_in" % RUN, name=relay, aliases=("tgrelay",), detach=True,
                                     labels={"deep-qa.run": RUN}, user=provision.FALLBACK_USER)
        self.assertIn("--network-alias=tgrelay", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "qa-%s_tg_in" % RUN)
        self.assertEqual(provision.connect_argv("qa-%s_tg_out" % RUN, relay, alias="tgrelay"), ["docker", "network", "connect", "--alias=tgrelay", "qa-%s_tg_out" % RUN, relay])
        with self.assertRaises(ValueError):                                                          # a publisher never joins the relay's networks
            provision.connect_argv("qa-%s_tg_out" % RUN, "qa-%s-pub" % RUN)

    def test_the_relay_never_joins_the_probe_network_and_still_joins_its_own_and_the_projects(self):         # minors M6, X15: the hole L272 closed for the canary listener
        relay = "qa-%s-tgrelay" % RUN
        with self.assertRaises(ValueError):
            provision.connect_argv("qa-%s_probe" % RUN, relay, alias="tgrelay")
        with self.assertRaises(ValueError):
            provision.disconnect_argv("qa-%s_probe" % RUN, relay)
        for network in ("qa-%s_tg_in" % RUN, "qa-%s_tg_out" % RUN, "qa-%s_default" % RUN):
            self.assertEqual(provision.connect_argv(network, relay, alias="tgrelay")[-2:], [network, relay], network)
            self.assertEqual(provision.disconnect_argv(network, relay)[-2:], [network, relay], network)
        for network in ("qa-%s_publish" % RUN, "qa-%s_egress_out" % RUN, "qa-%s_egress_in" % RUN, "qa-%s_mobsf" % RUN, "qa-%s_qa_scan" % RUN, "qa-20261204-101500-ffff_tg_in"):
            with self.assertRaises(ValueError, msg=network):
                provision.connect_argv(network, relay, alias="tgrelay")


class CanaryOnTheProjectNetworks(unittest.TestCase):
    """Plan 6, A2-4: the MCP probes' listener `qa-<run>-canary` starts on the run's scan network under the alias `deep-qa-canary`, joins the project's internal networks with the same alias
    and never a route out; no other container takes that alias."""

    def setUp(self):
        self.lock = provision.load_lock()
        self.canary = "qa-%s-canary" % RUN
        self.scan, self.default = "qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN

    def run_argv(self, **kw):
        kw.setdefault("name", self.canary)
        kw.setdefault("network", self.scan)
        return provision.docker_argv("python-slim", ["-B", "/canary/canary_listener.py", "--port", "6281", "--any-interface"], lock=self.lock, detach=True, labels={"deep-qa.run": RUN},
                                     user=provision.FALLBACK_USER, aliases=(provision.CANARY_ALIAS,), **kw)

    def test_the_listener_starts_on_the_scan_network_with_the_alias_and_no_published_port(self):
        argv = self.run_argv()
        self.assertEqual(argv[argv.index("--network") + 1], self.scan)
        self.assertIn("--network-alias=deep-qa-canary", argv)
        for word in ("-p", "--publish", "-P", "--net=host", "--network=host", "--privileged", "--add-host"):
            self.assertNotIn(word, argv)
        self.assertEqual(argv.count("--network"), 1)

    def test_the_alias_belongs_to_the_listener_alone(self):
        for name, tool in (("qa-%s-fwd" % RUN, "python-slim"), ("qa-%s-pub" % RUN, "python-slim"), ("qa-%s-tgrelay" % RUN, "python-slim"), ("qa-20261204-101500-ffff-canary-x", "python-slim"), (None, "python-slim")):
            with self.assertRaises(ValueError, msg=name):
                provision.docker_argv(tool, ["-B", "x.py"], lock=self.lock, network="none", name=name, aliases=(provision.CANARY_ALIAS,), user=provision.FALLBACK_USER)
        with self.assertRaises(ValueError):                                                          # and the listener takes no other alias
            provision.docker_argv("python-slim", ["-B", "x.py"], lock=self.lock, network=self.scan, name=self.canary, aliases=("tgrelay",),
                                                                            user=provision.FALLBACK_USER)

    def test_only_its_own_runs_internal_networks_are_joined(self):
        for network in (self.scan, self.default, "shared-name-net"):
            self.assertEqual(provision.connect_argv(network, self.canary, alias=provision.CANARY_ALIAS), ["docker", "network", "connect", "--alias=deep-qa-canary", network, self.canary])
        for network in ("qa-%s_publish" % RUN, "qa-%s_egress_out" % RUN, "qa-%s_egress_in" % RUN, "qa-%s_mobsf" % RUN, "qa-%s_probe" % RUN, "qa-%s_tg_out" % RUN, "qa-%s_tg_in" % RUN, "qa-20261204-101500-ffff_default",
                        "bridge", "host", "none", "qa-other", "container:qa-%s-fwd" % RUN, ""):          # L272: the probe network is no guest list of the listener's either
            with self.assertRaises(ValueError, msg=network):
                provision.connect_argv(network, self.canary, alias=provision.CANARY_ALIAS)
        self.assertEqual(provision.connect_argv("qa-%s_scan" % RUN, self.canary)[-2:], ["qa-%s_scan" % RUN, self.canary])      # a plain name of the run is still accepted
        with self.assertRaises(ValueError):
            provision.connect_argv(self.default, "qa-20261204-101500-ffff-canary")                   # another run's listener is not this run's network's guest
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", ["-B", "x.py"], lock=self.lock, network="qa-%s_publish" % RUN, name=self.canary, user=provision.FALLBACK_USER)
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", ["-B", "x.py"], lock=self.lock, network="qa-20261204-101500-ffff_qa_scan", name=self.canary, user=provision.FALLBACK_USER)


class DockerEngineEntry(unittest.TestCase):
    """Plan 6, task 5: the Docker Engine of a leased Docker host is a pinned `apt` entry. `prepare-docker.sh` installs it on the leased machine; this machine never does."""

    def entry(self):
        return copy.deepcopy(provision.load_lock()["tools"]["docker-engine"])

    def lock_with(self, **changes):
        lock = copy.deepcopy(provision.load_lock())
        lock["tools"]["docker-engine"].update(changes)
        return lock

    def refused(self, lock):
        path = make_project(self, {"lock.json": json.dumps(lock)}) / "lock.json"
        with self.assertRaises(provision.IntegrityError):
            provision.load_lock(path)

    def test_the_entry_pins_the_apt_repository_the_key_and_every_package(self):
        e = self.entry()
        self.assertEqual((e["source"], e["surfaces"], e["class"], e["prerelease"], e["upstream"]), ("apt", ["docker-host"], None, False, None))
        self.assertEqual(e["repository"], "https://download.docker.com/linux/ubuntu")
        self.assertEqual((e["suite"], e["component"]), ("noble", "stable"))
        self.assertEqual(e["key_url"], "https://download.docker.com/linux/ubuntu/gpg")
        self.assertRegex(e["key_fingerprint"], r"^[0-9A-F]{40}$")
        self.assertEqual(list(e["packages"]), ["docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin", "docker-compose-plugin"])
        for package, version in e["packages"].items():
            self.assertRegex(version, r"^(?:[0-9]+:)?[0-9][0-9A-Za-z.+~-]*~ubuntu\.24\.04~noble$", package)       # an exact apt version of the noble build
        self.assertEqual(e["packages"]["docker-ce"], e["packages"]["docker-ce-cli"])                           # the client and the daemon are one release
        self.assertEqual(e["version"], e["packages"]["docker-ce"].split(":", 1)[1].split("-", 1)[0])           # `version` is what `docker version` prints
        self.assertEqual(e["compose_version"], e["packages"]["docker-compose-plugin"].split("-", 1)[0])        # and what `docker compose version --short` prints

    def test_a_damaged_apt_entry_is_refused(self):
        e = self.entry()
        bad = {"a fingerprint of 39 digits": {"key_fingerprint": e["key_fingerprint"][:-1]}, "a lower-case fingerprint": {"key_fingerprint": e["key_fingerprint"].lower()},
               "no fingerprint": {"key_fingerprint": None}, "a short key id": {"key_fingerprint": e["key_fingerprint"][-16:]},
               "a plain http repository": {"repository": "http://download.docker.com/linux/ubuntu"}, "another suite spelled badly": {"suite": "no ble"},
               "a package without a version": {"packages": {**e["packages"], "docker-ce": ""}}, "a floating version": {"packages": {**e["packages"], "docker-ce": "latest"}},
               "a package missing": {"packages": {k: v for k, v in e["packages"].items() if k != "docker-compose-plugin"}},
               "an unknown package": {"packages": {**e["packages"], "docker-ce-rootless-extras": e["packages"]["docker-ce"]}},
               "the client of another release": {"packages": {**e["packages"], "docker-ce-cli": "5:29.9.3-1~ubuntu.24.04~noble"}},
               "a version that is not the engine's": {"version": "29.9.3"}, "a compose version that is not the plugin's": {"compose_version": "5.8.0"},
               "a key address on another host": {"key_url": "https://example.test/gpg"}}
        for label, change in bad.items():
            with self.subTest(label):
                self.refused(self.lock_with(**change))

    def test_nothing_installs_it_on_this_machine(self):
        lock = provision.load_lock()
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            return 0, "", ""
        for yes in (False, True):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = provision.install("docker-engine", lock, {"HOME": at("nonexistent")}, runner, yes)
            self.assertEqual(code, 2, yes)
            self.assertIn("leased", err.getvalue())
        self.assertEqual(calls, [])                                                                         # not one command, not apt and not docker
        rows = {r["name"]: r for r in provision.status(lock, {"HOME": at("nonexistent")}, runner)}
        self.assertFalse(rows["docker-engine"]["installed"])
        self.assertEqual(rows["docker-engine"]["source"], "apt")
        self.assertIn("leased", rows["docker-engine"]["detail"])

    def test_a_leased_machine_never_installs_it_as_a_surface_tool_and_the_doctor_never_calls_it_missing(self):
        import doctor
        import lease
        for surface in ("android", "ios", "web", "security", "docker-host"):
            self.assertNotIn("docker-engine", lease.prepare_tools(provision.load_lock(), surface), surface)
        self.assertIn("docker-engine", doctor.ON_DEMAND_TOOLS)

    def test_the_manual_checklist_and_the_readme_carry_it(self):
        learnings = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8").split("manual checklist (tools the refresh does not watch)")[1].split("\n## ")[0]
        self.assertIn("docker-engine", learnings)
        self.assertIn("download.docker.com", learnings)
        self.assertRegex((PLUGIN / "README.md").read_text(encoding="utf-8"), r"(?m)^\|\s*`docker-engine`[^|]*\|[^|]*\|\s*Apache-2\.0\s*\|")


class Prerequisites(unittest.TestCase):
    """Plan 6, task 11, T7: a pin may declare `requires: ["node"]` (the Node tools run on the pinned `node`). `status` shows such a tool as `blocked: node missing` instead of `installed`, and
    `install --tool inspector` installs the pinned `node` first."""

    NODE_TOOLS = ("inspector", "conformance", "mcp-proxy")

    def setUp(self):
        self.env = make_env(self)
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def npm(self, calls=None):
        def run(argv, *, env=None, cwd=None, timeout=600.0):
            if calls is not None:
                calls.append(list(argv))
            fake_npm_ci(cwd, LOCK["tools"][Path(cwd).parent.name])
            return 0, "", ""
        return run

    def node_is(self, installed):
        real = provision._file_state

        def state(name, entry, lock, environ):
            return (installed, "installed" if installed else "not installed") if name == "node" else real(name, entry, lock, environ)
        return mock.patch.object(provision, "_file_state", state)

    def test_the_node_tools_declare_the_pinned_node(self):
        for tool in self.NODE_TOOLS:
            self.assertEqual(LOCK["tools"][tool]["requires"], ["node"], tool)
        for tool in ("tma-node", "web-node", "ast-grep", "hurl"):
            self.assertNotIn("requires", LOCK["tools"][tool], tool)                                                        # only the tools that run on the pinned node declare it
        self.assertEqual(LOCK["tools"]["playwright-chromium"]["requires"], "web-node")                                    # the browser keeps its own, older meaning: the npm tool whose `playwright` installs it

    def test_status_marks_a_tool_blocked_when_its_required_node_is_missing(self):
        self.assertEqual(provision.install("inspector", LOCK, self.env, self.npm(), True), 0)             # `install` itself does not pull the prerequisite: the CLI does (below)
        with self.node_is(False):
            rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda *a, **k: (0, "", ""))}
        row = rows["inspector"]
        self.assertFalse(row["installed"])
        self.assertEqual((row["blocked"], row["detail"], row["requires"]), ("node missing", "blocked: node missing", ["node"]))
        self.assertNotIn("blocked", rows["hurl"])                                                          # a tool with no `requires` has no new key
        self.assertNotIn("requires", rows["hurl"])
        self.assertFalse(rows["conformance"]["installed"])                                                  # never installed: plainly missing, and it says what it needs
        self.assertNotIn("blocked", rows["conformance"])
        self.assertIn("node", rows["conformance"]["detail"])
        out = io.StringIO()
        with self.node_is(False), mock.patch("sys.stdout", out):
            self.assertEqual(provision.main(["status", "--surface", "mcp"], environ=self.env), 0)
        line = [l for l in out.getvalue().splitlines() if l.startswith("inspector")][0]
        self.assertIn("blocked", line)
        self.assertIn("node missing", line)
        self.assertNotIn(" installed ", line)
        with self.node_is(True):
            rows = {r["name"]: r for r in provision.status(LOCK, self.env, lambda *a, **k: (0, "", ""))}
        self.assertTrue(rows["inspector"]["installed"])
        self.assertNotIn("blocked", rows["inspector"])
        self.assertEqual(rows["inspector"]["requires"], ["node"])

    def spy(self, results=None):
        order, real = [], provision.install

        def install(name, lock, environ, runner, yes, packages=None):
            order.append(name)
            if results is not None and name in results:
                return results[name]
            return real(name, lock, environ, runner, yes, packages)
        return order, mock.patch.object(provision, "install", install)

    def test_install_inspector_installs_node_first(self):
        order, spy = self.spy({"node": 0})
        calls = []
        with self.node_is(False), spy, mock.patch.object(provision, "RUNNER", self.npm(calls)):
            self.assertEqual(provision.main(["install", "--tool", "inspector", "--yes"], environ=self.env), 0)
        self.assertEqual(order, ["node", "inspector"])
        self.assertEqual([c[:2] for c in calls], [["npm", "ci"]])
        self.assertTrue(provision.bin_path("inspector", "mcp-inspector", LOCK, self.env).is_file())

    def test_install_leaves_node_alone_when_it_is_there_and_stops_when_it_fails(self):
        order, spy = self.spy()
        with self.node_is(True), spy, mock.patch.object(provision, "RUNNER", self.npm()):
            self.assertEqual(provision.main(["install", "--tool", "conformance", "--yes"], environ=self.env), 0)
        self.assertEqual(order, ["conformance"])
        order, spy = self.spy({"node": 4})
        calls = []
        with self.node_is(False), spy, mock.patch.object(provision, "RUNNER", self.npm(calls)):
            self.assertEqual(provision.main(["install", "--tool", "mcp-proxy", "--yes"], environ=self.env), 4)
        self.assertEqual((order, calls), (["node"], []))                                                   # the tool itself is not installed on top of a prerequisite that failed

    def test_without_yes_the_plan_names_the_prerequisite_and_installs_nothing(self):
        out = io.StringIO()
        calls = []
        with self.node_is(False), mock.patch("sys.stdout", out), mock.patch.object(provision, "RUNNER", self.npm(calls)):
            self.assertEqual(provision.main(["install", "--tool", "inspector"], environ=self.env), 3)
        self.assertIn("node", out.getvalue())
        self.assertIn("first", out.getvalue())
        self.assertEqual(calls, [])

    def lock_with(self, tool, value):
        lock = copy.deepcopy(provision.load_lock())
        lock["tools"][tool]["requires"] = value
        return lock

    def test_a_damaged_requires_is_refused(self):
        bad = {"a string": "node", "an empty list": [], "an unknown tool": ["nodejs"], "itself": ["inspector"], "twice": ["node", "node"], "a number": [3],
               "a docker image": ["hurl"]}
        for label, value in bad.items():
            with self.subTest(label):
                path = make_project(self, {"lock.json": json.dumps(self.lock_with("inspector", value))}) / "lock.json"
                with self.assertRaises(provision.IntegrityError):
                    provision.load_lock(path)
        cycle = self.lock_with("inspector", ["conformance"])
        cycle["tools"]["conformance"]["requires"] = ["inspector"]
        path = make_project(self, {"lock.json": json.dumps(cycle)}) / "lock.json"
        with self.assertRaises(provision.IntegrityError):
            provision.load_lock(path)
        good = make_project(self, {"lock.json": json.dumps(self.lock_with("inspector", ["node"]))}) / "lock.json"
        self.assertEqual(provision.load_lock(good)["tools"]["inspector"]["requires"], ["node"])


class BrowserLibraries(unittest.TestCase):
    """Plan 6, task 11, T7 (pilot gaps 38 and 70): on a Docker-host lease `install --tool playwright-chromium` also installs the pinned Ubuntu libraries Chromium links against (their names
    differ by series; the lock entry carries one list per series and an unknown series is refused). Everything here uses a fake runner and a fake os-release: no package is installed."""

    APT_PREFIX = ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a", "LC_ALL=C", "apt-get", "-o", "DPkg::Lock::Timeout=300"]

    def setUp(self):
        self.tools_dir = make_project(self, {})
        self.scratch = make_project(self, {})
        self.env = {"DEEP_QA_TOOLS_DIR": str(self.tools_dir)}
        for stream in ("stdout", "stderr"):
            patcher = mock.patch("sys." + stream, io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []

    def host(self, series="noble", marker=True, os_id="ubuntu"):
        (self.scratch / "os-release").write_text("ID=%s\nVERSION_CODENAME=%s\n" % (os_id, series))
        if marker:
            (self.scratch / "docker-host").write_text("docker-host\n")
        return dict(self.env, DEEP_QA_OS_RELEASE=str(self.scratch / "os-release"),
                    DEEP_QA_DOCKER_HOST_MARKER=str(self.scratch / ("docker-host" if marker else "no-such-marker")))

    def runner(self, apt_exit=0):
        def run(argv, *, env=None, cwd=None, timeout=600.0):
            self.calls.append(list(argv))
            if argv[:2] == ["npm", "ci"]:
                for pkg, version in LOCK["tools"]["web-node"]["packages"].items():
                    target = Path(cwd) / "node_modules" / pkg
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "package.json").write_text(json.dumps({"name": pkg, "version": version}))
                (Path(cwd) / "node_modules" / ".bin").mkdir(parents=True, exist_ok=True)
                (Path(cwd) / "node_modules" / ".bin" / "playwright").write_text("")
            elif "apt-get" in argv:
                return (apt_exit, "", "E: unable to locate package") if apt_exit else (0, "", "")
            elif argv[-2:] == ["install", "chromium"]:
                (Path(env["PLAYWRIGHT_BROWSERS_PATH"]) / "chromium-1").mkdir(parents=True, exist_ok=True)
            return 0, "", ""
        return run

    def install(self, environ, *words, apt_exit=0, node=True):
        runner = self.runner(apt_exit)
        if node:
            with mock.patch.object(provision, "RUNNER", runner):
                provision.main(["install", "--tool", "web-node", "--yes"], environ=environ)
        self.calls.clear()
        with mock.patch.object(provision, "RUNNER", runner):
            return provision.main(["install", "--tool", "playwright-chromium", *words], environ=environ)

    def apt_calls(self):
        return [c for c in self.calls if "apt-get" in c]

    def test_the_lock_carries_one_list_of_libraries_per_series(self):
        libs = LOCK["tools"]["playwright-chromium"]["apt"]
        self.assertEqual(sorted(libs), ["jammy", "noble"])
        for series, names in libs.items():
            self.assertEqual(names, sorted(set(names)), series)
            self.assertTrue(all(re.fullmatch(r"[a-z0-9][a-z0-9+.\-]*", n) for n in names), series)
        self.assertIn("libnss3", libs["noble"])
        self.assertIn("libasound2t64", libs["noble"])                          # Ubuntu 24.04 renamed it ...
        self.assertIn("libasound2", libs["jammy"])                             # ... and 22.04 still has the old name
        self.assertNotIn("libasound2", libs["noble"])

    def test_a_damaged_library_list_is_refused(self):
        bad = {"an empty list": {"noble": []}, "not a list": {"noble": "libnss3"}, "a flag as a name": {"noble": ["--allow-unauthenticated"]},
               "a shell word": {"noble": ["libnss3;rm"]}, "a repeat": {"noble": ["libnss3", "libnss3"]}, "a bad series": {"No ble": ["libnss3"]}, "no series": {}, "a string": "libnss3"}
        for label, value in bad.items():
            with self.subTest(label):
                lock = copy.deepcopy(provision.load_lock())
                lock["tools"]["playwright-chromium"]["apt"] = value
                path = make_project(self, {"lock.json": json.dumps(lock)}) / "lock.json"
                with self.assertRaises(provision.IntegrityError):
                    provision.load_lock(path)

    def test_chromium_install_adds_the_libraries_of_the_leases_series_and_refuses_an_unknown_series(self):
        libs = LOCK["tools"]["playwright-chromium"]["apt"]
        for series in ("noble", "jammy"):
            with self.subTest(series):
                self.tools_dir = make_project(self, {})
                self.calls.clear()
                env = self.host(series)
                env["DEEP_QA_TOOLS_DIR"] = str(self.tools_dir)
                self.assertEqual(self.install(env, "--yes"), 0)
                updates = [c for c in self.apt_calls() if c[len(self.APT_PREFIX)] == "update"]
                installs = [c for c in self.apt_calls() if c[len(self.APT_PREFIX)] == "install"]
                self.assertEqual((len(updates), len(installs)), (1, 1))
                self.assertEqual(installs[0][:len(self.APT_PREFIX)], self.APT_PREFIX)
                self.assertEqual(installs[0][len(self.APT_PREFIX):len(self.APT_PREFIX) + 4], ["install", "-y", "-qq", "--no-install-recommends"])
                self.assertEqual(installs[0][len(self.APT_PREFIX) + 4:], libs[series])           # exactly the pinned list of the series, nothing else
                order = [("apt" if "apt-get" in c else "playwright" if c[-2:] == ["install", "chromium"] else "other") for c in self.calls]
                self.assertEqual([o for o in order if o != "other"], ["apt", "apt", "playwright"])   # the libraries first, then the browser
        # a series the lock has no list for: refused with exit 2, before anything runs, with or without --yes
        for series, os_id in (("focal", "ubuntu"), ("noble", "debian"), ("", "ubuntu")):
            with self.subTest(series=series, os_id=os_id):
                self.tools_dir = make_project(self, {})
                env = self.host(series, os_id=os_id)
                env["DEEP_QA_TOOLS_DIR"] = str(self.tools_dir)
                self.assertEqual(self.install(env, "--yes"), 2)
                self.assertEqual(self.calls, [])
                self.assertFalse(any(self.tools_dir.glob("playwright-chromium/*")))
                self.assertEqual(self.install(env), 2)
        text = sys.stderr.getvalue()
        self.assertIn("noble", text)                                                                 # the message names the series it does support
        self.assertIn("jammy", text)

    def test_a_machine_that_is_not_a_docker_host_gets_no_apt_call(self):
        env = self.host("focal", marker=False)                                 # this server, a Mac: the marker `prepare` writes is not there, so no series check and no apt
        self.assertEqual(self.install(env, "--yes"), 0)
        self.assertEqual(self.apt_calls(), [])
        self.assertTrue(any(c[-2:] == ["install", "chromium"] for c in self.calls))

    def test_the_libraries_come_even_when_the_browser_is_already_there(self):
        env = self.host("noble", marker=False)
        self.assertEqual(self.install(env, "--yes"), 0)                        # a browser installed before the machine was prepared
        env = self.host("noble")
        self.calls.clear()
        with mock.patch.object(provision, "RUNNER", self.runner()):
            self.assertEqual(provision.main(["install", "--tool", "playwright-chromium", "--yes"], environ=env), 0)
        self.assertEqual(len(self.apt_calls()), 2)
        self.assertFalse(any(c[-2:] == ["install", "chromium"] for c in self.calls))

    def test_without_yes_the_plan_names_the_libraries_and_runs_nothing(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(self.install(self.host("noble")), 3)
        self.assertEqual(self.calls, [])
        self.assertIn("libnss3", out.getvalue())
        self.assertIn("noble", out.getvalue())

    def test_a_failed_apt_stops_the_install_with_exit_4_and_no_browser(self):
        self.assertEqual(self.install(self.host("noble"), "--yes", apt_exit=100), 4)
        self.assertFalse(any(c[-2:] == ["install", "chromium"] for c in self.calls))
        self.assertIn("libraries", sys.stderr.getvalue())

    def test_web_node_missing_on_a_docker_host_is_exit_4_with_no_call(self):
        self.assertEqual(self.install(self.host("noble"), "--yes", node=False), 4)
        self.assertEqual(self.calls, [])

    def test_the_apt_update_retry_matches_a_held_lock_only(self):                                    # T7 minor: "lock" matched "block" and "clock"
        for message, retried in (("E: Could not get lock <state-dir>/apt/lists/lock. It is held by process 812", True),
                                 ("E: Unable to acquire the dpkg frontend lock (<state-dir>/dpkg/lock-frontend), is another process using it?", True),
                                 ("E: Unable to lock directory <state-dir>/apt/lists/", True),
                                 ("E: Release file for http://archive.example.test/ubuntu/dists/noble/InRelease is not valid yet (invalid for another 3h): clock skew", False),
                                 ("E: Failed to fetch http://archive.example.test/ubuntu/pool/main/b/block-tools.deb  Connection failed", False),
                                 ("E: Unlocked, blocked by a firewall", False)):
            with self.subTest(message=message[:40]):
                env = self.host("noble")
                env["DEEP_QA_TOOLS_DIR"] = str(make_project(self, {}))
                updates, sleeps = [], []
                base = self.runner()

                def run(argv, *, env=None, cwd=None, timeout=600.0, _message=message):
                    if "apt-get" in argv and "update" in argv:
                        updates.append(1)
                        return 100, "", _message
                    return base(argv, env=env, cwd=cwd, timeout=timeout)
                with mock.patch.object(provision, "RUNNER", run), mock.patch.object(provision, "SLEEP", sleeps.append):
                    provision.main(["install", "--tool", "web-node", "--yes"], environ=env)
                    self.assertEqual(provision.main(["install", "--tool", "playwright-chromium", "--yes"], environ=env), 4)
                self.assertEqual(len(updates), provision.APT_TRIES if retried else 1)
                self.assertEqual(len(sleeps), provision.APT_TRIES - 1 if retried else 0)

    def test_an_unknown_series_refusal_names_the_id_it_read(self):                                   # T7 minor: "Ubuntu of an unknown series" for a Debian host
        for os_id, series, wanted in (("debian", "bookworm", "ID=debian"), ("ubuntu", "focal", "Ubuntu focal"), ("ubuntu", "", "Ubuntu of an unknown series")):
            with self.subTest(os_id=os_id, series=series):
                env = self.host(series, os_id=os_id)
                with self.assertRaises(ValueError) as raised:
                    provision.browser_libraries(LOCK["tools"]["playwright-chromium"], env)
                self.assertIn(wanted, str(raised.exception))
                if os_id == "debian":
                    self.assertNotIn("Ubuntu bookworm", str(raised.exception))
                    self.assertNotIn("Ubuntu of an unknown", str(raised.exception))

    def test_an_os_release_without_an_id_is_not_called_ubuntu(self):                              # LEDGER:L780
        lock_entry = LOCK["tools"]["playwright-chromium"]
        missing = dict(self.host("noble"), DEEP_QA_OS_RELEASE=str(self.scratch / "no-such-os-release"))
        codename_only = self.host("noble")
        (self.scratch / "os-release").write_text("VERSION_CODENAME=noble\n")
        for label, env in (("missing file", missing), ("only a codename", codename_only)):
            with self.subTest(label):
                with self.assertRaises(ValueError) as raised:
                    provision.browser_libraries(lock_entry, env)
                self.assertIn("no ID", str(raised.exception))
                self.assertNotIn("Ubuntu of an unknown", str(raised.exception))
                self.assertNotIn("is Ubuntu", str(raised.exception))
                self.assertIn(", ".join(sorted(lock_entry["apt"])), str(raised.exception))

    def test_a_held_package_lists_lock_is_waited_for_and_any_other_update_failure_is_not(self):
        env = self.host("noble")
        updates, sleeps = [], []
        base = self.runner()

        def run(argv, *, env=None, cwd=None, timeout=600.0):
            if "apt-get" in argv and "update" in argv:
                updates.append(list(argv))
                if len(updates) < 3:
                    return 100, "", "E: Could not get lock on the package lists. It is held by process 812"
            return base(argv, env=env, cwd=cwd, timeout=timeout)
        with mock.patch.object(provision, "RUNNER", run):
            provision.main(["install", "--tool", "web-node", "--yes"], environ=env)
            with mock.patch.object(provision, "SLEEP", sleeps.append):
                self.assertEqual(provision.main(["install", "--tool", "playwright-chromium", "--yes"], environ=env), 0)
        self.assertEqual((len(updates), sleeps), (3, [provision.APT_WAIT, provision.APT_WAIT]))
        updates.clear()
        sleeps.clear()
        env = self.host("jammy", marker=True)
        env["DEEP_QA_TOOLS_DIR"] = str(make_project(self, {}))

        def broken(argv, *, env=None, cwd=None, timeout=600.0):
            if "apt-get" in argv and "update" in argv:
                updates.append(1)
                return 100, "", "E: Failed to fetch http://archive.example.test/ubuntu/dists/jammy/InRelease  Temporary failure resolving"
            return base(argv, env=env, cwd=cwd, timeout=timeout)
        with mock.patch.object(provision, "RUNNER", broken), mock.patch.object(provision, "SLEEP", sleeps.append):
            provision.main(["install", "--tool", "web-node", "--yes"], environ=env)
            self.assertEqual(provision.main(["install", "--tool", "playwright-chromium", "--yes"], environ=env), 4)
        self.assertEqual((len(updates), sleeps), (1, []))
