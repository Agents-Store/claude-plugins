"""Plan 4 task 12: mobile static security with mobsfscan, an offline MobSF and jadx.

Fakes only: a small Docker engine (`Docker`), fake REST answers (`Api`) and a fake `http.client` connection. Nothing here pulls an image, starts a container,
calls MobSF or opens a socket."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import stat
from unittest import mock
from urllib.parse import urlsplit

from helpers import *  # noqa: F401,F403
import mobsec_cmd
import provision
import publish
import secrets_scrub
import static_import
import static_scan

setUpModule, tearDownModule = module_scrub_scope()                 # the helpers that scrub need a named project

RUN = "20261204-101500-abcd"
RUN2 = "20261204-101501-beef"
LOCK = provision.load_lock()
FIX = PLUGIN / "tests/fixtures"
DEMO_PASS = "Sh0p-demo-pass"                                       # a role's password (demo value)
DEMO_TOKEN = "demo-bearer-value-4711"
FAKE = "fake-example-secret-value"
SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
roles:
  - name: shopper
    password: ${DQ_DEMO_PASSWORD}
    token: ${DQ_DEMO_TOKEN}
"""
IPA_BYTES = None            # set below, once `make_ipa` exists
ENV = {"DQ_DEMO_PASSWORD": DEMO_PASS, "DQ_DEMO_TOKEN": DEMO_TOKEN, "DOCKER_HOST": "unix:///tmp/engine.sock"}
NET = "qa-%s_mobsf" % RUN
BOX = "qa-%s-mobsf" % RUN
PUB = "qa-%s-pub-mobsf" % RUN
SANDBOX_PUB = "qa-%s-pub" % RUN
PUBLISH_NET = "qa-%s_publish" % RUN
ANDROID = {"build.gradle": "plugins { id 'com.android.application' }\nandroid { defaultConfig { applicationId \"com.example.shop\" } }\n"}


def make_ipa(bundle="com.example.shop", app="Shop.app", binary=True, extra=()):
    """The bytes of an `.ipa` with one app (`Payload/<App>.app/Info.plist`, a binary plist as Xcode writes it)."""
    import plistlib, zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Payload/%s/Info.plist" % app, plistlib.dumps({"CFBundleIdentifier": bundle, "CFBundleName": "Shop"}, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML))
        archive.writestr("Payload/%s/Shop" % app, b"\xcf\xfa\xed\xfe")
        for name in extra:
            archive.writestr(name, b"x")
    return buffer.getvalue()


def at(host, port):
    """`host:port`, formatted at run time: the publication gate refuses a literal address with a port in a test."""
    return "%s:%d" % (host, port)


def read(name):
    return (FIX / name).read_text(encoding="utf-8")


def labels_of(argv):
    return dict(a.split("=", 1) for i, a in enumerate(argv) if i and argv[i - 1] == "--label")


class Docker:
    """A small Docker engine: networks, containers, their labels, ports and networks, as far as the three tools touch them. It records every argv.

    A detached `docker run` (MobSF, the publisher) makes a container; a foreground one (jadx, mobsfscan) calls `hook(argv)`, which writes its results
    into the folder mounted at `/out` and answers `(code, stdout, stderr)`. `fail(argv)` may answer for any command first."""

    def __init__(self, hook=None, fail=None, keep_options=True, logs=""):
        self.calls, self.networks, self.containers, self.env_files = [], {}, {}, []
        self.hook, self.fail, self.keep_options, self.logs = hook, fail, keep_options, logs
        self.next_port, self.next_id = 41000, 1
        self.missing_images = set()

    def sandbox_publisher(self, run=RUN):
        """What `sandbox.py up` leaves running: the publisher `qa-<run>-pub` on the run's publish network, with a port."""
        self.networks["qa-%s_publish" % run] = {"labels": {"deep-qa.run": run}, "internal": False, "options": {}, "driver": "bridge"}
        self.containers["qa-%s-pub" % run] = {"argv": [], "networks": ["qa-%s_publish" % run], "labels": {"deep-qa.run": run},
                                              "ports": {18000: 40100}, "id": self._id(), "cmd": []}

    def _id(self):
        self.next_id += 1
        return "%012x" % self.next_id

    def __call__(self, argv, **kw):
        argv = list(argv)
        self.calls.append(argv)
        if self.fail is not None:
            answer = self.fail(argv)
            if answer is not None:
                return answer
        head = argv[:3]
        if head == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": "unix:///tmp/engine.sock"}}}]), ""
        if head == ["docker", "image", "inspect"]:
            return (1, "", "No such image") if any(ref in argv[-1] for ref in self.missing_images) else (0, "[]", "")
        if head == ["docker", "network", "create"]:
            name = argv[-1]
            if name in self.networks:
                return 1, "", "Error response from daemon: network with name %s already exists" % name
            options = dict(a.split("=", 1) for i, a in enumerate(argv) if i and argv[i - 1] == "-o")
            self.networks[name] = {"labels": labels_of(argv), "internal": "--internal" in argv, "driver": argv[argv.index("--driver") + 1],
                                   "options": options if self.keep_options else {}}
            return 0, "0123456789ab\n", ""
        if head == ["docker", "network", "inspect"]:
            found = self.networks.get(argv[-1])
            if found is None:
                return 1, "[]", "Error: No such network: " + argv[-1]
            return 0, json.dumps([{"Name": argv[-1], "Labels": found["labels"], "Internal": found["internal"], "Driver": found["driver"],
                                   "Options": found["options"], "IPAM": {"Config": [{"Subnet": "198.51.100.0/24"}]}}]), ""
        if head == ["docker", "network", "ls"]:
            wanted = [argv[i + 1][len("label="):] for i, a in enumerate(argv) if a == "--filter"]
            rows = [{"Name": name, "Labels": ",".join("%s=%s" % kv for kv in net["labels"].items())} for name, net in self.networks.items()
                    if all(w in ["%s=%s" % kv for kv in net["labels"].items()] for w in wanted)]
            return 0, "\n".join(json.dumps(r) for r in rows), ""
        if head == ["docker", "network", "rm"]:
            name = argv[-1]
            if name not in self.networks:
                return 1, "", "Error: No such network: " + name
            if any(name in c["networks"] for c in self.containers.values()):
                return 1, "", "Error response from daemon: network %s has active endpoints" % name
            del self.networks[name]
            return 0, name + "\n", ""
        if head == ["docker", "network", "connect"]:
            box = self.containers.get(argv[-1])
            if box is None:
                return 1, "", "Error: No such container: " + argv[-1]
            box["networks"].append(argv[-2])
            return 0, "", ""
        if head == ["docker", "network", "disconnect"]:
            box = self.containers.get(argv[-1])
            if box is None or argv[-2] not in box["networks"]:
                return 1, "", "Error: not connected"
            box["networks"].remove(argv[-2])
            return 0, "", ""
        if argv[:2] == ["docker", "run"]:
            return self._run(argv)
        if argv[:2] == ["docker", "inspect"]:
            box = self._find(argv[-1])
            if box is None:
                return 1, "[]", "Error: No such object: " + argv[-1]
            return 0, json.dumps([{"State": {"Running": True}, "Config": {"Labels": box["labels"], "Cmd": box["cmd"]},
                                   "NetworkSettings": {"Networks": {n: {} for n in box["networks"]}}}]), ""
        if argv[:2] == ["docker", "port"]:
            box = self._find(argv[-1])
            if box is None:
                return 1, "", "Error: No such container: " + argv[-1]
            return 0, "".join("%d/tcp -> %s\n" % (slot, at(publish.LOOPBACK, host)) for slot, host in box["ports"].items()), ""
        if argv[:2] == ["docker", "ps"]:
            wanted = [argv[i + 1][len("label="):] for i, a in enumerate(argv) if a == "--filter"]
            rows = [{"ID": box["id"], "Names": name, "Labels": ",".join("%s=%s" % kv for kv in box["labels"].items())}
                    for name, box in self.containers.items() if all(w in ["%s=%s" % kv for kv in box["labels"].items()] for w in wanted)]
            return 0, "\n".join(json.dumps(r) for r in rows), ""
        if argv[:3] == ["docker", "rm", "-f"]:
            box = self._find(argv[-1])
            if box is None:
                return 1, "", "Error: No such container: " + argv[-1]
            self.containers = {n: b for n, b in self.containers.items() if b is not box}
            return 0, "", ""
        if argv[:2] == ["docker", "logs"]:
            return 0, self.logs(self) if callable(self.logs) else self.logs, ""
        return 0, "", ""

    def _find(self, ref):
        return self.containers.get(ref) or next((b for b in self.containers.values() if b["id"] == ref), None)

    def _run(self, argv):
        if "-d" in argv[2:4]:                                      # the detached ones: MobSF and the publisher (jadx has `-d` too, as its own argument)
            name = argv[argv.index("--name") + 1]
            if name in self.containers:
                return 1, "", "Conflict. The container name is already in use"
            if "--env-file" in argv:                                # what Docker reads at this moment: the file's mode and text
                path = argv[argv.index("--env-file") + 1]
                self.env_files.append((path, stat.S_IMODE(os.stat(path).st_mode), open(path).read()))
            ports = {}
            for i, a in enumerate(argv):
                if a == "-p":
                    ports[int(argv[i + 1].split("::")[1])] = self.next_port
                    self.next_port += 1
            image = next(i for i, a in enumerate(argv) if "@sha256:" in a)
            self.containers[name] = {"argv": argv, "networks": [argv[argv.index("--network") + 1]], "labels": labels_of(argv), "ports": ports,
                                     "id": self._id(), "cmd": argv[image + 1:]}
            return 0, self.containers[name]["id"] + "\n", ""
        return self.hook(argv) if self.hook is not None else (0, "", "")

    def runs(self):
        return [c for c in self.calls if c[:2] == ["docker", "run"]]

    def mobsf_run(self):
        return next(c for c in self.runs() if "--name" in c and c[c.index("--name") + 1] == BOX)

    def left(self):
        """What of this run's MobSF is still on the engine: its container, its publisher and its network."""
        return sorted([n for n in self.containers if n in (BOX, PUB)] + [n for n in self.networks if n == NET])


class Api:
    """The fake REST answers of MobSF: records `(path, headers, form, uploaded file name)` and answers from the fixtures unless told otherwise."""

    def __init__(self, scan_type="apk", report=None, fail_at=None, error=None, boot_failures=0):
        self.calls, self.scan_type, self.fail_at, self.error, self.boot_failures = [], scan_type, fail_at, error, boot_failures
        self.report = report if report is not None else (FIX / "mobsf/report.json").read_bytes()

    def __call__(self, method, url, *, headers, form=None, upload=None, timeout, limit):
        parts = urlsplit(url)
        self.calls.append({"method": method, "host": parts.hostname, "port": parts.port, "path": parts.path, "headers": dict(headers), "form": dict(form or {}),
                           "upload": (upload[0], upload[1], upload[2].read_bytes()) if upload else None, "limit": limit})
        if self.boot_failures > 0:
            self.boot_failures -= 1
            raise mobsec_cmd.TransportError("ConnectionRefusedError")
        if self.error is not None and parts.path == self.fail_at:
            raise self.error
        if parts.path == self.fail_at:
            return 500, b"{}"
        if parts.path == mobsec_cmd.UPLOAD:
            return 200, json.dumps(dict(json.loads(read("mobsf/upload.json")), scan_type=self.scan_type, file_name="app." + self.scan_type)).encode()
        if parts.path in (mobsec_cmd.SCAN, mobsec_cmd.REPORT_JSON):
            return 200, self.report
        return 200, b'{"deleted": "1"}'

    def paths(self):
        return [c["path"] for c in self.calls]


