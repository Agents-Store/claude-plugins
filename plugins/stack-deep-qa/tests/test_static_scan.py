from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import re
import tempfile
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import secrets_scrub
import static_scan

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

RUN = "20261204-101500-abcd"
LOCK = provision.load_lock()
FAKE = "fake-example-secret-value"


def call(argv):
    """`static_scan.main(argv)` with its report and warnings kept out of the test output."""
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return static_scan.main(argv)


# a mount source is a folder that exists (`provision._check_mount`): the installs, the databases and the output folder that the commands name are made once, in a folder that is removed at exit
_MADE = tempfile.TemporaryDirectory(prefix="deep-qa-static-test-")
atexit.register(_MADE.cleanup)
MADE_ENV = {"DEEP_QA_TOOLS_DIR": str(Path(_MADE.name) / "tools")}
OUT = Path(_MADE.name) / "out"
OUT.mkdir()
for _folder in (provision.install_dir("opengrep", LOCK, MADE_ENV), provision.install_dir("mobsfscan", LOCK, MADE_ENV) / static_scan.MOBSFSCAN_VENV,
                *(provision.tools_dir(MADE_ENV) / found for found in static_scan.DB_DIR.values())):
    _folder.mkdir(parents=True)


def argv_of(name, root, **extra):
    return static_scan.scanner_argv(name, root=root, out=OUT, lock=LOCK, environ=extra.get("environ", MADE_ENV))


