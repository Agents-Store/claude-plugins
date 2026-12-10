from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import re
import tarfile
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import tools

LOCK = provision.load_lock()
PINNED = {"web-node": "1.65.2", "ast-grep": "0.51.3", "mitmproxy2swagger": "0.15.0", "schemathesis": "4.34.4",
          "noir": "1.5.0", "osv-scanner": "2.7.1", "syft": "1.57.2", "trivy": "0.69.3", "zizmor": "1.33.1",
          "betterleaks": "1.10.1", "trufflehog": "3.100.1", "hurl": "8.1.0", "opengrep": "2.1.0", "cats": "15.6.0",
          "zap": "2.17.1", "nuclei": "3.11.1", "nuclei-templates": "10.5.4", "dalfox": "3.3.0"}
NEW_SCRIPTS = ("provision", "sandbox", "compose_read", "forwarder", "publish", "totp", "secret_file", "app_model", "flows", "codify", "origins",
               "pw_project", "pw_results", "heal_check", "api_cmd", "api_results", "static_scan", "static_import", "zap_cmd", "dast_import", "nuclei_cmd", "dast_cmd")
RUN = "20261204-101500-a1b2"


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
                    self.assertTrue(e["assets"][key]["url"].startswith("https://github.com/"), name)

    def test_nuclei_is_a_pinned_image_and_its_templates_a_pinned_archive(self):
        nuclei, templates = LOCK["tools"]["nuclei"], LOCK["tools"]["nuclei-templates"]
        self.assertEqual((nuclei["source"], nuclei["class"], nuclei["license"]), ("docker", "active-scan", "MIT"))
        self.assertEqual(provision.image_ref("nuclei", LOCK),
                         "projectdiscovery/nuclei@sha256:582d5546902e67052097cb2d07296c642d50a1afc5e44623cb038845df9a32eb")
        self.assertTrue(nuclei["home"].startswith("/") and not nuclei["home"].startswith("/" + "home"))   # the gate refuses a path in a home folder
        self.assertEqual((templates["source"], templates["class"], templates["extract"]), ("release", None, True))
        first, second = (templates["assets"][key] for key in provision.PLATFORM_KEYS)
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
        self.assertEqual(grep["packages"]["node_modules/@ast-grep/cli"]["version"], "0.51.3")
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
                self.assertIn(e["source"], ("docker", "release"), name)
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
        for key in provision.PLATFORM_KEYS:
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
        installs = [(argv, env) for argv, env in seen if argv[0] in ("npm", str(uv)) or "install" in argv]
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
        for name in ("zap", "nuclei", "dalfox", "squid", "hurl", "python-slim", "debian-slim", "yq", "schemathesis"):
            self.assertEqual((rows[name]["installed"], rows[name]["detail"]), (True, "image present"), name)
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
                         Path("/tmp/dq/syft/1.57.2"))


class Hardening(unittest.TestCase):
    def test_docker_argv_is_hardened(self):
        argv = provision.docker_argv("noir", ["noir", "scan", "/src"], lock=LOCK,
                                     mounts=[provision.Mount(Path("/tmp/src"), "/src", "ro")], env_names=["DQ_AUTH"])
        joined = " ".join(argv)
        for part in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                     "-e DO_NOT_TRACK=1", "-e DQ_AUTH", "/tmp/src:/src:ro", provision.image_ref("noir", LOCK),
                     "--pull never", "--rm", "--pids-limit 512", "--memory 4g", "--memory-swap 4g", "--cpus 4",
                     "--tmpfs /tmp:rw,noexec,nosuid,size=512m"):
            self.assertIn(part, joined)
        self.assertNotIn("DQ_AUTH=", joined)
        self.assertEqual(argv[-3:], ["noir", "scan", "/src"])
        for bad in (dict(network="host"), dict(mounts=[provision.Mount(Path("/tmp/docker.sock"), "/s", "ro")]),
                    dict(env_names=["A=b"]), dict(mounts=[provision.Mount(Path("/"), "/s", "ro")]),
                    dict(mounts=[provision.Mount(Path("/tmp/x"), "/s", "rwx")]), dict(env_names=["lower"])):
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
        for src in (at("runner"), at("running", "x"), "/tmp/dev", "/tmp/proc", at("var", "runtime"), "/tmp/sys",
                    "/tmp/a/../b"):
            provision._check_mount(provision.Mount(Path(src), "/x", "ro"))
        with self.assertRaises(ValueError):                       # docker_argv applies the same check
            provision.docker_argv("syft", [], lock=LOCK, mounts=[provision.Mount(Path("/tmp/../" + "run"), "/x", "ro")])

    def test_a_link_into_a_system_folder_is_refused(self):
        folder = make_project(self, {})
        link = folder / "to-proc"
        link.symlink_to("/proc")
        with self.assertRaises(ValueError):
            provision._check_mount(provision.Mount(link, "/x", "ro"))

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
        for mode in ("ro", "rw"):
            argv = provision.docker_argv("noir", [], lock=LOCK, mounts=[provision.Mount(Path("/tmp/src"), "/s", mode)])
            self.assertIn("/tmp/src:/s:" + mode, argv)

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