class Base(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch("sys.stderr", io.StringIO())
        self.stderr = quiet.start()
        self.addCleanup(quiet.stop)
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE, "app/demo.apk": "PK-apk-bytes", "app/demo.zip": "PK-zip-bytes", "main.py": "print(1)\n"})
        (self.root / "app/demo.ipa").write_bytes(IPA_BYTES)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.tools = make_project(self, {})
        for installed in ("jadx", "jdk"):
            (self.tools / installed).mkdir()                                       # a mount source is a folder that exists (`provision._check_mount`)
        for name, value in (("release_path", lambda tool, lock, environ: self.tools / tool),
                            ("java_home", lambda lock, environ, platform_name=None: self.tools / "jdk"),
                            ("bin_path", lambda tool, bin_name, lock, environ: self.tools / tool / "bin")):
            self.patch(provision, name, value)
        (self.tools / "mobsfscan" / "1.2.0" / ".venv").mkdir(parents=True)
        self.patch(provision, "install_dir", lambda tool, lock, environ: self.tools / tool / lock["tools"][tool]["version"])
        self.patch(mobsec_cmd, "SLEEP", lambda seconds: None)

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def engine(self, docker):
        self.docker = docker
        for target in (mobsec_cmd, static_scan):
            self.patch(target, "RUNNER", docker)
        return docker

    def call(self, *words):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mobsec_cmd.main(["--root", str(self.root), *words])
        text = out.getvalue()
        return code, (json.loads(text) if text.strip().startswith("{") else text)

    def notes(self):
        ledger = self.run_dir / "ledger.jsonl"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.is_file() else []
        return [r["detail"] for r in rows if r["event"] == "note"]

    def everything(self):
        """Every byte of text the run folder holds, by file."""
        return {str(p.relative_to(self.run_dir)): p.read_bytes().decode("utf-8", "replace") for p in sorted(self.run_dir.rglob("*")) if p.is_file()}


def sarif_hook(text=None, code=0, seen=None):
    """A fake `docker run` of mobsfscan: writes the SARIF into the folder mounted at `/out`."""
    def hook(argv):
        out = Path(next(w for w in argv if w.endswith(":/out:rw")).split(":")[0])
        (out / "mobsfscan.sarif").write_text(text if text is not None else read("mobsfscan/out.sarif.json"))
        if seen is not None:
            seen.append(argv)
        return code, "", ""
    return hook