class Scan(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"app.py": "print(1)\n", "package-lock.json": "{}",
                                        ".github/workflows/ci.yml": "on: push\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.tools = make_project(self, {})
        self.environ = {"DEEP_QA_TOOLS_DIR": str(self.tools)}
        patcher = mock.patch.dict(os.environ, self.environ)
        patcher.start()
        self.addCleanup(patcher.stop)

    def notes(self):
        ledger = self.run_dir / "ledger.jsonl"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.is_file() else []
        return [r["detail"] for r in rows if r["event"] == "note"]

    def test_static_scanners_run_without_network_and_read_only(self):
        for name in static_scan.SCANNERS:
            argv = argv_of(name, self.root)
            joined = " ".join(argv)
            self.assertIn("--network none", joined, name)
            self.assertIn("--read-only", joined, name)
            self.assertIn("%s:/src:ro" % self.root, joined, name)
            self.assertIn("%s:/out:rw" % OUT, joined, name)
            for banned in ("--validation", "--unsafe-auto-load-config", "--probe", "--call-analysis"):
                self.assertNotIn(banned, joined, name)
        self.assertIn("--no-verification", argv_of("trufflehog", self.root))
        trivy = argv_of("trivy", self.root)
        for flag in ("--skip-db-update", "--skip-java-db-update", "--skip-check-update", "--offline-scan",
                     "--disable-telemetry", "--skip-version-check"):
            self.assertIn(flag, trivy)

    def test_each_scanner_command_line(self):
        og = argv_of("opengrep", self.root)
        self.assertIn("debian@sha256:", " ".join(og))
        tail = og[og.index("/tools/opengrep/opengrep"):]
        self.assertEqual(tail[1], "scan")
        configs = [tail[i + 1] for i, w in enumerate(tail) if w == "--config"]
        self.assertEqual(sorted(configs), sorted("/rules/%s" % p.name for p in (SECQA.parent / "assets/opengrep").glob("*.json")))
        self.assertTrue(configs)                                      # a folder would skip every .json file
        self.assertNotIn("--metrics", og)                             # 2.1.0 has no such flag
        self.assertEqual(tail[-4:], ["--sarif", "-o", "/out/opengrep.sarif", "/src"])
        osv = argv_of("osv-scanner", self.root)
        self.assertEqual(osv[osv.index("scan"):osv.index("scan") + 3], ["scan", "source", "-r"])
        for word in ("--offline", "--format", "sarif", "--output-file", "/out/osv.sarif"):
            self.assertIn(word, osv)
        self.assertIn("OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY=/db", osv)
        self.assertTrue(any(w.endswith(":/db:ro") for w in osv))
        syft = argv_of("syft", self.root)
        self.assertIn("SYFT_CHECK_FOR_APP_UPDATE=false", syft)
        self.assertEqual(syft[-3:], ["dir:/src", "-o", "cyclonedx-json=/out/sbom.cdx.json"])
        zizmor = argv_of("zizmor", self.root)
        self.assertEqual(zizmor[-4:], ["--offline", "--format", "sarif", "/src"])      # the whole project: the SARIF then names `.github/workflows/ci.yml`, not `ci.yml`
        betterleaks = argv_of("betterleaks", self.root)
        self.assertIn("--redact=100", betterleaks)
        self.assertEqual(betterleaks[betterleaks.index("dir"):betterleaks.index("dir") + 2], ["dir", "/src"])
        trufflehog = argv_of("trufflehog", self.root)
        self.assertEqual(trufflehog[trufflehog.index("--entrypoint") + 1], "trufflehog")      # not the bash wrapper
        self.assertEqual(trufflehog[-5:], ["filesystem", "/src", "--json", "--no-verification", "--no-update"])
        for name in static_scan.SCANNERS:                       # a tool with a lock `home` has that memory folder, the others `/tmp` (A5)
            self.assertEqual([w for w in argv_of(name, self.root) if w.startswith("HOME=")], ["HOME=" + LOCK["tools"][name].get("home", "/tmp")], name)
        mobsfscan = argv_of("mobsfscan", self.root)
        self.assertEqual(mobsfscan[mobsfscan.index("--entrypoint") + 1], "python3")
        self.assertEqual(mobsfscan[mobsfscan.index("python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"):][1:],
                         ["-B", "-m", "mobsfscan", "--sarif", "-o", "/out/mobsfscan.sarif", "--no-fail", "/src"])

    def test_trivy_command_line_has_no_licence_scanner(self):                     # F8: a licence is no security finding
        trivy = argv_of("trivy", self.root)
        self.assertEqual(trivy[trivy.index("--scanners") + 1], "vuln,misconfig")
        self.assertNotIn("license", " ".join(trivy))

    def test_unknown_scanner_is_a_value_error(self):
        with self.assertRaises(ValueError):
            argv_of("semgrep", self.root)

    def test_every_scanner_sees_an_empty_folder_where_the_state_folder_is(self):      # controller ruling C1
        # `.deep-qa/` is the plugin's own state (runs, raw tool output, evidence): scanning it made Betterleaks report 35 results
        # in a project that had run the API tools, against 3 in a clean copy. An empty memory folder hides it from every scanner.
        self.assertTrue((self.root / ".deep-qa").is_dir())
        for name in static_scan.SCANNERS:
            argv = argv_of(name, self.root)
            hidden = [w for w in argv if w.startswith("/src/.deep-qa:")]
            self.assertEqual(len(hidden), 1, name)
            self.assertEqual(argv[argv.index(hidden[0]) - 1], "--tmpfs", name)
            self.assertIn("%s:/src:ro" % self.root, " ".join(argv), name)                  # the project itself stays read-only
            self.assertNotIn(":/out:ro", " ".join(argv), name)

    def test_nothing_is_hidden_when_the_project_has_no_state_folder(self):
        # a memory folder cannot be mounted into a read-only mount that lacks the folder: the engine refuses to start
        bare = make_project(self, {"app.py": "print(1)\n"})
        for name in static_scan.SCANNERS:
            self.assertFalse(any(".deep-qa" in w for w in argv_of(name, bare)), name)

    def test_update_db_needs_yes(self):
        calls = []
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy"]), 3)
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "osv-scanner"]), 3)
        self.assertEqual(calls, [])

    def test_update_db_is_the_one_networked_run(self):
        calls = []
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy", "--yes"]), 0)
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "osv-scanner", "--yes"]), 0)
        runs = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(runs), 3)                                  # trivy db, trivy java db, osv databases
        for argv in runs:
            self.assertIn("--network bridge", " ".join(argv))
        self.assertIn("--download-db-only", runs[0])
        self.assertIn("--download-java-db-only", runs[1])
        self.assertIn("--download-offline-databases", runs[2])
        self.assertIn("--offline-vulnerabilities", runs[2])
        self.assertTrue(any(w == "%s:/cache:rw" % (self.tools / "trivy-db") for w in runs[0]))
        self.assertTrue(any(w == "%s:/db:rw" % (self.tools / "osv-db") for w in runs[2]))
        self.assertTrue(any(w == "%s:/src:ro" % self.root.resolve() for w in runs[2]))

    def test_update_db_runs_carry_the_unscoped_run_label(self):                     # Review Focus 5
        calls = []
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "", "")):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy", "--yes"]), 0)
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "osv-scanner", "--yes"]), 0)
        runs = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(runs), 3)
        for argv in runs:
            self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=unscoped")
            self.assertEqual(argv.count("--label"), 1)
        self.assertEqual(provision.UNSCOPED_RUN, "unscoped")

    def test_trivy_downloads_unpack_in_the_cache_mount_not_in_memory(self):       # live: the Java database filled /tmp
        # Trivy downloads an archive next to where it unpacks it; the container's /tmp is a 512 MB memory folder and the Java
        # database is larger, so the temporary files go to a folder of the cache mount, which is gone when the run ends
        seen = []

        def runner(argv, **kw):
            seen.append((argv, (self.tools / "trivy-db" / "tmp").is_dir()))
            return 0, "", ""

        with mock.patch.object(static_scan, "RUNNER", runner):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy", "--yes"]), 0)
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "osv-scanner", "--yes"]), 0)
        runs = [(a, there) for a, there in seen if a[:2] == ["docker", "run"]]
        for argv, there in runs[:2]:
            self.assertIn("TMPDIR=/cache/tmp", argv)
            self.assertTrue(there)
        self.assertNotIn("TMPDIR=/cache/tmp", runs[2][0])
        self.assertFalse((self.tools / "trivy-db" / "tmp").exists())

    def test_update_db_stops_when_the_image_is_missing(self):
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "no such image")):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy", "--yes"]), 4)

    def test_every_scan_container_carries_the_run_label(self):                      # final review I4
        for name in static_scan.SCANNERS:
            argv = static_scan.scanner_argv(name, root=self.root, out=OUT, lock=LOCK, environ=MADE_ENV, run=RUN)
            self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=" + RUN, name)
            self.assertNotIn("--label", argv_of(name, self.root), name)              # no run, no label

    def test_a_timed_out_scan_removes_the_containers_of_its_run(self):               # final review I4
        calls = []

        def fake(argv, **kw):
            calls.append(list(argv))
            if argv[:2] == ["docker", "ps"]:
                rows = [{"ID": "0123456789ab", "Names": "pensive_ride", "State": "running", "Labels": "deep-qa.run=" + RUN},
                        {"ID": "ba9876543210", "Names": "other", "State": "running",
                         "Labels": "deep-qa.run=20261204-101501-beef"}]
                return 0, "\n".join(json.dumps(r) for r in rows), ""
            if argv[:2] == ["docker", "run"]:
                return 124, "", "docker: timed out"
            return 0, "", ""
        with mock.patch.object(static_scan, "RUNNER", fake):
            self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN, "--tool", "betterleaks"]), 0)
        self.assertIn(["docker", "rm", "-f", "0123456789ab"], calls)
        self.assertNotIn(["docker", "rm", "-f", "ba9876543210"], calls)
        run = next(c for c in calls if c[:2] == ["docker", "run"])
        self.assertEqual(run[run.index("--label") + 1], "deep-qa.run=" + RUN)

    def test_raw_secrets_never_reach_evidence(self):
        raw = (PLUGIN / "tests/fixtures/trufflehog/out.ndjson").read_text()
        holder = {}

        def fake(argv, **kw):
            mounts = [w for w in argv if w.endswith(":/out:rw")]
            if not mounts:                                                 # ruling M26: `docker image inspect`
                return 0, "", ""
            holder["raw_dir"] = Path(mounts[0].split(":")[0])
            return 0, raw, ""                                              # TruffleHog prints its report on stdout
        with mock.patch.object(static_scan, "RUNNER", fake):
            self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN, "--tool", "trufflehog"]), 0)
        evidence = self.root / ".deep-qa/runs" / RUN / "evidence/security/trufflehog"
        text = "".join(p.read_text() for p in evidence.rglob("*") if p.is_file())
        self.assertTrue(text)
        for needle in ('"Raw"', '"RawV2"', '"Redacted"', '"ExtraData"', '"SecretParts"', FAKE):
            self.assertNotIn(needle, text)
        self.assertFalse(holder["raw_dir"].exists())
        self.assertFalse(str(holder["raw_dir"]).startswith(str(self.root)))
        self.assertEqual(self.notes()[0]["scanner"], "trufflehog")
        self.assertEqual((self.notes()[0]["exit"], self.notes()[0]["results"]), (0, 3))

    def test_a_truffle_row_without_a_line_is_kept_and_reaches_a_candidate(self):       # final review I5
        import static_import
        rows = [{"SourceMetadata": {"Data": {"Filesystem": {"file": "/src/app/.env"}}}, "DetectorName": "AWS",
                 "Raw": FAKE, "RawV2": FAKE, "Redacted": "fake-exa...", "ExtraData": {"a": FAKE}},
                {"SourceMetadata": {"Data": {"Filesystem": {"file": "/src/b.py", "line": 7}}}, "DetectorName": "Slack",
                 "Raw": FAKE},
                {"SourceMetadata": {"Data": {"Filesystem": {"file": "/src/c.py", "line": "x"}}}, "DetectorName": "Github",
                 "Raw": FAKE},
                {"SourceMetadata": {"Data": {"Filesystem": {"line": 3}}}, "DetectorName": "NoFile", "Raw": FAKE},
                {"SourceMetadata": {}, "Raw": FAKE}]
        text = "\n".join(json.dumps(r) for r in rows)

        def fake(argv, **kw):
            return (0, text, "") if argv[:2] == ["docker", "run"] else (0, "", "")
        with mock.patch.object(static_scan, "RUNNER", fake):
            self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN, "--tool", "trufflehog"]), 0)
        kept = [json.loads(line) for line in (self.run_dir / "evidence/security/trufflehog/trufflehog.ndjson")
                .read_text().splitlines()]
        self.assertEqual([r["DetectorName"] for r in kept], ["AWS", "Slack", "Github"])
        self.assertEqual(kept[0]["SourceMetadata"]["Data"]["Filesystem"], {"file": "/src/app/.env"})
        self.assertEqual(kept[1]["SourceMetadata"]["Data"]["Filesystem"], {"file": "/src/b.py", "line": 7})
        self.assertEqual(kept[2]["SourceMetadata"]["Data"]["Filesystem"], {"file": "/src/c.py"})
        self.assertNotIn(FAKE, (self.run_dir / "evidence/security/trufflehog/trufflehog.ndjson").read_text())
        self.assertEqual(self.notes()[0]["results"], 3)
        found = static_import.candidates(self.run_dir)
        self.assertEqual(sorted(c["location"].get("file") for c in found["candidates"]), ["app/.env", "b.py", "c.py"])
        self.assertNotIn(FAKE, json.dumps(found))

    def scan(self, tool, code, *, out="", report=None, err="scanner said: token=abc123def456 stopped"):
        """Run one scanner through a fake runner; `report` is written into its `/out` folder as `(name, text)`. What the command printed on stderr is kept in `self.warned`."""
        def fake(argv, **kw):
            if argv[:2] != ["docker", "run"]:
                return 0, "", ""
            if report is not None:
                folder = Path(next(w for w in argv if w.endswith(":/out:rw")).split(":")[0])
                (folder / report[0]).write_text(report[1])
            return code, out, err
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", fake), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(static_scan.main(["--root", str(self.root), "run", "--run", RUN, "--tool", tool]), 0)
        self.warned = stderr.getvalue()
        (row,) = json.loads(stdout.getvalue())["scanners"]
        note = [n for n in self.notes() if n.get("scanner") == tool][-1]
        return row, note

    def test_a_scanner_that_crashed_or_timed_out_is_failed_not_ran(self):             # final review I3
        sarif = (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text()
        for code in (2, 124, 125, 126, 127, 137, -9):
            row, note = self.scan("betterleaks", code, report=("betterleaks.sarif", sarif))
            self.assertEqual((row["status"], row["exit"], row["results"]), ("failed", code, 0), code)
            self.assertEqual((note["status"], note["exit"], note["results"]), ("failed", code, 0), code)
            self.assertNotIn("abc123def456", json.dumps([row, note]))
            self.assertIn("scanner said", note["error"])
            evidence = self.run_dir / "evidence/security/betterleaks"
            self.assertEqual(list(evidence.glob("*")) if evidence.exists() else [], [], code)    # a failed scan leaves nothing
        for code in (0, 1):
            row, note = self.scan("betterleaks", code, report=("betterleaks.sarif", sarif))
            self.assertEqual((row["status"], note["status"]), ("ran", "ran"), code)
            self.assertGreater(row["results"], 0)

    def test_a_scanner_whose_report_is_missing_is_failed(self):                        # final review I3
        row, note = self.scan("betterleaks", 0)
        self.assertEqual((row["status"], note["status"], row["results"]), ("failed", "failed", 0))
        self.assertIn("no report file betterleaks.sarif", note["error"])
        row, note = self.scan("syft", 0)
        self.assertEqual(row["status"], "failed")

    def test_trufflehog_with_nothing_to_report_is_a_clean_run(self):                  # final review I3
        row, note = self.scan("trufflehog", 0, out="")
        self.assertEqual((row["status"], note["status"], row["results"]), ("ran", "ran", 0))

    def test_raw_folder_is_removed_when_the_scanner_fails(self):
        holder = {}

        def fake(argv, **kw):
            mounts = [w for w in argv if w.endswith(":/out:rw")]
            if mounts:
                holder["raw_dir"] = Path(mounts[0].split(":")[0])
                (holder["raw_dir"] / "betterleaks.sarif").write_text(
                    (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text())
                raise RuntimeError("the runner broke")
            return 0, "", ""
        with mock.patch.object(static_scan, "RUNNER", fake):
            with self.assertRaises(RuntimeError):
                call(["--root", str(self.root), "run", "--run", RUN, "--tool", "betterleaks"])
        self.assertFalse(holder["raw_dir"].exists())
        self.assertFalse((self.run_dir / "evidence/security/betterleaks").exists())

    def test_sarif_snippets_and_context_are_dropped(self):
        for name, tool in (("betterleaks.sarif", "betterleaks"), ("zizmor.sarif", "zizmor")):
            raw = self.tools / ("raw-" + tool)
            raw.mkdir()
            (raw / name).write_text((PLUGIN / "tests/fixtures/sarif" / name).read_text())
            dest = self.tools / ("scrubbed-" + tool)
            kept = static_scan.scrub_secrets(tool, raw, dest)
            self.assertEqual(kept, 2)
            text = (dest / name).read_text()
            for needle in (FAKE, '"snippet"', '"contextRegion"', "logicalLocations"):
                self.assertNotIn(needle, text, (tool, needle))
            doc = json.loads(text)
            self.assertEqual(len(doc["runs"][0]["results"]), 2)
            self.assertTrue(doc["runs"][0]["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"])

    def test_messages_are_masked(self):
        doc = {"runs": [{"tool": {"driver": {"name": "opengrep"}},
                         "results": [{"ruleId": "r", "message": {"text": "found api_key=abcdef0123456789abcdef in config"}}]}]}
        raw = self.tools / "raw"
        raw.mkdir()
        (raw / "opengrep.sarif").write_text(json.dumps(doc))
        dest = self.tools / "dest"
        static_scan.scrub_secrets("opengrep", raw, dest)
        self.assertNotIn("abcdef0123456789abcdef", (dest / "opengrep.sarif").read_text())

    def test_a_file_that_breaks_a_limit_is_not_copied(self):
        raw = self.tools / "raw"
        raw.mkdir()
        (raw / "deep.sarif").write_text('{"runs": ' + "[" * 5000 + "]" * 5000 + "}")
        (raw / "bad.sarif").write_bytes(b"\xff\xfe{}")
        dest = self.tools / "dest"
        self.assertEqual(static_scan.scrub_secrets("opengrep", raw, dest), 0)
        self.assertEqual(list(dest.glob("*")), [])

    def test_run_skips_what_is_not_installed_and_says_so(self):
        def fake(argv, **kw):
            return (1, "", "no such image") if argv[:3] == ["docker", "image", "inspect"] else (0, "", "")
        with mock.patch.object(static_scan, "RUNNER", fake):
            self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN]), 0)
        skipped = {n["scanner"]: n["skipped"] for n in self.notes() if "skipped" in n}
        self.assertEqual(sorted(skipped), sorted(["opengrep", "osv-scanner", "syft", "trivy", "zizmor", "betterleaks", "trufflehog"]))
        self.assertIn("opengrep", skipped["opengrep"])

    def test_run_applies_only_what_the_project_has(self):
        bare = make_project(self, {"main.py": "print(1)\n"})
        (bare / ".deep-qa/runs" / RUN).mkdir(parents=True)
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "")):
            self.assertEqual(call(["--root", str(bare), "run", "--run", RUN]), 0)
        ledger = (bare / ".deep-qa/runs" / RUN / "ledger.jsonl").read_text()
        for absent in ("osv-scanner", "syft", "trivy", "zizmor"):
            self.assertNotIn('"%s"' % absent, ledger)
        self.assertIn('"betterleaks"', ledger)

    def test_plan_lists_the_scanners_that_apply(self):
        r = run_py(SECQA / "static_scan.py", "--root", str(self.root), "plan", "--run", RUN, cwd=self.root,
                   env=self.environ)
        self.assertEqual(r.returncode, 0, r.stderr)
        plan = json.loads(r.stdout)
        self.assertEqual([p["tool"] for p in plan["scanners"] if p["applies"]], [n for n in static_scan.SCANNERS if n != "mobsfscan"])   # no mobile surface
        bare = make_project(self, {"main.py": "x = 1\n"})
        (bare / ".deep-qa/runs" / RUN).mkdir(parents=True)
        r = run_py(SECQA / "static_scan.py", "--root", str(bare), "plan", "--run", RUN, cwd=bare, env=self.environ)
        applies = [p["tool"] for p in json.loads(r.stdout)["scanners"] if p["applies"]]
        self.assertEqual(applies, ["opengrep", "betterleaks", "trufflehog"])

    def plan(self, runner):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", runner), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(static_scan.main(["--root", str(self.root), "plan", "--run", RUN]), 0)
        self.warned = err.getvalue()
        return {p["tool"]: p for p in json.loads(out.getvalue())["scanners"]}

    def test_plan_names_everything_that_is_still_missing(self):                # ruling T12-r1
        plan = self.plan(lambda argv, **kw: (1, "", "no such image"))
        install = "provision.py install --tool %s"
        self.assertEqual(plan["opengrep"]["missing"], [install % "opengrep", install % "debian-slim"])
        self.assertEqual(plan["osv-scanner"]["missing"], [install % "osv-scanner", "static_scan.py update-db --tool osv-scanner"])
        self.assertEqual(plan["trivy"]["missing"], [install % "trivy", "static_scan.py update-db --tool trivy"])
        for tool in ("syft", "zizmor", "betterleaks", "trufflehog"):
            self.assertEqual(plan[tool]["missing"], [install % tool], tool)
        for tool in ("trivy", "osv-scanner"):                                    # F16: a database download needs the human's yes, and the plan says so
            self.assertIs(plan[tool]["download_needs_yes"], True, tool)
            self.assertIn("%s: update-db downloads from the internet: ask the human first, then pass --yes" % tool, self.warned)
        for tool in ("opengrep", "syft", "zizmor", "betterleaks", "trufflehog"):
            self.assertNotIn("download_needs_yes", plan[tool], tool)
            self.assertNotIn("%s: update-db" % tool, self.warned)

    def test_plan_has_nothing_missing_when_everything_is_there(self):
        for tool in ("trivy-db/db/trivy.db", "osv-db/x/all.zip"):
            path = self.tools / tool
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        with mock.patch.object(provision, "release_path", lambda *a, **kw: self.tools / "opengrep"):
            plan = self.plan(lambda argv, **kw: (0, "", ""))
        self.assertEqual({t: p["missing"] for t, p in plan.items() if p["applies"]}, {t: [] for t in static_scan.SCANNERS if t != "mobsfscan"})
        self.assertFalse([t for t, p in plan.items() if "download_needs_yes" in p])
        self.assertEqual(self.warned, "")

    def test_a_skipped_opengrep_names_the_binary_and_the_image(self):
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "")):
            call(["--root", str(self.root), "run", "--run", RUN, "--tool", "opengrep"])
        (note,) = [n for n in self.notes() if n["scanner"] == "opengrep"]
        self.assertIn("provision.py install --tool opengrep", note["skipped"])
        self.assertIn("provision.py install --tool debian-slim", note["skipped"])

    def test_skill_step_two_installs_everything_the_scans_need(self):
        text = (SECQA.parent / "SKILL.md").read_text().split("## Order of work: static")[1].split("## Dynamic security")[0]   # the dynamic tools have their own section
        installed = set(re.findall(r"provision\.py\" install --tool ([a-z0-9-]+) --yes", text))
        needed = set(static_scan.SCANNERS) | {static_scan._image_tool(name) for name in static_scan.SCANNERS}     # opengrep and mobsfscan each run in another image
        self.assertEqual(installed, needed)
        order = [m.group(0) for m in re.finditer(r"install --tool osv-scanner|update-db --tool osv-scanner", text)]
        self.assertEqual(order, ["install --tool osv-scanner", "update-db --tool osv-scanner"])   # the image comes first

    # ---------------------------------------------------------------- F1, F3, F15, F17, F18, A1, A2

    def test_workflows_in_a_sub_folder_apply(self):                                # F1
        nested = make_project(self, {"pkg-a/.github/workflows/ci.yml": "on: push\n", "pkg-a/app.py": "x = 1\n"})
        found, why = static_scan.applies("zizmor", nested)
        self.assertTrue(found)
        self.assertIn("pkg-a/.github/workflows", why)
        self.assertEqual(static_scan.find_workflows(nested), "pkg-a/.github/workflows")
        self.assertTrue(static_scan.has_workflows(nested))
        vendored = make_project(self, {"node_modules/dep/.github/workflows/x.yml": "on: push\n", "main.py": "x = 1\n"})
        self.assertEqual(static_scan.applies("zizmor", vendored), (False, "no .github/workflows file"))
        self.assertIsNone(static_scan.find_workflows(vendored))
        self.assertFalse(static_scan.has_workflows(vendored))
        empty = make_project(self, {".github/workflows/README.md": "no workflow\n"})
        self.assertEqual(static_scan.applies("zizmor", empty), (False, "no .github/workflows file"))
        self.assertEqual(static_scan.applies("zizmor", self.root), (True, "GitHub Actions workflows in .github/workflows"))
        both = make_project(self, {".github/workflows/a.yaml": "on: push\n", "pkg-a/.github/workflows/ci.yml": "on: push\n"})
        self.assertEqual(static_scan.find_workflows(both), ".github/workflows")       # the project's own folder comes first

    def test_a_scanner_killed_for_memory_is_named_and_listed(self):               # F3
        for path in ("osv-db/x/all.zip",):
            (self.tools / path).parent.mkdir(parents=True, exist_ok=True)
            (self.tools / path).write_bytes(b"x")
        sarif = (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text()

        def fake(argv, **kw):
            if argv[:2] != ["docker", "run"]:
                return 0, "", ""
            folder = Path(next(w for w in argv if w.endswith(":/out:rw")).split(":")[0])
            if "osv-scanner" in " ".join(argv) or "/out/osv.sarif" in argv:
                return 137, "", "Killed"
            (folder / "betterleaks.sarif").write_text(sarif)
            return 1, "", ""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", fake), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = static_scan.main(["--root", str(self.root), "run", "--run", RUN, "--tool", "osv-scanner", "--tool", "betterleaks"])
        self.assertEqual(code, 0)                                                 # the rows carry the verdict
        printed = json.loads(stdout.getvalue())
        self.assertEqual(printed["failed"], ["osv-scanner"])
        rows = {r["tool"]: r for r in printed["scanners"]}
        self.assertEqual((rows["osv-scanner"]["status"], rows["osv-scanner"]["exit"]), ("failed", 137))
        self.assertIn("137", rows["osv-scanner"]["error"])
        self.assertIn("memory", rows["osv-scanner"]["error"])
        self.assertEqual(rows["betterleaks"]["status"], "ran")
        self.assertIn("osv-scanner failed (exit 137): its results are missing from the evidence; run static_scan.py run --run %s --tool osv-scanner again" % RUN,
                      stderr.getvalue())
        self.assertNotIn("betterleaks failed", stderr.getvalue())

    def test_a_timed_out_scanner_says_so_and_a_clean_run_lists_nothing_failed(self):    # F3
        row, note = self.scan("betterleaks", 124)
        self.assertIn("timed out", row["error"])
        self.assertIn("betterleaks failed (exit 124)", self.warned)
        stdout = io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (0, "", "")), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(static_scan.main(["--root", str(self.root), "run", "--run", RUN, "--tool", "trufflehog"]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["failed"], [])                 # present, and empty

    def plan_run(self, surfaces):
        """A run whose plan holds one task for each of `surfaces`."""
        import state
        plan = {"schema": state.SCHEMA, "run_id": RUN, "mode": "quick", "created_at": "2026-12-25T00:00:00Z", "token_budget": 1000,
                "tasks": [{"id": "t%02d" % (n + 1), "surface": surface, "title": "demo", "status": "pending", "reason": None,
                           "updated_at": "2026-12-25T00:00:00Z"} for n, surface in enumerate(surfaces)]}
        (self.run_dir / "plan.json").write_text(json.dumps(plan))

    def test_mobsfscan_does_not_apply_when_the_run_has_no_device_step(self):      # F15
        phone = make_project(self, {"Podfile": "platform :ios, '15.0'\n", "App/Main.swift": "import UIKit\n"})
        self.assertEqual(static_scan.applies("mobsfscan", phone), (True, "ios surface"))                # no run folder: as before
        self.plan_run([])
        self.assertTrue(static_scan.applies("mobsfscan", phone, self.run_dir)[0])  # a plan without tasks behaves as today
        self.plan_run(["security", "security"])
        self.assertEqual(static_scan.applies("mobsfscan", phone, self.run_dir),
                         (False, "the run's plan has no android or ios step"))
        self.assertTrue(static_scan.applies("mobsfscan", phone)[0])                # the two-argument call still answers from the project
        self.plan_run(["security", "android"])
        self.assertEqual(static_scan.applies("mobsfscan", phone, self.run_dir), (True, "ios surface"))     # a device step: the project's own surfaces decide
        self.plan_run(["ios"])
        self.assertTrue(static_scan.applies("mobsfscan", phone, self.run_dir)[0])
        self.assertEqual(static_scan.applies("zizmor", phone, self.run_dir)[0], False)    # other scanners ignore the plan

    def test_plan_prints_applies_false_for_mobsfscan_when_the_plan_has_no_device_step(self):   # F15
        mobile = make_project(self, {"Podfile": "platform :ios, '15.0'\n", "App/Main.swift": "import UIKit\n"})
        run_dir = mobile / ".deep-qa/runs" / RUN
        run_dir.mkdir(parents=True)
        import state

        def write(surfaces):
            (run_dir / "plan.json").write_text(json.dumps({"schema": state.SCHEMA, "run_id": RUN, "mode": "quick", "created_at": "x", "token_budget": 1,
                                                          "tasks": [{"id": "t%02d" % (n + 1), "surface": s, "title": "demo", "status": "pending"}
                                                                    for n, s in enumerate(surfaces)]}))

        def rows():
            with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (0, "", "")), contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(static_scan.main(["--root", str(mobile), "plan", "--run", RUN]), 0)
            return {p["tool"]: p for p in json.loads(out.getvalue())["scanners"]}
        write(["security"])
        self.assertEqual((rows()["mobsfscan"]["applies"], rows()["mobsfscan"]["why"]), (False, "the run's plan has no android or ios step"))
        write(["security", "ios"])
        self.assertTrue(rows()["mobsfscan"]["applies"])
        # `run` skips it the same way and says why
        write(["security"])
        stdout = io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (0, "", "")), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(static_scan.main(["--root", str(mobile), "run", "--run", RUN, "--tool", "mobsfscan"]), 0)
        (row,) = json.loads(stdout.getvalue())["scanners"]
        self.assertEqual((row["status"], row["why"]), ("not-applicable", "the run's plan has no android or ios step"))

    def run_scanner(self, name, *, report, err="", src=None, folder=None):
        """`run_one` with a fake runner that writes `report` as `/out/<file>`; returns `(row, stderr)`."""
        wanted = static_scan.REPORT_FILES[name]

        def fake(argv, **kw):
            if argv[:2] != ["docker", "run"]:
                return 0, "", ""
            out = Path(next(w for w in argv if w.endswith(":/out:rw")).split(":")[0])
            if wanted is not None and report is not None:
                (out / wanted).write_text(report)
            return 0, "", err
        stderr = io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", fake), mock.patch.object(static_scan, "_unavailable", lambda *a, **kw: None), \
                contextlib.redirect_stderr(stderr):
            row = static_scan.run_one(name, self.root, self.run_dir, LOCK, MADE_ENV, src)
        return row, stderr.getvalue()

    EMPTY_SARIF = json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "demo"}}, "results": []}]})

    def test_a_scan_with_no_results_says_how_much_it_covered(self):               # F17
        self.assertEqual(len(static_scan._rule_files()), 12)
        row, stderr = self.run_scanner("opengrep", report=self.EMPTY_SARIF, err="Ran 12 rules on 3 files: 0 findings")
        self.assertEqual((row["status"], row["results"]), ("ran", 0))
        self.assertEqual((row["rules"], row["files_scanned"], row["files_in_scope"]), (12, 3, 3))
        self.assertIn("opengrep found nothing in 3 files with 12 rules; a clean result is only as wide as its rule pack (see references/rules.md)", stderr)
        (note,) = [n for n in self.notes() if n.get("scanner") == "opengrep"]
        self.assertEqual((note["rules"], note["files_scanned"], note["files_in_scope"]), (12, 3, 3))
        # no summary line: the field is None and nothing breaks
        row, stderr = self.run_scanner("opengrep", report=self.EMPTY_SARIF, err="no summary here")
        self.assertIsNone(row["files_scanned"])
        self.assertEqual((row["rules"], row["files_in_scope"]), (12, 3))
        self.assertEqual(stderr, "opengrep found nothing in 3 files with 12 rules; a clean result is only as wide as its rule pack (see references/rules.md)\n")   # web-api-security-M6: the exact line, the count included
        row, _ = self.run_scanner("opengrep", report=self.EMPTY_SARIF, err="Scanned 7 files\nRan 12 rules on 99999999999999999999999999 files")
        self.assertIn(row["files_scanned"], (7, None, 99999999999999999999999999))     # tolerant: never a crash
        row, _ = self.run_scanner("opengrep", report=self.EMPTY_SARIF, err="Scanned 4 files.")
        self.assertEqual(row["files_scanned"], 4)
        # a scan that found something says nothing extra
        found = (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text()
        row, stderr = self.run_scanner("opengrep", report=found, err="Ran 12 rules on 3 files: 2 findings")
        self.assertGreater(row["results"], 0)
        self.assertNotIn("found nothing", stderr)
        # mobsfscan: the folder count, no rules
        phone = make_project(self, {"a/Main.java": "class A {}\n", "a/b.xml": "<a/>\n"})
        row, stderr = self.run_scanner("mobsfscan", report=self.EMPTY_SARIF, src=phone)
        self.assertEqual(row["files_in_scope"], 2)
        self.assertNotIn("rules", row)
        self.assertNotIn("files_scanned", row)
        self.assertEqual(stderr, "mobsfscan found nothing in 2 files; a clean result is only as wide as what the tool looks for (see references/scanners.md)\n")

    def test_the_scan_source_has_no_trailing_whitespace(self):                     # web-api-security-M6: the `files = ...` line had some
        lines = (PLUGIN / "skills/security-qa/scripts/static_scan.py").read_text(encoding="utf-8").split("\n")
        self.assertEqual([n + 1 for n, line in enumerate(lines) if line != line.rstrip()], [])

    def test_the_files_in_scope_are_bounded_and_skip_the_state_and_dependency_folders(self):    # F17
        project = make_project(self, {"a.py": "1\n", "src/b.py": "2\n", "node_modules/x/c.js": "3\n", ".git/HEAD": "ref\n", ".deep-qa/x": "4\n"})
        self.assertEqual(static_scan.scope_files(project), 2)
        with mock.patch.object(static_scan, "MAX_WALK_ENTRIES", 2):
            self.assertIsNone(static_scan.scope_files(project))                   # the cap was hit: not a number to rely on
        link = make_project(self, {"real.py": "1\n"})
        (link / "alias.py").symlink_to(link / "real.py")
        self.assertEqual(static_scan.scope_files(link), 1)                         # only regular files

    def test_a_secret_scan_keeps_what_trufflehog_says_it_read(self):              # A1
        jsonl = '{"level":"info-0","ts":"2026-12-25T00:00:00Z","logger":"trufflehog","msg":"finished scanning","chunks":42,"bytes":9001,"verified_secrets":0}'
        row, note = self.scan("trufflehog", 0, out="", err="\n".join(['{"level":"info-0","msg":"running source"}', jsonl]))
        self.assertEqual((row["status"], row["results"]), ("ran", 0))
        self.assertEqual((row["chunks_scanned"], row["bytes_scanned"]), (42, 9001))
        self.assertEqual((note["chunks_scanned"], note["bytes_scanned"]), (42, 9001))
        self.assertNotIn("read nothing", self.warned)
        self.assertIn("trufflehog found nothing in 3 files", self.warned)
        # the console form of the same line
        row, note = self.scan("trufflehog", 0, out="", err="2026-12-25T00:00:00Z info-0 trufflehog finished scanning chunks=5 bytes=77")
        self.assertEqual((row["chunks_scanned"], row["bytes_scanned"]), (5, 77))
        # nothing was read: the scan looks clean and proves nothing
        zero = jsonl.replace('"chunks":42', '"chunks":0').replace('"bytes":9001', '"bytes":0')
        row, note = self.scan("trufflehog", 0, out="", err=zero)
        self.assertEqual((row["chunks_scanned"], row["bytes_scanned"]), (0, 0))
        self.assertIn("trufflehog read nothing (0 chunks, 0 bytes): a clean result proves nothing", self.warned)
        self.assertIn("read nothing", row["warning"])
        self.assertIn("read nothing", note["warning"])
        # no summary at all: unknown, not zero
        row, note = self.scan("trufflehog", 0, out="", err="garbage {not json")
        self.assertIsNone(row["chunks_scanned"])
        self.assertNotIn("warning", row)
        # another scanner has no such fields
        row, _ = self.scan("betterleaks", 0, report=("betterleaks.sarif", self.EMPTY_SARIF), err='{"msg":"finished scanning","chunks":0,"bytes":0}')
        self.assertNotIn("chunks_scanned", row)

    def test_a_skipped_scanner_hint_says_that_update_db_downloads_and_needs_a_yes(self):    # A2
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "")):
            call(["--root", str(self.root), "run", "--run", RUN, "--tool", "trivy"])
        (note,) = [n for n in self.notes() if n["scanner"] == "trivy"]
        self.assertIn("static_scan.py update-db --tool trivy", note["skipped"])
        self.assertIn("update-db downloads from the internet and needs the human's yes", note["skipped"])
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "")):
            call(["--root", str(self.root), "run", "--run", RUN, "--tool", "syft"])
        (note,) = [n for n in self.notes() if n["scanner"] == "syft"]
        self.assertNotIn("update-db", note["skipped"])

    def mobsfscan_evidence(self):
        return sorted(p.name for p in (self.run_dir / "evidence/security/mobsfscan").glob("*"))

    def test_a_second_mobsfscan_run_keeps_the_first_evidence(self):               # F18
        import static_import
        first = (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text()
        second = (PLUGIN / "tests/fixtures/sarif/zizmor.sarif").read_text()
        row, _ = self.run_scanner("mobsfscan", report=first)
        self.assertEqual(self.mobsfscan_evidence(), ["mobsfscan.sarif"])
        self.assertNotIn("evidence_file", row)
        one = len(static_import.candidates(self.run_dir)["candidates"])
        decompiled = self.run_dir / "evidence/mobile/jadx"
        decompiled.mkdir(parents=True)
        (decompiled / "Main.java").write_text("class Main {}\n")
        row, _ = self.run_scanner("mobsfscan", report=second, src=decompiled)
        self.assertEqual((row["status"], row["evidence_file"]), ("ran", "mobsfscan-1.sarif"))
        self.assertEqual(self.mobsfscan_evidence(), ["mobsfscan-1.sarif", "mobsfscan.sarif"])
        both = static_import.candidates(self.run_dir)["candidates"]
        self.assertGreater(len(both), one)                                         # the second report adds candidates, the first stays
        row, _ = self.run_scanner("mobsfscan", report=second, src=decompiled)
        self.assertEqual(row["evidence_file"], "mobsfscan-2.sarif")                # never overwriting
        self.assertEqual(self.mobsfscan_evidence(), ["mobsfscan-1.sarif", "mobsfscan-2.sarif", "mobsfscan.sarif"])
        before = (self.run_dir / "evidence/security/mobsfscan/mobsfscan-1.sarif").read_text()
        row, _ = self.run_scanner("mobsfscan", report=self.EMPTY_SARIF)           # a rerun without `src` replaces only its own file
        self.assertEqual(self.mobsfscan_evidence(), ["mobsfscan-1.sarif", "mobsfscan-2.sarif", "mobsfscan.sarif"])
        self.assertEqual((self.run_dir / "evidence/security/mobsfscan/mobsfscan-1.sarif").read_text(), before)
        self.assertEqual(json.loads((self.run_dir / "evidence/security/mobsfscan/mobsfscan.sarif").read_text())["runs"][0]["results"], [])

    def test_a_failed_mobsfscan_run_over_a_source_leaves_the_earlier_evidence(self):    # F18
        self.run_scanner("mobsfscan", report=(PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text())
        decompiled = self.run_dir / "evidence/mobile/jadx"
        decompiled.mkdir(parents=True)
        row, _ = self.run_scanner("mobsfscan", report=None, src=decompiled)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(self.mobsfscan_evidence(), ["mobsfscan.sarif"])

    def test_scrub_dir_renames_what_it_keeps(self):                                # F18
        raw = Path(make_project(self, {"mobsfscan.sarif": (PLUGIN / "tests/fixtures/sarif/betterleaks.sarif").read_text()}))
        dest = Path(make_project(self, {})) / "out"
        self.assertEqual(static_scan.scrub_dir("mobsfscan", raw, dest, rename={"mobsfscan.sarif": "mobsfscan-7.sarif"})[0], 2)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["mobsfscan-7.sarif"])
        other = Path(make_project(self, {})) / "plain"
        self.assertEqual(static_scan.scrub_dir("mobsfscan", raw, other)[0], 2)
        self.assertEqual(sorted(p.name for p in other.iterdir()), ["mobsfscan.sarif"])

    def test_unknown_tool_and_missing_run_are_usage_errors(self):
        self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN, "--tool", "semgrep"]), 2)
        self.assertEqual(call(["--root", str(self.root), "run", "--run", "20261204-101500-ffff"]), 2)


class MobsfReport(unittest.TestCase):
    """Plan 4 task 12: MobSF's report is reduced to a closed list of fields before anything is kept."""

    def reduced(self, document):
        return static_scan.reduce_mobsf(document)

    def report(self):
        return json.loads((PLUGIN / "tests/fixtures/mobsf/report.json").read_text())

    def test_what_a_report_may_keep_is_a_closed_list(self):
        out = self.reduced(self.report())
        self.assertEqual(sorted(out), ["app", "dropped", "findings", "schema"])
        self.assertEqual(out["app"], {"app_name": "Demo Shop", "package_name": "com.example.shop", "version_name": "1.4.2", "version_code": "142",
                                      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "target_sdk": "35", "min_sdk": "26",
                                      "max_sdk": ""})
        for row in out["findings"]:
            self.assertEqual(sorted(k for k in row if k not in ("cwe", "masvs", "mastg")), ["description", "files", "rule", "section", "severity"])
            self.assertIn(row["severity"], ("critical", "high", "medium", "low"))
        text = json.dumps(out)
        for gone in ('"strings"', '"urls"', '"permissions"', "shop_api_key", FAKE, "api.example.test", '"owasp-mobile"', '"cvss"', '"ref"', '"secrets"'):
            self.assertNotIn(gone, text, gone)
        self.assertEqual(out["dropped"], {"possible_secrets": 1, "findings_over_limit": 0})

    def test_severities_are_normalised_and_a_secure_row_is_no_finding(self):
        out = self.reduced(self.report())
        by_rule = {(r["section"], r["rule"]): r["severity"] for r in out["findings"]}
        self.assertEqual(by_rule[("code_analysis", "android_logging")], "low")                     # MobSF's `info`
        self.assertEqual(by_rule[("code_analysis", "android_hardcoded")], "medium")                # its `warning`
        self.assertEqual(by_rule[("code_analysis", "android_aes_ecb")], "high")
        self.assertNotIn(("code_analysis", "android_safe_random"), by_rule)                        # `secure`
        self.assertNotIn(("network_security", "shop.example.test"), by_rule)                       # `good`
        self.assertEqual(sum(1 for r in out["findings"] if r["section"] == "certificate_analysis"), 2)

    def test_the_files_and_lines_of_a_rule_are_bounded(self):
        document = {"package_name": "p", "code_analysis": {"findings": {"r": {"files": {"f%d.java" % n: ",".join(str(i) for i in range(1, 100)) for n in range(200)},
                                                                              "metadata": {"severity": "high", "description": "x" * 5000}}}}}
        (row,) = self.reduced(document)["findings"]
        self.assertEqual(len(row["files"]), static_scan.MOBSF_MAX_FILES)
        self.assertEqual(len(row["files"][0]["lines"]), static_scan.MOBSF_MAX_LINES)
        self.assertEqual(len(row["description"]), 500)
        many = {"package_name": "p", "android_api": {"r%d" % n: {"files": {}, "metadata": {"severity": "high"}} for n in range(static_scan.MOBSF_MAX_FINDINGS + 10)}}
        out = self.reduced(many)
        self.assertEqual((len(out["findings"]), out["dropped"]["findings_over_limit"]), (static_scan.MOBSF_MAX_FINDINGS, 0))   # the table is cut as it is read

    def test_a_document_that_is_not_a_report_is_refused(self):
        for bad in (None, [], "x", 3, {}, {"hello": 1}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.reduced(bad)

    def test_an_entity_spelling_of_a_secret_value_is_found_on_the_decoded_text(self):
        value = "Sh0p-demo-pass"
        scope = ("version: 1\nproject: demo\ncapability_level: L0\nlease_budget_eur: 0\ntargets:\n  - id: local\n    kind: host\n    match: localhost\n"
                 "    env: local\n    classes: [observe]\n    rate: {rps: 5, burst: 10}\nroles:\n  - name: shopper\n    password: ${DQ_DEMO_PASSWORD}\n")
        root = make_project(self, {".deep-qa/scope.yml": scope})
        with mock.patch.dict(os.environ, {"DQ_DEMO_PASSWORD": value}):
            secrets_scrub.clear_cache()
            self.addCleanup(secrets_scrub.clear_cache)
            for spelling in ("Sh0p&#x2d;demo&#x2d;pass", "Sh0p&#45;demo&#45;pass", "Sh0p&amp;#45;demo&amp;#45;pass", "&quot;Sh0p-demo-pass&quot;", value):
                document = {"package_name": "p", "android_api": {"r": {"files": {}, "metadata": {"severity": "high", "description": "token " + spelling}}}}
                with secrets_scrub.active(root):
                    (row,) = self.reduced(document)["findings"]
                self.assertEqual(row["description"].replace("&quot;", '"').replace('"', ""), "token ***", spelling)

    def test_a_string_without_a_secret_keeps_its_own_spelling(self):
        document = {"package_name": "p", "android_api": {"r": {"files": {}, "metadata": {"severity": "high", "description": "a &lt;b&gt; &amp; c"}}}}
        (row,) = self.reduced(document)["findings"]
        self.assertEqual(row["description"], "a &lt;b&gt; &amp; c")

    def test_scrub_dir_keeps_the_reduced_report_under_its_own_name(self):
        raw = Path(make_project(self, {"mobsf.report.json": (PLUGIN / "tests/fixtures/mobsf/report.json").read_text(), "other.json": "{}"}))
        dest = Path(make_project(self, {})) / "out"
        kept, skipped = static_scan.scrub_dir("mobsf", raw, dest)
        self.assertEqual((kept, skipped), (9, 1))                                                      # the other file is not what its name says
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["mobsf.json"])
        # the same file under another tool's name is not a report
        other = Path(make_project(self, {})) / "other"
        self.assertEqual(static_scan.scrub_dir("opengrep", raw, other), (0, 2))


class ConsentFlag(unittest.TestCase):
    """The hook reads only the whole `--yes`, so the command must not accept an abbreviation of it."""

    def test_an_abbreviated_yes_is_a_usage_error(self):
        for flag in ("--y", "--ye"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                static_scan.build_parser().parse_args(["update-db", "--tool", "trivy", flag])
            self.assertEqual(raised.exception.code, 2, flag)

    def test_an_abbreviated_root_is_a_usage_error(self):
        parser = static_scan.build_parser()
        self.assertTrue(parser.parse_args(["--root", ".", "update-db", "--tool", "trivy", "--yes"]).yes)
        for flag in ("--r", "--ro", "--roo"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                parser.parse_args([flag, ".", "update-db", "--tool", "trivy", "--yes"])
            self.assertEqual(raised.exception.code, 2, flag)


if __name__ == "__main__":
    unittest.main()