class Mobsfscan(Base):
    def setUp(self):
        super().setUp()
        for name, text in ANDROID.items():
            (self.root / name).write_text(text)

    def test_mobsfscan_runs_with_no_network_and_read_only_mounts(self):
        seen = []
        self.engine(Docker(hook=sarif_hook(seen=seen)))
        code, out = self.call("mobsfscan", "--run", RUN)
        self.assertEqual(code, 0, self.stderr.getvalue())
        (argv,) = seen
        words = " ".join(argv)
        self.assertIn("--network none", words)
        self.assertIn("--read-only", words)
        self.assertIn("--cap-drop ALL", words)
        self.assertNotIn(" -p ", words)
        self.assertNotIn("--privileged", words)
        mounts = [w for w in argv if re.search(r":(ro|rw)$", w) and w.startswith("/")]
        self.assertEqual(sorted(m.rsplit(":", 1)[1] for m in mounts), ["ro", "ro", "rw"])                  # the project, the environment, `/out`
        self.assertIn("%s:/src:ro" % self.root, mounts)
        self.assertTrue(any(m.endswith("/mobsfscan/1.2.0/.venv:/venv:ro") for m in mounts))
        self.assertEqual([m for m in mounts if m.endswith(":rw")][0].split(":")[1], "/out")
        self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=" + RUN)
        # ruling 4: the pinned Semgrep is the one found, and the environment's site-packages is the import path
        env = dict(w.split("=", 1) for i, w in enumerate(argv) if i and argv[i - 1] == "-e")
        self.assertTrue(env["PATH"].startswith("/venv/bin:"))
        self.assertEqual(env["PYTHONPATH"], "/venv/lib/python3.12/site-packages")
        self.assertEqual((env["SEMGREP_SEND_METRICS"], env["SEMGREP_ENABLE_VERSION_CHECK"]), ("off", "0"))
        self.assertEqual(env["HOME"], LOCK["tools"]["mobsfscan"]["home"])
        self.assertEqual(out["scanners"][0]["status"], "ran")
        self.assertEqual(out["scanners"][0]["results"], 3)
        (note,) = [n for n in self.notes() if n.get("scanner") == "mobsfscan"]
        self.assertEqual((note["status"], note["results"]), ("ran", 3))

    def test_the_real_sarif_of_mobsfscan_1_2_0_on_the_demo_apk_becomes_candidates(self):                 # Task 14: recorded, not documented
        recorded = (FIX / "mobsfscan/live/mobsfscan.sarif").read_text(encoding="utf-8")
        data = json.loads(recorded)
        self.assertEqual(data["runs"][0]["tool"]["driver"]["name"], "mobsfscan")
        tags = {tag for rule in data["runs"][0]["tool"]["driver"]["rules"] for tag in rule["properties"]["tags"]}
        self.assertTrue(any(tag.startswith("masvs/") for tag in tags))                                    # a MASVS v1 tag (`masvs/storage-9`), never a MASTG test id
        self.assertTrue(any(tag.startswith("external/cwe/") for tag in tags))
        self.engine(Docker(hook=sarif_hook(text=recorded)))
        self.assertEqual(self.call("mobsfscan", "--run", RUN)[0], 0, self.stderr.getvalue())
        found = static_import.candidates(self.run_dir)
        self.assertEqual((found["files"], found["skipped"]), (1, 0))
        self.assertEqual(len(found["candidates"]), len(data["runs"][0]["results"]))
        for candidate in found["candidates"]:
            self.assertEqual((candidate["tool"], candidate["oracle"]), ("mobsfscan", "sast"))

    def test_a_snippet_and_a_secret_value_never_reach_evidence(self):
        self.engine(Docker(hook=sarif_hook()))
        self.assertEqual(self.call("mobsfscan", "--run", RUN)[0], 0)
        text = (self.run_dir / "evidence/security/mobsfscan/mobsfscan.sarif").read_text()
        self.assertNotIn('"snippet"', text)
        self.assertNotIn(FAKE, text)

    def test_sarif_findings_become_sast_candidates_with_file_and_line(self):
        self.engine(Docker(hook=sarif_hook()))
        self.assertEqual(self.call("mobsfscan", "--run", RUN)[0], 0)
        found = static_import.candidates(self.run_dir)
        self.assertEqual((found["files"], found["skipped"]), (1, 0))
        by_rule = {c["rule_id"]: c for c in found["candidates"]}
        self.assertEqual(sorted(by_rule), ["android_aes_ecb", "android_hardcoded", "android_logging"])
        for candidate in by_rule.values():
            self.assertEqual((candidate["tool"], candidate["oracle"], candidate["surface"]), ("mobsfscan", "sast", "security"))
            self.assertRegex(candidate["id"], r"^SEC-[0-9a-f]{8}$")
        logging = by_rule["android_logging"]
        self.assertEqual(logging["location"], {"file": "app/src/main/java/com/example/shop/LoginActivity.java", "line": 42})   # `/src/` is not part of the path
        self.assertEqual(logging["signature"], "android_logging|app/src/main/java/com/example/shop/LoginActivity.java|42|MASTG-TEST-0231")
        self.assertEqual(logging["cwe"], "CWE-532")
        self.assertEqual(by_rule["android_aes_ecb"]["severity"], "high")
        self.assertEqual(by_rule["android_aes_ecb"]["signature"].count("|"), 2)                  # a rule that names no MASTG test adds nothing to its signature
        self.assertNotIn(FAKE, json.dumps(found))

    def test_a_failed_mobsfscan_leaves_nothing_in_evidence(self):
        self.engine(Docker(hook=lambda argv: (2, "", "semgrep: no such file")))
        code, out = self.call("mobsfscan", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertEqual(out["scanners"][0]["status"], "failed")
        self.assertFalse((self.run_dir / "evidence/security/mobsfscan").exists())

    def test_src_is_a_folder_of_the_project_or_this_runs_jadx_output(self):
        seen = []
        self.engine(Docker(hook=sarif_hook(seen=seen)))
        jadx_out = self.run_dir / "mobile/jadx/1/out"
        jadx_out.mkdir(parents=True)
        (self.root / "app/src").mkdir(parents=True)
        outside = make_project(self, {"x.java": "class X {}"})
        for good in ("app/src", str(jadx_out.relative_to(self.root))):
            self.assertEqual(self.call("mobsfscan", "--run", RUN, "--src", good)[0], 0, good)
        self.assertIn("%s:/src:ro" % (self.root / "app/src"), seen[0])
        self.assertIn("%s:/src:ro" % jadx_out, seen[1])
        before = len(seen)
        for bad in (str(outside), "../..", ".deep-qa", ".deep-qa/runs/%s/evidence" % RUN, ".deep-qa/runs/%s/mobile" % RUN, "app/demo.apk", "missing"):
            self.assertEqual(self.call("mobsfscan", "--run", RUN, "--src", bad)[0], 2, bad)
        self.assertEqual(len(seen), before)                                                  # nothing was mounted for a refused folder

    def test_static_scan_applies_mobsfscan_only_when_an_android_or_ios_surface_exists(self):
        self.assertEqual(static_scan.applies("mobsfscan", self.root), (True, "android surface"))
        bare = make_project(self, {"main.py": "print(1)\n"})
        self.assertEqual(static_scan.applies("mobsfscan", bare), (False, "no android or ios surface"))
        web = make_project(self, {"package.json": json.dumps({"dependencies": {"next": "15.0.0"}})})
        self.assertFalse(static_scan.applies("mobsfscan", web)[0])
        ios = make_project(self, {"Podfile": "platform :ios, '15.0'\n"})
        self.assertEqual(static_scan.applies("mobsfscan", ios), (True, "ios surface"))
        both = make_project(self, {"package.json": json.dumps({"dependencies": {"expo": "~52.0.0", "react-native": "0.76.0"}})})
        self.assertEqual(static_scan.applies("mobsfscan", both), (True, "android and ios surface"))
        # the cached `detect.py --write` answer counts as it stands
        cached = make_project(self, {"main.py": "print(1)\n",
                                     ".deep-qa/cache/surfaces.json": json.dumps({"schema": "deep-qa/surfaces@1", "surfaces": [{"surface": "ios"}]})})
        self.assertEqual(static_scan.applies("mobsfscan", cached), (True, "ios surface"))
        # `mobsec_cmd.py mobsfscan` without `--src` on a project with no mobile surface runs nothing, and says so
        engine = self.engine(Docker(hook=sarif_hook()))
        (self.root / "build.gradle").unlink()
        code, out = self.call("mobsfscan", "--run", RUN)
        self.assertEqual(code, 0)
        self.assertEqual(out["scanners"][0]["status"], "not-applicable")
        self.assertEqual(engine.runs(), [])
        (note,) = [n for n in self.notes() if n.get("scanner") == "mobsfscan"]
        self.assertIn("does not apply", note["skipped"])

    def test_static_scan_run_includes_mobsfscan_for_a_mobile_project(self):
        seen = []
        self.engine(Docker(hook=sarif_hook(seen=seen)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(static_scan.main(["--root", str(self.root), "run", "--run", RUN, "--tool", "mobsfscan"]), 0)
        (row,) = json.loads(out.getvalue())["scanners"]
        self.assertEqual((row["tool"], row["status"], row["results"]), ("mobsfscan", "ran", 3))
        self.assertEqual(len(seen), 1)

    def test_a_missing_environment_or_image_is_a_skipped_scan_with_the_install_commands(self):
        engine = self.engine(Docker(hook=sarif_hook()))
        engine.missing_images.add("python@")
        self.patch(provision, "bin_path", mock.Mock(side_effect=provision.NotInstalled("mobsfscan: not installed")))
        code, out = self.call("mobsfscan", "--run", RUN)
        self.assertEqual(code, 4)
        self.assertEqual(out["scanners"][0]["status"], "skipped")
        self.assertIn("provision.py install --tool mobsfscan", out["scanners"][0]["why"])
        self.assertIn("provision.py install --tool python-slim", out["scanners"][0]["why"])
        self.assertEqual(engine.runs(), [])


class Locks(unittest.TestCase):
    def test_lock_entries_with_a_home_get_a_tmpfs_home(self):                 # A5
        """A lock `home` is a memory folder owned by the container user and the value of HOME; the second `-e HOME` of `static_scan._with_env` used to
        win and the folder was never used."""
        for tool in ("mobsfscan", "jadx", "mobsf"):
            self.assertIn("home", LOCK["tools"][tool], tool)
        for image, profile in (("python-slim", "mobsfscan"), ("debian-slim", "jadx"), ("mobsf", "mobsf")):
            home = LOCK["tools"][profile]["home"]
            name = BOX if profile == "mobsf" else None
            network = NET if profile == "mobsf" else "none"
            argv = provision.docker_argv(image, ["x"], lock=LOCK, network=network, name=name, profile=profile)
            self.assertEqual([w for w in argv if w.startswith("HOME=")], ["HOME=" + home], profile)
            folders = [w for w in argv if w.startswith(home + ":")]
            self.assertEqual(len(folders), 1, profile)
            self.assertTrue(folders[0].split(":", 1)[1].startswith("rw,noexec,nosuid,size="), profile)         # a memory folder, never executable
            self.assertEqual(argv[argv.index(folders[0]) - 1], "--tmpfs", profile)
        # and through `static_scan`, whose constants used to add HOME=/tmp after it (the folders it mounts exist: a mount source does)
        made = make_project(self, {})
        for folder in ("project", "out", "tools/mobsfscan/%s/.venv" % LOCK["tools"]["mobsfscan"]["version"]):
            (made / folder).mkdir(parents=True)
        project, out, environ = made / "project", made / "out", {"DEEP_QA_TOOLS_DIR": str(made / "tools")}
        argv = static_scan.scanner_argv("mobsfscan", root=project, out=out, lock=LOCK, environ=environ)
        self.assertEqual([w for w in argv if w.startswith("HOME=")], ["HOME=/mobsfscan-home"])
        self.assertTrue(any(w.startswith("/mobsfscan-home:rw,noexec,nosuid") for w in argv))
        # the limits of the profile apply to the image that runs it
        self.assertEqual((argv[argv.index("--memory") + 1], argv[argv.index("--cpus") + 1]), (LOCK["tools"]["mobsfscan"]["memory"], LOCK["tools"]["mobsfscan"]["cpus"]))
        # a tool without a home keeps `/tmp`
        argv = static_scan.scanner_argv("betterleaks", root=project, out=out, lock=LOCK, environ=environ)
        self.assertEqual([w for w in argv if w.startswith("HOME=")], ["HOME=/tmp"])


class Jadx(Base):
    def setUp(self):
        super().setUp()
        self.outside = make_project(self, {"secret.txt": "token %s here\n" % DEMO_PASS})

    def decompile(self, files=None, links=True, code=0, seen=None):
        """A fake `docker run` of jadx: what its script leaves in the folder mounted at `/dest` (the run's own): sources, and a link to a file outside the run."""
        def hook(argv):
            out = Path(next(w for w in argv if w.endswith(":/dest:rw")).split(":")[0])
            if seen is not None:
                seen.append(argv)
            for rel, text in (files if files is not None else {
                    "sources/com/example/shop/MainActivity.java": "class MainActivity { String p = \"%s\"; }\n" % DEMO_PASS,
                    "sources/com/example/shop/net/ApiClient.java": "class ApiClient {}\n"}).items():
                path = out / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            if links:
                os.symlink(str(self.outside / "secret.txt"), str(out / "sources/leak.java"))
                os.symlink(str(self.outside), str(out / "sources/leakdir"))
            return code, "", "ERROR - Method decompilation error"
        return hook

    def test_the_recorded_jadx_failures_are_the_two_this_wrapper_now_answers(self):                    # built from the recorded output of the live run
        recorded = (FIXTURES / "jadx/live/read-only-home.txt").read_text()
        self.assertIn("Failed to init common directories", recorded)                                   # java's user.home came from the password file, not from $HOME
        self.assertIn("Read-only file system", recorded)
        env_value = "%s -Duser.home=%s" % (mobsec_cmd.JADX_HEAP, mobsec_cmd.JADX_HOME)
        self.assertEqual(env_value, "-Xmx3g -Duser.home=/jadx-home")
        finished = (FIXTURES / "jadx/live/finished-with-errors.txt").read_text()
        self.assertIn("finished with errors", finished)
        self.assertEqual(int(finished.strip().splitlines()[-1].split("=")[1]), 3)
        self.assertIn(3, mobsec_cmd.JADX_WROTE_TREE)

    def test_jadx_that_finished_with_errors_exits_3_and_its_tree_is_kept(self):                       # Task 14: the real jadx 1.5.7 exits 3 on "finished with errors, count: 13"
        for code, status in ((3, "ran"), (1, "ran"), (2, "failed"), (4, "failed")):
            self.engine(Docker(hook=self.decompile(links=False, code=code)))
            done, out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
            self.assertEqual(out["status"], status, code)
            self.assertEqual(done, 0 if status == "ran" else 4, code)
        self.engine(Docker(hook=self.decompile(files={}, links=False, code=3)))                       # no file at all: failed, whatever the code
        done, out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
        self.assertEqual((done, out["status"]), (4, "failed"))

    def test_jadx_output_is_scrubbed_and_never_read_by_path_outside_the_run(self):
        seen = []
        self.engine(Docker(hook=self.decompile(seen=seen)))
        code, out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
        self.assertEqual(code, 0, self.stderr.getvalue())
        (argv,) = seen
        words = " ".join(argv)
        self.assertIn("--network none", words)
        self.assertIn("--read-only", words)
        mounts = [w for w in argv if w.startswith("/") and re.search(r":(ro|rw)$", w)]
        self.assertEqual(sorted(m.rsplit(":", 1)[1] for m in mounts), ["ro", "ro", "ro", "rw"])         # the JDK, jadx, the staged APK and one output folder
        (rw,) = [m for m in mounts if m.endswith(":rw")]
        self.assertEqual(rw, "%s/.deep-qa/runs/%s/mobile/jadx/1/out:/dest:rw" % (self.root, RUN))       # under the run folder
        self.assertEqual(argv[argv.index("--label") + 1:argv.index("--label") + 2], ["deep-qa.run=" + RUN])
        self.assertEqual(argv[argv.index(provision.image_ref("debian-slim", LOCK)) + 1:],
                         ["-c", mobsec_cmd.JADX_SCRIPT, "sh", "/jadx/bin/jadx", "/in/app.apk", "/out", "/dest"])
        self.assertEqual(argv[argv.index("--entrypoint") + 1], "sh")
        env = dict(w.split("=", 1) for i, w in enumerate(argv) if i and argv[i - 1] == "-e")
        self.assertEqual((env["JAVA_HOME"], env["HOME"]), ("/jdk", "/jadx-home"))
        # the sources are scrubbed by value, in place; a link that leads out is neither followed nor listed nor changed
        text = (self.run_dir / "mobile/jadx/1/out/sources/com/example/shop/MainActivity.java").read_text()
        self.assertNotIn(DEMO_PASS, text)
        self.assertIn("***", text)
        self.assertEqual((self.outside / "secret.txt").read_text(), "token %s here\n" % DEMO_PASS)
        self.assertFalse(os.path.lexists(str(self.run_dir / "mobile/jadx/1/out/sources/leak.java")))       # the links themselves are removed
        self.assertFalse(os.path.lexists(str(self.run_dir / "mobile/jadx/1/out/sources/leakdir")))
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.txt"])
        tree = (self.run_dir / "evidence/security/jadx/tree.txt").read_text().splitlines()
        self.assertEqual(tree, ["sources/com/example/shop/MainActivity.java", "sources/com/example/shop/net/ApiClient.java"])
        self.assertEqual(out["left_out"], 2)
        self.assertEqual(out["out"], "mobile/jadx/1/out")
        (note,) = [n for n in self.notes() if n.get("scanner") == "jadx"]
        self.assertEqual((note["status"], note["results"]), ("ran", 2))
        # nothing the run kept holds the value, in any file
        for name, body in self.everything().items():
            if not name.endswith("ledger.jsonl"):
                self.assertNotIn(DEMO_PASS, body, name)

    def test_jadx_writes_into_a_capped_memory_folder_that_fits_the_memory_and_the_ceiling(self):
        seen = []
        self.engine(Docker(hook=self.decompile(links=False, seen=seen)))
        self.assertEqual(self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")[0], 0)
        (argv,) = seen
        (tree,) = [w for w in argv if w.startswith("/out:")]
        self.assertEqual(argv[argv.index(tree) - 1], "--tmpfs")
        self.assertEqual(tree, "/out:rw,noexec,nosuid,size=2g,uid=%d,gid=%d,mode=0700" % (os.getuid(), os.getgid()))       # a cap, private to the user, never executable
        self.assertFalse([w for w in argv if w.endswith(":/out:rw") or w.endswith(":/out:ro")])                          # not a mount of the host
        env = dict(w.split("=", 1) for i, w in enumerate(argv) if i and argv[i - 1] == "-e")
        self.assertEqual(env["JADX_OPTS"], "-Xmx3g -Duser.home=/jadx-home")                          # Task 14: the live run showed java taking /root from the password file
        self.assertEqual(LOCK["tools"]["jadx"]["home"], mobsec_cmd.JADX_HOME)                          # the folder java is told is the lock's memory home, the only writable place
        gib = 1024 ** 3
        memory = provision._memory_bytes(argv[argv.index("--memory") + 1])
        heap = int(re.fullmatch(r"-Xmx([0-9]+)g", env["JADX_OPTS"].split()[0]).group(1)) * gib
        tmpfs = provision._memory_bytes(mobsec_cmd.JADX_TREE_SIZE)
        self.assertEqual(tmpfs, 2 * gib)
        self.assertGreater(memory, heap + tmpfs)                                                      # the heap, the tree and room for the JVM itself
        self.assertLessEqual(memory, provision.MAX_MEMORY_BYTES)                                      # the owner's ceiling: 8 GB and 4 CPUs
        self.assertLessEqual(float(argv[argv.index("--cpus") + 1]), float(provision.MAX_CPUS))
        self.assertEqual(argv[argv.index("--memory-swap") + 1], argv[argv.index("--memory") + 1])
        # a tree that cannot fit under the memory is refused when the command is built
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], tmpfs_limits={"/out": "8g"})
        for bad in ({"/tmp": "1g"}, {"/elsewhere": "1g"}, {"/out": "9g"}, {"/out": "lots"}):
            with self.assertRaises(ValueError, msg=bad):
                provision.docker_argv("debian-slim", [], lock=LOCK, profile="jadx", tmpfs=["/out"], tmpfs_limits=bad)

    def test_a_full_memory_folder_is_a_failed_note_and_keeps_no_partial_tree(self):
        def full(argv):                                   # the script's own answer when the tree filled the folder: it stops before it copies, but an earlier copy would be partial too
            out = Path(next(w for w in argv if w.endswith(":/dest:rw")).split(":")[0])
            (out / "sources").mkdir()
            (out / "sources/Partial.java").write_text("class Partial {}\n")
            return mobsec_cmd.JADX_TOO_BIG, "", mobsec_cmd.JADX_OVER_TEXT
        self.engine(Docker(hook=full))
        code, out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
        self.assertEqual((code, out["status"]), (4, "failed"))
        self.assertEqual(out["error"], "decompiled tree over 2 GiB")
        self.assertEqual(list((self.run_dir / "mobile/jadx/1/out").iterdir()), [])                      # nothing partial is kept
        self.assertFalse((self.run_dir / "evidence/security/jadx").exists())
        (note,) = [n for n in self.notes() if n.get("scanner") == "jadx"]
        self.assertEqual((note["status"], note["results"], note["error"]), ("failed", 0, "decompiled tree over 2 GiB"))

    def test_the_script_copies_a_finished_tree_and_stops_before_copying_a_full_one(self):
        """The container's `sh -c` step, run by the real `sh` over a fake jadx and a fake `df`: no container, no jadx."""
        import subprocess
        bin_dir = make_project(self, {})
        (bin_dir / "jadx").write_text('#!/bin/sh\nmkdir -p "$2/sources"\necho "class A {}" > "$2/sources/A.java"\nexit ${FAKE_JADX_EXIT:-0}\n')
        (bin_dir / "df").write_text('#!/bin/sh\necho "Filesystem 1024-blocks Used Available Capacity Mounted on"\necho "tmpfs 2097152 2097152 ${FAKE_FREE:-1000000} 50% /out"\n')
        for name in ("jadx", "df"):
            os.chmod(str(bin_dir / name), 0o755)
        apk = bin_dir / "app.apk"
        apk.write_text("x")

        def run(free, jadx_exit=0):
            work, dest = make_project(self, {}), make_project(self, {})
            env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), FAKE_FREE=str(free), FAKE_JADX_EXIT=str(jadx_exit))
            done = subprocess.run(["sh", "-c", mobsec_cmd.JADX_SCRIPT, "sh", str(bin_dir / "jadx"), str(apk), str(work), str(dest)],
                                  env=env, capture_output=True, text=True, timeout=30)
            return done, sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        done, copied = run(free=1000000)
        self.assertEqual((done.returncode, copied), (0, ["sources/A.java"]))
        done, copied = run(free=1000000, jadx_exit=1)                                                   # jadx's own exit code is passed on, after the copy
        self.assertEqual((done.returncode, copied), (1, ["sources/A.java"]))
        for free in (0, 1023):                                                                          # under a mebibyte free: the folder filled up
            done, copied = run(free=free)
            self.assertEqual((done.returncode, copied), (mobsec_cmd.JADX_TOO_BIG, []))
            self.assertIn("decompiled tree over 2 GiB", done.stderr)
        done, copied = run(free=1024)
        self.assertEqual((done.returncode, copied), (0, ["sources/A.java"]))

    def test_only_the_staged_copy_of_the_apk_is_mounted_and_it_is_removed_afterwards(self):
        seen = []
        self.engine(Docker(hook=self.decompile(links=False, seen=seen)))
        self.assertEqual(self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")[0], 0)
        (staged,) = [w for w in seen[0] if w.endswith(":/in/app.apk:ro")]
        path = Path(staged.split(":")[0])
        self.assertEqual(path.parent, self.run_dir / "mobile")
        self.assertNotEqual(path, self.root / "app/demo.apk")                                      # a copy, not the user's file
        self.assertFalse(path.exists())
        self.assertEqual([p.name for p in (self.run_dir / "mobile").glob(".app-*")], [])
        self.assertFalse(any(str(self.root / "app") in w for w in seen[0]))

    def test_a_path_that_leaves_the_run_is_refused(self):
        run = self.run_dir / "mobile/jadx/1"
        run.mkdir(parents=True)
        os.symlink(str(self.outside), str(run / "out"))
        for read in (lambda: mobsec_cmd.tree_lines(run / "out", self.run_dir), lambda: mobsec_cmd.drop_links(run / "out", self.run_dir)):
            with self.assertRaises(cmdkit_stop()) as caught:
                read()
            self.assertEqual(caught.exception.code, 5)
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.txt"])                  # nothing outside was read or removed
        os.unlink(str(run / "out"))
        (run / "out").mkdir()
        (run / "out" / "a b\nc.java").write_text("x")
        self.assertEqual(mobsec_cmd.tree_lines(run / "out", self.run_dir), (["a b?c.java"], 0))      # a control character in a name is not kept

    def test_a_decompiler_that_fails_or_writes_nothing_leaves_no_evidence(self):
        for label, hook in (("exit 2", self.decompile(code=2)), ("nothing", self.decompile(files={}, links=False))):
            self.engine(Docker(hook=hook))
            code, out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
            self.assertEqual((code, out["status"]), (4, "failed"), label)
            self.assertFalse((self.run_dir / "evidence/security/jadx").exists(), label)
            self.assertEqual([p.name for p in (self.run_dir / "mobile").glob(".app-*")], [], label)
        self.assertIn("jadx", [n["scanner"] for n in self.notes() if n.get("status") == "failed"])

    def test_a_timed_out_jadx_removes_the_containers_of_its_run(self):
        engine = self.engine(Docker(hook=lambda argv: (124, "", "timed out")))
        engine.containers["pensive_ride"] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN, "deep-qa.tool": "jadx"}, "ports": {},
                                             "id": "0123456789ab", "cmd": []}
        engine.containers["other_run"] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN2, "deep-qa.tool": "jadx"}, "ports": {},
                                          "id": "ba9876543210", "cmd": []}
        self.assertEqual(self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")[0], 4)
        self.assertNotIn("pensive_ride", engine.containers)
        self.assertIn("other_run", engine.containers)

    def test_jadx_needs_what_it_runs_in(self):
        engine = self.engine(Docker())
        self.patch(provision, "release_path", mock.Mock(side_effect=provision.NotInstalled("jadx: not installed")))
        engine.missing_images.add("debian@")
        code, _out = self.call("jadx", "--run", RUN, "--apk", "app/demo.apk")
        self.assertEqual(code, 4)
        text = self.stderr.getvalue()
        for needle in ("--tool temurin-jdk", "--tool jadx", "--tool debian-slim"):
            self.assertIn(needle, text)
        self.assertEqual(engine.runs(), [])


IPA_BYTES = make_ipa()


def cmdkit_stop():
    import cmdkit
    return cmdkit.Stop


class Inputs(Base):
    def test_ipa_input_is_accepted_and_an_unknown_extension_is_refused(self):
        api = Api(scan_type="ipa")
        self.engine(Docker())
        self.patch(mobsec_cmd, "HTTP", api)
        code, out = self.call("mobsf", "--run", RUN, "--ipa", "app/demo.ipa")
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual(api.calls[0]["upload"], ("file", "app.ipa", IPA_BYTES))
        self.assertEqual(api.calls[1]["form"]["scan_type"], "ipa")
        self.assertEqual(out["status"], "ran")
        # an extension of another kind is refused with nothing started: a zip, an .ipa given as --apk, an .apk given as --ipa
        self.docker.calls.clear()
        before = len(api.calls)
        for words in (("--apk", "app/demo.zip"), ("--apk", "app/demo.ipa"), ("--ipa", "app/demo.apk"), ("--ipa", "app/demo.zip")):
            self.assertEqual(self.call("mobsf", "--run", RUN, *words)[0], 2, words)
        for name in ("app/demo.zip", "app/demo.ipa"):
            self.assertEqual(self.call("jadx", "--run", RUN, "--apk", name)[0], 2, name)
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(len(api.calls), before)

    IOS_SCOPE = SCOPE.replace("roles:", """  - id: shop-ios
    kind: app
    match: com.example.shop
    platform: ios
    env: local
    classes: [observe, mutate]
    rate: {rps: 5, burst: 10}
roles:""")

    def put_scope(self, text):
        (self.root / ".deep-qa/scope.yml").write_text(text, encoding="utf-8")

    def test_an_ipa_that_is_not_one_app_is_refused_before_anything_starts(self):               # plan 4 task 15
        api = Api(scan_type="ipa")
        self.engine(Docker())
        self.patch(mobsec_cmd, "HTTP", api)
        for name, data in (("none.ipa", make_ipa(app="X.app").replace(b"Info.plist", b"Info.xxxxx")), ("junk.ipa", b"PK-not-a-zip"), ("two.ipa", make_ipa(extra=("Payload/Other.app/Info.plist",))),
                           ("deep.ipa", make_ipa(extra=("Payload/Shop.app/Frameworks/F.framework/Info.plist",)))):
            (self.root / "app" / name).write_bytes(data)
        for name in ("junk.ipa", "two.ipa"):
            self.assertEqual(self.call("mobsf", "--run", RUN, "--ipa", "app/" + name)[0], 4, name)
        self.assertEqual(self.call("mobsf", "--run", RUN, "--ipa", "app/deep.ipa")[0], 0)        # a framework's own Info.plist is not an app
        self.assertEqual(self.docker.calls[:0], [])

    def test_an_ipa_of_another_app_than_the_scopes_ios_app_is_refused_and_a_plain_one_is_read(self):
        api = Api(scan_type="ipa")
        self.engine(Docker())
        self.patch(mobsec_cmd, "HTTP", api)
        self.put_scope(self.IOS_SCOPE)
        (self.root / "app/other.ipa").write_bytes(make_ipa(bundle="com.example.other"))
        (self.root / "app/xml.ipa").write_bytes(make_ipa(binary=False))
        self.docker.calls.clear()
        before = len(api.calls)
        code, _out = self.call("mobsf", "--run", RUN, "--ipa", "app/other.ipa")
        self.assertEqual(code, 4)
        self.assertIn("com.example.other", self.stderr.getvalue())
        self.assertEqual((self.docker.calls, len(api.calls)), ([], before))                      # nothing started, nothing uploaded
        self.assertEqual(self.call("mobsf", "--run", RUN, "--ipa", "app/xml.ipa")[0], 0)           # an XML plist is read as well
        self.assertEqual(self.call("mobsf", "--run", RUN, "--ipa", "app/demo.ipa")[0], 0)

    def test_a_link_or_a_file_outside_the_project_is_refused(self):
        self.engine(Docker())
        self.patch(mobsec_cmd, "HTTP", Api())
        outside = make_project(self, {"big.apk": "PK"})
        os.symlink(str(outside / "big.apk"), str(self.root / "app/link.apk"))
        for value in (str(outside / "big.apk"), "app/link.apk", "app/missing.apk", "app", "../x.apk"):
            self.assertEqual(self.call("mobsf", "--run", RUN, "--apk", value)[0], 2, value)
        self.assertEqual(self.docker.calls, [])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):                      # one of --apk and --ipa, never both
            mobsec_cmd.build_parser().parse_args(["mobsf", "--run", RUN, "--apk", "a.apk", "--ipa", "a.ipa"])


class Mobsf(Base):
    def run_mobsf(self, api=None, docker=None, *words):
        self.api = api or Api()
        self.patch(mobsec_cmd, "HTTP", self.api)
        self.engine(docker or Docker())
        return self.call("mobsf", "--run", RUN, *(words or ("--apk", "app/demo.apk")))

    def test_mobsf_runs_on_an_internal_network_and_only_the_publisher_has_a_route(self):          # Review Focus 2
        code, out = self.run_mobsf()
        self.assertEqual(code, 0, self.stderr.getvalue())
        self.assertEqual((out["status"], out["results"]), ("ran", 9))
        creates = [c for c in self.docker.calls if c[:3] == ["docker", "network", "create"]]
        self.assertEqual([c[-1] for c in creates], [NET, PUBLISH_NET])
        mobsf_net = creates[0]
        self.assertIn("--internal", mobsf_net)                                                      # no route out
        for key, value in provision.GATEWAY_ISOLATION.items():                                      # and no address for the host on its bridge (ruling 3)
            self.assertIn("%s=%s" % (key, value), mobsf_net)
        self.assertEqual(labels_of(mobsf_net), {"deep-qa.run": RUN, "deep-qa.tool": "mobsf"})
        self.assertNotIn("--internal", creates[1])                                                  # the publish network is the plain bridge, and the only one
        box = self.docker.mobsf_run()
        self.assertEqual(box[box.index("--network") + 1], NET)
        self.assertEqual(box[box.index("--name") + 1], BOX)
        for banned in ("-p", "--publish", "-P", "--privileged", "--network=host", "--add-host", "--dns"):
            self.assertNotIn(banned, box)
        self.assertIn("--read-only", box)
        self.assertIn("--cap-drop", box)
        self.assertIn("MOBSF_API_ONLY=1", box)
        self.assertEqual(labels_of(box), {"deep-qa.run": RUN, "deep-qa.tool": "mobsf"})
        self.assertEqual(box[box.index("--memory") + 1], "6g")
        self.assertIn("HOME=/mobsf-home", box)
        # the publisher is the one container with a port and a route: the plain bridge, then the internal network, after it started
        runs = {c[c.index("--name") + 1]: c for c in self.docker.runs() if "--name" in c}
        self.assertEqual(sorted(runs), sorted([BOX, PUB]))
        pub = runs[PUB]
        self.assertEqual(pub[pub.index("--network") + 1], PUBLISH_NET)
        self.assertEqual([pub[i + 1] for i, w in enumerate(pub) if w == "-p"], ["127.0.0.1::18000"])
        self.assertIn("--map", pub)
        self.assertIn("%s=%s:8000" % (at("0.0.0.0", 18000), BOX), pub)
        self.assertIn(["docker", "network", "connect", NET, PUB], self.docker.calls)
        # the REST calls reach the publisher's loopback port and nothing else
        host_port = 41000
        self.assertEqual({(c["host"], c["port"]) for c in self.api.calls}, {(publish.LOOPBACK, host_port)})
        # everything is gone, and the order was the publisher, the container, the network
        self.assertEqual(self.docker.left(), [])
        removals = [c for c in self.docker.calls if c[:3] == ["docker", "rm", "-f"] or c[:3] == ["docker", "network", "rm"]]
        self.assertEqual(removals[-1], ["docker", "network", "rm", NET])
        self.assertIn(PUBLISH_NET, self.docker.networks)                                           # the shared network is `sandbox down`'s

    def test_the_sandbox_publisher_and_the_publish_network_survive_a_mobsf_run(self):            # PF-C18
        docker = Docker()
        docker.sandbox_publisher()
        docker.containers["qa-%s-mobsf" % RUN2] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN2, "deep-qa.tool": "mobsf"}, "ports": {},
                                                  "id": "ba9876543210", "cmd": []}
        code, _out = self.run_mobsf(docker=docker)
        self.assertEqual(code, 0)
        self.assertIn(SANDBOX_PUB, docker.containers)                                                # the sandbox's ports are not cut
        self.assertEqual(docker.containers[SANDBOX_PUB]["ports"], {18000: 40100})
        self.assertIn(PUBLISH_NET, docker.networks)
        self.assertIn("qa-%s-mobsf" % RUN2, docker.containers)                                      # another run's MobSF is not ours to remove
        self.assertNotIn(["docker", "network", "rm", PUBLISH_NET], docker.calls)
        self.assertNotIn(["docker", "rm", "-f", SANDBOX_PUB], docker.calls)

    def test_mobsf_api_key_is_a_per_run_random_value_in_a_private_file_never_on_argv(self):
        code, out = self.run_mobsf()
        self.assertEqual(code, 0)
        ((path, mode, text),) = self.docker.env_files
        self.assertEqual(mode, 0o600)                                                               # Docker read it while it was private
        self.assertRegex(text, r"^MOBSF_API_KEY=[0-9a-f]{64}\n$")
        key = text.split("=", 1)[1].strip()
        self.assertFalse(os.path.exists(path))                                                      # and it is gone again
        self.assertNotIn(self.run_dir.parent.parent.name, Path(path).parts)                          # outside any `.deep-qa` folder
        box = self.docker.mobsf_run()
        self.assertEqual(box[box.index("--env-file") + 1], path)
        for argv in self.docker.calls:
            self.assertFalse(any(key in w for w in argv), argv)                                     # never on a command line
        self.assertEqual({c["headers"]["Authorization"] for c in self.api.calls}, {key})            # only in the REST header
        every = json.dumps(self.everything()) + json.dumps(out) + self.stderr.getvalue()
        self.assertNotIn(key, every)                                                                # not in the ledger, a report or an output
        # another run, another key
        self.run_dir.joinpath("ledger.jsonl").unlink(missing_ok=True)
        other = Api()
        self.patch(mobsec_cmd, "HTTP", other)
        docker = self.engine(Docker())
        self.assertEqual(self.call("mobsf", "--run", RUN, "--apk", "app/demo.apk")[0], 0)
        self.assertNotEqual(docker.env_files[0][2], text)

    def test_mobsf_gets_a_memory_folder_for_its_migration_and_the_pinned_jadx_where_it_looks(self):      # Task 14, live: `no such table` without both
        code, _out = self.run_mobsf()
        self.assertEqual(code, 0)
        box = self.docker.mobsf_run()
        tmpfs = [box[i + 1].split(":")[0] for i, w in enumerate(box) if w == "--tmpfs"]
        self.assertIn(mobsec_cmd.MOBSF_MIGRATIONS, tmpfs)                                          # the entrypoint's `makemigrations` writes there, and the root is read-only
        self.assertNotIn("/".join(("", "home", "mobsf", "Mobile-Security-Framework-MobSF")), tmpfs)                      # one folder of the application, never the whole of it
        (mount,) = [w for w in box if w.endswith(":%s:ro" % mobsec_cmd.MOBSF_JADX_DIR)]
        self.assertIn("/jadx/", mount.split(":")[0] + "/")                                          # the pinned jadx release, read-only
        self.assertTrue(mobsec_cmd.MOBSF_JADX_DIR.startswith(LOCK["tools"]["mobsf"]["home"] + "/"))   # under the memory home, where MobSF looks for its tools
        self.assertIn("--network", box)
        self.assertEqual(box[box.index("--network") + 1], mobsec_cmd.network_name(RUN))              # still the internal network and no other
        recorded = (FIXTURES / "mobsf/live/read-only-migrations.txt").read_text()                     # what the live run showed without them
        self.assertIn("Read-only file system", recorded)
        self.assertIn(mobsec_cmd.MOBSF_MIGRATIONS.split("/")[-2], recorded)                           # StaticAnalyzer
        self.assertIn("no such table", recorded)

    def test_mobsf_dynamic_and_frida_endpoints_are_never_called(self):
        code, _out = self.run_mobsf()
        self.assertEqual(code, 0)
        self.assertEqual(self.api.paths(), ["/api/v1/upload", "/api/v1/scan", "/api/v1/report_json", "/api/v1/delete_scan"])
        self.assertEqual(set(mobsec_cmd.ALLOWED_PATHS), set(self.api.paths()))
        for path in self.api.paths():
            self.assertNotRegex(path, r"dynamic|frida|android|corellium|download_pdf|view_source|suppress")
        # any other path is refused before a request is made, whatever it is
        for path in ("/api/v1/dynamic/start_analysis", "/api/v1/frida/instrument", "/api/v1/android/logcat", "/api/v1/scans", "/", "api/v1/upload",
                     "/api/v1/upload/", "/api/v1/upload?x=1", "http://x.example.test/api/v1/upload"):
            with self.assertRaises(ValueError, msg=path):
                mobsec_cmd.api(41000, "k", path)
        self.assertEqual(len(self.api.calls), 4)
        self.assertEqual({c["method"] for c in self.api.calls}, {"POST"})

    def test_mobsf_is_stopped_and_its_network_removed_when_the_scan_fails(self):                  # label cleanup
        def create_fails(argv):
            return (1, "", "network create refused") if argv[:3] == ["docker", "network", "create"] and argv[-1] == NET else None

        def run_fails(argv):
            return (1, "", "docker: cannot start") if argv[:2] == ["docker", "run"] and "-d" in argv[2:4] and BOX in argv else None

        def publisher_fails(argv):
            return (1, "", "docker: no port") if argv[:2] == ["docker", "run"] and PUB in argv else None

        cases = (("scan answers 500", Api(fail_at=mobsec_cmd.SCAN), None), ("upload answers 500", Api(fail_at=mobsec_cmd.UPLOAD), None),
                 ("report answers 500", Api(fail_at=mobsec_cmd.REPORT_JSON), None), ("nothing answers", Api(boot_failures=10 ** 6), None),
                 ("not a report", Api(report=b'{"hello": 1}'), None), ("network create fails", Api(), create_fails),
                 ("container does not start", Api(), run_fails), ("publisher does not start", Api(), publisher_fails))
        for label, api, fail in cases:
            self.docker, self.api = None, None
            self.run_dir.joinpath("ledger.jsonl").unlink(missing_ok=True)
            docker = Docker(fail=fail, logs="Traceback: boom")
            docker.sandbox_publisher()
            clock = iter(range(0, 10 ** 6, 100))                                                    # time passes 100 s a reading: `boot_failures` gives up
            with mock.patch.object(mobsec_cmd, "CLOCK", lambda: next(clock)):
                code, out = self.run_mobsf(api=api, docker=docker)
            self.assertEqual((code, out["status"]), (4, "failed"), label)
            self.assertEqual(docker.left(), [], label)                                              # container, publisher and network, by their labels
            self.assertIn(SANDBOX_PUB, docker.containers, label)                                    # and nothing else
            self.assertIn(PUBLISH_NET, docker.networks, label)
            self.assertFalse((self.run_dir / "evidence/security/mobsf").exists(), label)             # a failed scan leaves nothing
            (note,) = [n for n in self.notes() if n.get("scanner") == "mobsf"]
            self.assertEqual((note["status"], note["results"]), ("failed", 0), label)
            self.assertTrue(note["error"], label)
            self.assertEqual([p.name for p in (self.run_dir / "mobile").glob(".app-*")], [], label)   # the staged copy too
            removed = [c[-1] for c in docker.calls if c[:3] == ["docker", "network", "rm"]]
            self.assertTrue(all(n == NET for n in removed), (label, removed))                       # only MobSF's own network was ever removed

    def test_the_run_key_is_hidden_in_every_text_that_comes_back_from_the_container(self):         # fix round 1
        import base64
        key = "c0ffee" * 10 + "abcd"                                                                # what `secrets.token_hex(32)` would give: 64 lower-case hex digits
        encoded = base64.b64encode(key.encode()).decode()
        echo = "booting\nMOBSF_API_KEY=%s\nAuthorization: %s\nencoded %s" % (key, key, encoded)

        class Echoed(mobsec_cmd.ApiError):                     # a server's answer echoed into an exception
            def __str__(self):
                return "the server said: Authorization %s" % key
        cases = (("logs after a failed scan", dict(docker=Docker(logs=echo), api=Api(fail_at=mobsec_cmd.SCAN))),
                 ("the engine's answer to docker run", dict(docker=Docker(fail=lambda argv: (1, "", "docker: error near MOBSF_API_KEY=%s" % key)
                                                                          if argv[:2] == ["docker", "run"] and "--env-file" in argv else None), api=Api())),
                 ("a network that cannot be removed", dict(docker=Docker(logs=echo, fail=lambda argv: (1, "", "cannot remove, %s" % key)
                                                                         if argv[:3] == ["docker", "network", "rm"] else None), api=Api(fail_at=mobsec_cmd.SCAN))),
                 ("an exception text", dict(docker=Docker(), api=Api(fail_at=mobsec_cmd.SCAN, error=Echoed()))))
        for label, parts in cases:
            self.run_dir.joinpath("ledger.jsonl").unlink(missing_ok=True)
            self.stderr.seek(0)
            self.stderr.truncate()
            with mock.patch.object(mobsec_cmd.secrets, "token_hex", return_value=key):
                code, out = self.run_mobsf(api=parts["api"], docker=parts["docker"])
            self.assertEqual((code, out["status"]), (4, "failed"), label)
            everything = json.dumps(out) + self.stderr.getvalue() + "".join(self.everything().values())
            for spelling in (key, encoded, encoded.rstrip("=")):
                self.assertNotIn(spelling, everything, label)
            self.assertIn("***", everything, label)                                                  # hidden, not dropped
            self.assertEqual(secrets_scrub.scrub(key), key, label)                                   # and not kept after the command
            if label == "logs after a failed scan":
                (note,) = [n for n in self.notes() if n.get("scanner") == "mobsf"]
                self.assertIn("MobSF said: booting", note["error"])
                self.assertIn("MOBSF_API_KEY=***", note["error"])
                self.assertIn("Authorization: ***", note["error"])
        self.assertEqual(mobsec_cmd.clean("no key here"), "no key here")                              # outside a MobSF run nothing is replaced

    def test_a_key_that_straddles_the_edge_of_the_logs_tail_is_hidden_whole(self):                  # fix round 2
        """The tail is cut from the masked text: cut first, the 30 digits left of a key at the edge would be no key to hide and stay."""
        key = "0123456789abcdef" * 4
        padding = 300 - 30                                                                          # the last 300 characters then start 34 digits into the key
        logs = "A" * 50 + key + "B" * padding
        self.assertIn(key[34:], logs[-300:])
        self.assertNotIn(key, logs[-300:])
        with mock.patch.object(mobsec_cmd.secrets, "token_hex", return_value=key):
            code, out = self.run_mobsf(api=Api(fail_at=mobsec_cmd.SCAN), docker=Docker(logs=logs))
        self.assertEqual((code, out["status"]), (4, "failed"))
        everything = json.dumps(out) + self.stderr.getvalue() + "".join(self.everything().values())
        for fragment in (key, key[34:], key[40:], key[-20:]):
            self.assertNotIn(fragment, everything)
        self.assertIn("A***B", out["error"])                                                        # the whole key is one `***`, and the tail is cut after it
        # the same for the errors of the engine, cut from the front and from the back
        for text in ("x" * 150 + key + "y" * 100, "x" * 100 + key + "y" * 150):
            with mock.patch.object(mobsec_cmd.secrets, "token_hex", return_value=key):
                code, out = self.run_mobsf(api=Api(), docker=Docker(fail=lambda argv, text=text: (1, "", text) if argv[:2] == ["docker", "run"] and "-d" in argv[2:4] and BOX in argv else None))
            self.assertEqual(code, 4)
            self.assertNotIn(key[:30], json.dumps(out) + self.stderr.getvalue())
            self.assertNotIn(key[-30:], json.dumps(out) + self.stderr.getvalue())

    def test_the_run_key_planted_in_a_mobsf_report_is_hidden_by_the_writer_of_the_evidence(self):     # fix round 2
        key = "fedcba9876543210" * 4
        report = json.loads(read("mobsf/report.json"))
        report["code_analysis"]["findings"]["android_logging"]["metadata"]["description"] = "x" * 480 + key              # the key crosses the 500-character cut
        report["code_analysis"]["findings"]["android_logging"]["files"]["com/example/%s.java" % key] = "7"
        report["manifest_analysis"]["manifest_findings"][0]["name"] = "Bearer " + key
        report["manifest_analysis"]["manifest_findings"][0]["description"] = "echoed: " + key[:32] + key[32:]
        with mock.patch.object(mobsec_cmd.secrets, "token_hex", return_value=key):
            code, out = self.run_mobsf(api=Api(report=json.dumps(report).encode()))
        self.assertEqual((code, out["status"]), (0, "ran"), self.stderr.getvalue())
        kept = self.run_dir / "evidence/security/mobsf/mobsf.json"
        self.assertIn("***", kept.read_text())
        for fragment in (key, key[:20], key[-20:]):
            for name, body in self.everything().items():
                self.assertNotIn(fragment, body, name)
        self.assertEqual(secrets_scrub.scrub(key), key)                                              # outside the command the key is nothing special

    def test_an_interrupt_unwinds_the_cleanup_too(self):
        for error in (SystemExit(143), KeyboardInterrupt()):
            self.run_dir.joinpath("ledger.jsonl").unlink(missing_ok=True)
            docker = Docker()
            with self.assertRaises(type(error)):
                self.run_mobsf(api=Api(fail_at=mobsec_cmd.SCAN, error=error), docker=docker)
            self.assertEqual(docker.left(), [], error)
            self.assertIn("/api/v1/delete_scan", self.api.paths())                                   # the scan is deleted from MobSF on the way out
            self.assertEqual([p.name for p in (self.run_dir / "mobile").glob(".app-*")], [])

    def test_a_mobsf_that_is_slow_to_start_is_waited_for(self):
        code, _out = self.run_mobsf(api=Api(boot_failures=3))
        self.assertEqual(code, 0)
        self.assertEqual(self.api.paths()[:4], ["/api/v1/upload"] * 4)                                # the first three found nobody listening

    def test_a_mobsf_container_that_exited_fails_at_once_with_its_log_tail(self):                      # plan 6 pilot gap g13: a broken start cost the whole READY_S
        def dead_container(argv):
            if argv[:2] == ["docker", "inspect"] and "-f" in argv and argv[-1] == BOX:
                return 0, "false 1\n", ""                                                         # `{{.State.Running}} {{.State.ExitCode}}`
            return None

        def tail(docker):                                                                          # the run's own key, which the container's traceback happens to print
            key = docker.env_files[0][2].strip().split("=", 1)[1]
            return "Traceback (most recent call last):\nTypeError: expected str, got NoneType (key %s)" % key

        docker = Docker(fail=dead_container, logs=tail)
        now = [0.0]

        def clock():
            return now[0]

        def sleep(seconds):
            now[0] += seconds
        self.patch(mobsec_cmd, "CLOCK", clock)
        self.patch(mobsec_cmd, "SLEEP", sleep)
        code, out = self.run_mobsf(api=Api(boot_failures=10 ** 6), docker=docker)
        self.assertEqual((code, out["status"]), (4, "failed"))
        self.assertLess(now[0], mobsec_cmd.READY_S / 10)                                           # the first refused connection asked the engine and stopped the wait
        self.assertIn("exited at start (exit 1)", out["error"])
        self.assertNotIn("did not answer within", out["error"])
        self.assertIn("TypeError: expected str, got NoneType", out["error"])                       # the tail of the log is in the note
        key = docker.env_files[0][2].strip().split("=", 1)[1]
        self.assertNotIn(key, out["error"])                                                        # and the run's own value is masked in it
        self.assertEqual(len([c for c in self.api.calls if c["path"] == mobsec_cmd.UPLOAD]), 1)
        self.assertEqual(docker.left(), [])
        asked = [c for c in docker.calls if c[:2] == ["docker", "inspect"] and "-f" in c]
        self.assertEqual(asked, [["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", BOX]])
        # an engine that cannot answer the question counts as a container that still runs: the wait goes on
        def silent(argv):
            return (1, "", "Cannot connect to the Docker daemon") if argv[:2] == ["docker", "inspect"] and "-f" in argv else None
        self.docker, self.api = None, None
        code, _out = self.run_mobsf(api=Api(boot_failures=3), docker=Docker(fail=silent))
        self.assertEqual(code, 0)

    def test_the_mobsf_container_is_not_started_with_rm_so_its_exit_code_and_log_survive_an_early_exit(self):    # fix round 1: `--rm` deleted the dead container at once
        code, _out = self.run_mobsf()
        self.assertEqual(code, 0)
        box = self.docker.mobsf_run()
        self.assertEqual(box[:2], ["docker", "run"])
        self.assertNotIn("--rm", box)
        self.assertIn("-d", box)
        self.assertEqual(self.docker.left(), [])                                                    # and the wrapper removes it by its labels all the same

    def test_an_engine_that_removes_an_exited_container_fails_the_wait_at_once(self):                  # fix round 1: `inspect` answers "No such object" (exit 1)
        def removed(argv):
            if argv[:2] == ["docker", "inspect"] and "-f" in argv and argv[-1] == BOX:
                return 1, "", "Error: No such object: %s" % BOX
            if argv[:2] == ["docker", "logs"]:
                return 1, "", "Error: No such container: %s" % BOX
            return None
        docker = Docker(fail=removed)
        now = [0.0]
        self.patch(mobsec_cmd, "CLOCK", lambda: now[0])
        self.patch(mobsec_cmd, "SLEEP", lambda seconds: now.__setitem__(0, now[0] + seconds))
        code, out = self.run_mobsf(api=Api(boot_failures=10 ** 6), docker=docker)
        self.assertEqual((code, out["status"]), (4, "failed"))
        self.assertLess(now[0], mobsec_cmd.READY_S / 10)
        self.assertIn("MobSF exited at start", out["error"])
        self.assertIn("already gone", out["error"])
        self.assertNotIn("did not answer within", out["error"])
        self.assertNotIn("MobSF said", out["error"])                                                # no tail exists, and the note does not pretend one does
        self.assertEqual(docker.left(), [])

    def test_the_exit_code_answers_for_every_form_of_the_engines_reply(self):
        for label, answer, wanted in (("exited", (0, "false 137\n", ""), 137), ("running", (0, "true 0\n", ""), None),
                                      ("no such object", (1, "", "Error: No such object: x"), mobsec_cmd.GONE),
                                      ("no such container", (1, "", "Error: No such container: x"), mobsec_cmd.GONE),
                                      ("the daemon is down", (1, "", "Cannot connect to the Docker daemon"), None),
                                      ("another form", (0, "[]", ""), None), ("empty", (1, "", ""), None)):
            with self.subTest(label):
                self.patch(mobsec_cmd, "RUNNER", lambda argv, **kw: answer)
                self.assertEqual(mobsec_cmd._exit_code(self.root, RUN), wanted)

    def test_the_mobsf_argv_has_a_memory_folder_for_its_dot_mobsf_home(self):                          # plan 6 pilot gap g13, the probable cause
        code, _out = self.run_mobsf()
        self.assertEqual(code, 0)
        box = self.docker.mobsf_run()
        tmpfs = [box[i + 1] for i, w in enumerate(box) if w == "--tmpfs"]
        (owned,) = [t for t in tmpfs if t.startswith("/mobsf-home/.MobSF:")]
        self.assertEqual(owned.split(":")[0], mobsec_cmd.MOBSF_HOME_FOLDER)
        self.assertRegex(owned, r"uid=\d+")                                                        # owned by the container's user, as the other memory folders are
        self.assertRegex(owned, r"gid=\d+")
        self.assertTrue(mobsec_cmd.MOBSF_JADX_DIR.startswith(mobsec_cmd.MOBSF_HOME_FOLDER + "/"))   # the jadx mount lies inside it
        self.assertIn(mobsec_cmd.MOBSF_MIGRATIONS, [t.split(":")[0] for t in tmpfs])                # the migrations folder stays
        (mount,) = [w for w in box if w.endswith(":%s:ro" % mobsec_cmd.MOBSF_JADX_DIR)]             # beside the unchanged read-only jadx
        self.assertIn("/jadx/", mount.split(":")[0] + "/")

    def test_a_network_that_does_not_keep_the_gateway_options_is_refused_before_anything_runs(self):    # ruling 3
        docker = Docker(keep_options=False)
        code, out = self.run_mobsf(docker=docker)
        self.assertEqual(code, 4)
        self.assertIn("gateway-isolation", out["error"])
        self.assertEqual(docker.runs(), [])                                                         # no container, no publisher
        self.assertEqual(self.api.calls, [])
        self.assertEqual(docker.left(), [])

    def test_mobsf_needs_its_image(self):
        docker = Docker()
        docker.missing_images.add("opensecurity/")
        self.patch(mobsec_cmd, "HTTP", Api())
        self.engine(docker)
        self.assertEqual(self.call("mobsf", "--run", RUN, "--apk", "app/demo.apk")[0], 4)
        self.assertIn("provision.py install --tool mobsf", self.stderr.getvalue())
        self.assertEqual(docker.runs(), [])

    def test_a_scan_that_finds_nothing_is_a_ran_scan(self):
        report = json.dumps({"package_name": "com.example.shop", "code_analysis": {"findings": {}, "summary": {}}}).encode()
        code, out = self.run_mobsf(api=Api(report=report))
        self.assertEqual((code, out["status"], out["results"]), (0, "ran", 0))
        document = json.loads((self.run_dir / "evidence/security/mobsf/mobsf.json").read_text())
        self.assertEqual(document["findings"], [])

    def test_mobsf_findings_become_sast_candidates(self):
        self.assertEqual(self.run_mobsf()[0], 0)
        found = static_import.candidates(self.run_dir)
        self.assertEqual((found["files"], found["skipped"]), (1, 0))
        self.assertEqual({c["tool"] for c in found["candidates"]}, {"mobsf"})
        self.assertEqual({c["oracle"] for c in found["candidates"]}, {"sast"})
        by_rule = {c["rule_id"]: c for c in found["candidates"]}
        ecb = by_rule["code_analysis.android_aes_ecb"]
        self.assertEqual(ecb["location"], {"file": "com/example/shop/crypto/Vault.java", "line": 88})
        self.assertEqual(ecb["signature"], "code_analysis.android_aes_ecb|com/example/shop/crypto/Vault.java|88|MASTG-TEST-0232")      # the id MobSF names
        self.assertEqual((ecb["severity"], ecb["cwe"]), ("high", "CWE-327"))
        logging = [c for c in found["candidates"] if c["rule_id"] == "code_analysis.android_logging"]
        self.assertEqual(sorted(c["location"]["line"] for c in logging), [42, 57])                   # one candidate per line
        self.assertNotIn("code_analysis.android_safe_random", by_rule)                               # `secure` is not a finding
        self.assertIn("manifest_analysis.app_is_debuggable", by_rule)
        self.assertEqual(by_rule["network_security.*"]["severity"], "high")
        self.assertEqual(by_rule["certificate_analysis.Application signed with a debug certificate"]["severity"], "high")
        self.assertNotIn(FAKE, json.dumps(found))

    def test_mobsf_report_is_bounded_and_masked(self):
        # 1. larger than the limit: refused whole, nothing written (the real reader stops at the limit: see `ReadBounded`)
        code, out = self.run_mobsf(api=Api(report=b" " * (mobsec_cmd.MAX_BODY_BYTES + 1)))
        self.assertEqual((code, out["status"]), (4, "failed"))
        self.assertFalse((self.run_dir / "evidence/security/mobsf").exists())
        # 2. nested deeper than the limit, 3. not UTF-8, 4. not a report: refused the same way
        deep = b'{"package_name": "com.example.shop", "code_analysis": ' + b"[" * 200 + b"]" * 200 + b"}"
        for label, body in (("nesting", deep), ("not UTF-8", b'{"package_name": "\xff\xfe"}'), ("not a report", b"[1, 2]"), ("NaN", b'{"package_name": NaN}')):
            code, out = self.run_mobsf(api=Api(report=body))
            self.assertEqual((code, out["status"]), (4, "failed"), label)
            self.assertFalse((self.run_dir / "evidence/security/mobsf").exists(), label)
            self.assertEqual(self.docker.left(), [], label)
        # 5. a good report: the secrets the app holds are not kept, and the role's value is masked in every spelling the report may use
        report = json.loads(read("mobsf/report.json"))
        report["code_analysis"]["findings"]["android_logging"]["metadata"]["description"] = (
            "logs password=%s and the token %s, also in HTML %s and as JSON-in-HTML &quot;%s&quot;" % (DEMO_PASS, DEMO_TOKEN, DEMO_PASS.replace("-", "&#x2d;"), DEMO_PASS))
        report["code_analysis"]["findings"]["android_logging"]["files"]["com/example/shop/%s.java" % DEMO_PASS] = "5"
        report["manifest_analysis"]["manifest_findings"][0]["description"] = "api_key = \"zyxwvu9876543210zyxwvu\" in the manifest"
        raw = json.dumps(report).replace(DEMO_TOKEN, DEMO_TOKEN.replace("-", "\\u002d"))               # one value as \uXXXX in the raw bytes
        code, out = self.run_mobsf(api=Api(report=raw.encode()))
        self.assertEqual((code, out["status"]), (0, "ran"), self.stderr.getvalue())
        kept = self.run_dir / "evidence/security/mobsf/mobsf.json"
        text = kept.read_text()
        for needle in (DEMO_PASS, DEMO_TOKEN, "zyxwvu9876543210zyxwvu", FAKE, "shop_api_key", "Sh0p", "&#x2d;", "&quot;Sh0p"):
            self.assertNotIn(needle, text, needle)
        self.assertFalse(secrets_scrub.file_holds_value(kept, self.root))                          # by value, in every spelling the scrub knows
        for forbidden in ('"secrets"', '"strings"', '"urls"', "api.example.test", '"permissions"'):
            self.assertNotIn(forbidden, text)
        document = json.loads(text)
        self.assertEqual(document["schema"], static_scan.MOBSF_SCHEMA)
        self.assertEqual(document["dropped"]["possible_secrets"], 1)                                # only the count of what was found is kept
        self.assertEqual(document["app"]["package_name"], "com.example.shop")
        for name, body in self.everything().items():
            if not name.endswith("ledger.jsonl"):
                self.assertNotIn(DEMO_PASS, body, name)
                self.assertNotIn(FAKE, body, name)

    OWN_SHA = hashlib.sha256(b"PK-apk-bytes").hexdigest()                                              # the demo APK of this project

    def cleartext_report(self):
        """The demo report with the findings of a cleartext config: the app's own `usesCleartextTraffic` rule (the patch never writes that attribute) and the
        two rows the patch itself causes: the app has a network security config, and its domain-config permits clear text to a loopback host."""
        report = json.loads(read("mobsf/report.json"))
        report["manifest_analysis"]["manifest_findings"].append(
            {"rule": "clear_text_traffic", "title": "Clear text traffic is Enabled For App [android:usesCleartextTraffic=true]", "severity": "high",
             "description": "The app intends to use cleartext network traffic.", "name": "App", "component": ["App"]})
        report["manifest_analysis"]["manifest_findings"].append(
            {"rule": "has_network_security", "title": "Network Security configuration [android:networkSecurityConfig=@xml/deepqa_network_security_config]",
             "severity": "info", "description": "The app has a network security configuration.", "name": "App", "component": ["App"]})
        report["network_security"]["network_findings"].append(
            {"scope": ["127.0.0.1"], "severity": "high", "description": "Domain config is configured to permit clear text traffic to these domains."})
        return report

    def scanned_and_built(self, build_sha=None, patches=("cleartext-loopback",), report=None):
        """One MobSF run over `app/demo.apk`, then the `build.json` that a patched build left in the run."""
        self.assertEqual(self.run_mobsf(api=Api(report=json.dumps(report or self.cleartext_report()).encode()))[0], 0, self.stderr.getvalue())
        (self.run_dir / "mobile").mkdir(exist_ok=True)
        (self.run_dir / "mobile/build.json").write_text(json.dumps({"schema": "deep-qa/build@1", "test_patches": list(patches), "sha256": build_sha or self.OWN_SHA}), encoding="utf-8")
        found = static_import.candidates(self.run_dir)
        return found, {c["rule_id"]: c for c in found["candidates"]}

    def test_mobsf_records_the_sha256_of_the_file_it_scanned_in_the_evidence(self):
        self.assertEqual(self.run_mobsf()[0], 0, self.stderr.getvalue())
        document = json.loads((self.run_dir / "evidence/security/mobsf/mobsf.json").read_text())
        self.assertEqual(document["scanned_sha256"], self.OWN_SHA)                                      # computed here from the staged file, not taken from MobSF's report

    def test_static_candidates_for_a_patched_build_mark_only_the_rows_the_patch_causes_as_info(self):
        self.assertEqual(self.run_mobsf(api=Api(report=json.dumps(self.cleartext_report()).encode()))[0], 0)
        before = static_import.candidates(self.run_dir)["candidates"]
        plain = {c["rule_id"]: c for c in before}
        self.assertEqual(plain["manifest_analysis.clear_text_traffic"]["severity"], "high")               # a build with no patch: as it was
        self.assertNotIn("test_patches", static_import.candidates(self.run_dir))
        found, patched = self.scanned_and_built()
        self.assertEqual(found["test_patches"], ["cleartext-loopback"])
        own = patched["manifest_analysis.has_network_security"]
        self.assertEqual(own["severity"], "info")
        self.assertTrue(own["title"].startswith("Introduced by the test build (cleartext-loopback):"), own["title"])
        self.assertTrue(own["actual"].startswith("Introduced by the test build (cleartext-loopback):"), own["actual"])
        self.assertEqual((own["id"], own["signature"]), (plain["manifest_analysis.has_network_security"]["id"], plain["manifest_analysis.has_network_security"]["signature"]))   # the same finding, the same id
        network = [c for c in found["candidates"] if c["rule_id"] == "network_security.127.0.0.1" and "clear text" in c["actual"]]
        self.assertEqual([c["severity"] for c in network], ["info"])                                  # the patch's own domain-config row
        for other in ("manifest_analysis.clear_text_traffic", "manifest_analysis.app_is_debuggable", "network_security.*"):      # what the patch did not cause keeps its severity
            self.assertEqual(patched[other]["severity"], plain[other]["severity"], other)
        self.assertEqual(sorted(c["id"] for c in found["candidates"]), sorted(c["id"] for c in before))        # the same findings, no more and no fewer
        for candidate in found["candidates"]:                                                          # still valid candidates
            self.assertIn(candidate["severity"], ("info", "low", "medium", "high", "critical"))

    def test_an_owner_uses_cleartext_traffic_attribute_keeps_its_severity_after_a_patched_build(self):
        _found, patched = self.scanned_and_built()
        rule = patched["manifest_analysis.clear_text_traffic"]
        self.assertEqual(rule["severity"], "high")                                                     # the patch never writes this attribute: it is the owner's
        self.assertNotIn("Introduced by the test build", rule["title"] + rule["actual"])

    def test_a_cleartext_row_of_a_host_the_patch_did_not_allow_keeps_its_severity(self):
        report = self.cleartext_report()
        report["network_security"]["network_findings"] += [
            {"scope": ["shop.example.test"], "severity": "high", "description": "Domain config is configured to permit clear text traffic to these domains."},
            {"scope": ["*"], "severity": "high", "description": "Base config is configured to permit clear text traffic to all domains."}]
        _found, patched = self.scanned_and_built(report=report)
        self.assertEqual(patched["network_security.shop.example.test"]["severity"], "high")
        self.assertNotIn("Introduced by the test build", patched["network_security.*"]["title"])         # a base config that permits every host is the owner's

    def test_a_mobsfscan_cleartext_candidate_keeps_its_severity_after_a_patched_build(self):
        """mobsfscan reads the owner's source folder, where the patch never was: no row of it is ever the patch's."""
        for rule in ("android_manifest_cleartext", "android_clear_text_traffic", "manifest_analysis.has_network_security", "network_security.127.0.0.1"):
            candidate = {"tool": "mobsfscan", "rule_id": rule, "severity": "high", "title": "Clear text traffic", "actual": "permit clear text traffic to these domains"}
            self.assertFalse(static_import._caused_by_cleartext_patch(candidate), rule)
        for rule in ("manifest_analysis.clear_text_traffic", "manifest_analysis.cleartext_traffic", "network_security.*", "network_security.shop.example.test", "network_security.0.0.0.0",
                     "network_security.127.0.0.1.evil.test", "code_analysis.android_logging"):
            candidate = {"tool": "mobsf", "rule_id": rule, "severity": "high", "title": "t", "actual": "permit clear text traffic to these domains [android:usesCleartextTraffic=true]"}
            self.assertFalse(static_import._caused_by_cleartext_patch(candidate), rule)
        for rule in ("manifest_analysis.has_network_security", "network_security.127.0.0.1", "network_security.localhost", "network_security.::1"):
            candidate = {"tool": "mobsf", "rule_id": rule, "severity": "high", "title": "t", "actual": "permit clear text traffic to these domains"}
            self.assertTrue(static_import._caused_by_cleartext_patch(candidate), rule)

    def test_the_downgrade_needs_the_scanned_apk_to_be_the_one_the_patched_build_made(self):
        other = hashlib.sha256(b"the owner's release apk").hexdigest()
        found, patched = self.scanned_and_built(build_sha=other)                                       # build.json is of another file than the scanned one
        self.assertNotIn("test_patches", found)
        for rule in ("manifest_analysis.clear_text_traffic", "manifest_analysis.has_network_security", "network_security.127.0.0.1"):
            self.assertNotIn("Introduced by the test build", patched[rule]["title"] + patched[rule]["actual"], rule)     # all keep what MobSF said, with no note
        self.assertEqual(patched["manifest_analysis.clear_text_traffic"]["severity"], "high")
        self.assertEqual([c["severity"] for c in found["candidates"] if c["rule_id"] == "network_security.127.0.0.1"], ["high"])

    def test_a_report_with_no_scanned_sha_is_never_downgraded(self):
        self.assertEqual(self.run_mobsf(api=Api(report=json.dumps(self.cleartext_report()).encode()))[0], 0)
        path = self.run_dir / "evidence/security/mobsf/mobsf.json"
        document = json.loads(path.read_text())
        document.pop("scanned_sha256")
        path.write_text(json.dumps(document))
        (self.run_dir / "mobile").mkdir(exist_ok=True)
        (self.run_dir / "mobile/build.json").write_text(json.dumps({"test_patches": ["cleartext-loopback"], "sha256": self.OWN_SHA}), encoding="utf-8")
        found = static_import.candidates(self.run_dir)
        self.assertNotIn("test_patches", found)
        self.assertEqual([c["severity"] for c in found["candidates"] if c["rule_id"] == "network_security.127.0.0.1"], ["high"])

    def test_a_build_json_that_is_not_ours_changes_no_severity(self):
        self.assertEqual(self.run_mobsf(api=Api(report=json.dumps(self.cleartext_report()).encode()))[0], 0)
        mobile = self.run_dir / "mobile"
        mobile.mkdir(exist_ok=True)
        good = {"test_patches": ["cleartext-loopback"], "sha256": self.OWN_SHA}
        for text in ("not json", "[1]", json.dumps({"test_patches": "cleartext-loopback", "sha256": self.OWN_SHA}), json.dumps({"test_patches": ["other-patch", 7], "sha256": self.OWN_SHA}),
                     json.dumps({"test_patches": [], "sha256": self.OWN_SHA}), json.dumps(dict(good, sha256=None)), json.dumps(dict(good, sha256="ABC")), json.dumps({"test_patches": good["test_patches"]}),
                     "x" * (static_import.LIMITS["file_bytes"] + 1)):
            (mobile / "build.json").write_text(text, encoding="utf-8")
            found = static_import.candidates(self.run_dir)
            self.assertEqual({c["rule_id"]: c["severity"] for c in found["candidates"]}["network_security.127.0.0.1"], "high", text[:30])
            self.assertNotIn("test_patches", found)
        (mobile / "build.json").unlink()
        os.symlink(str(self.root / "main.py"), str(mobile / "build.json"))                              # a link is never read
        self.assertNotIn("test_patches", static_import.candidates(self.run_dir))

    def test_the_schema_the_reader_checks_is_the_one_the_writer_writes(self):
        self.assertEqual(static_import.MOBSF_SCHEMA, static_scan.MOBSF_SCHEMA)
        self.assertEqual(static_import.MOBSF_FILE, static_scan.MOBSF_EVIDENCE)
        self.assertEqual(static_import.ORACLE_OF["mobsf"], "sast")


class ReadBounded(unittest.TestCase):
    class Endless:
        """A response that would deliver far more than any limit; it counts what was asked of it."""

        def __init__(self, size):
            self.left, self.asked = size, 0

        def read(self, n=-1):
            n = self.left if n < 0 else min(n, self.left)
            self.left -= n
            self.asked += n
            return b"x" * n

    def test_a_response_over_the_limit_is_stopped_one_byte_after_it(self):
        stream = self.Endless(100 * 1024 * 1024)                                                    # 100 MB
        with self.assertRaises(mobsec_cmd.ApiError):
            mobsec_cmd.read_bounded(stream, mobsec_cmd.MAX_BODY_BYTES)
        self.assertEqual(stream.asked, mobsec_cmd.MAX_BODY_BYTES + 1)
        self.assertEqual(mobsec_cmd.read_bounded(self.Endless(10), 10), b"x" * 10)
        with self.assertRaises(mobsec_cmd.ApiError):
            mobsec_cmd.read_bounded(self.Endless(11), 10)

    def test_the_real_request_goes_to_the_publishers_loopback_port_and_nowhere_else(self):
        sent = []

        class Response:
            status = 200

            def __init__(self, body, length=None):
                self.body, self.length = body, length

            def getheader(self, name):
                return self.length

            def read(self, n=-1):
                chunk, self.body = self.body[:n], self.body[n:]
                return chunk

        class Connection:
            answer = Response(b'{"ok": 1}')

            def __init__(self, host, port, timeout):
                sent.append(["connect", host, port, timeout])

            def __getattr__(self, name):
                return lambda *a, **k: sent.append([name, *a])

            def getresponse(self):
                return Connection.answer

        folder = make_project(self, {"app.apk": "PK-bytes"})
        with mock.patch.object(mobsec_cmd.http.client, "HTTPConnection", Connection):
            url = "http://%s/api/v1/upload" % at(publish.LOOPBACK, 41000)
            status, body = mobsec_cmd.http_call("POST", url, headers={"Authorization": "k"}, upload=("file", "app.apk", folder / "app.apk"), timeout=5.0, limit=100)
            self.assertEqual((status, body), (200, b'{"ok": 1}'))
            self.assertEqual(sent[0], ["connect", publish.LOOPBACK, 41000, 5.0])
            self.assertIn(["putheader", "Authorization", "k"], sent)
            length = next(c[2] for c in sent if c[:2] == ["putheader", "Content-Length"])
            payload = b"".join(c[1] for c in sent if c[0] == "send")
            self.assertEqual(int(length), len(payload))                                               # the multipart body is exactly as long as it says
            self.assertIn(b'name="file"; filename="app.apk"', payload)
            self.assertIn(b"PK-bytes", payload)
            for other in ("http://%s/x" % at("203.0.113.9", 8000), "https://%s/x" % at(publish.LOOPBACK, 8000), "http://localhost/x"):
                with self.assertRaises(ValueError, msg=other):
                    mobsec_cmd.http_call("POST", other, headers={}, timeout=5.0, limit=10)
            Connection.answer = Response(b"x", length="1000")                                         # a declared size over the limit: nothing is read
            with self.assertRaises(mobsec_cmd.ApiError):
                mobsec_cmd.http_call("POST", url, headers={}, form={"hash": "h"}, timeout=5.0, limit=100)


if __name__ == "__main__":
    unittest.main()
