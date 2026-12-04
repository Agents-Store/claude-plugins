from __future__ import annotations

import contextlib
import io
import json
import os
import re
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import static_scan

RUN = "20261204-101500-abcd"
LOCK = provision.load_lock()
FAKE = "fake-example-secret-value"


def call(argv):
    """`static_scan.main(argv)` with its report and warnings kept out of the test output."""
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return static_scan.main(argv)


def argv_of(name, root, **extra):
    return static_scan.scanner_argv(name, root=root, out=Path("/tmp/out"), lock=LOCK, environ=extra.get("environ", {}))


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
            self.assertIn("/tmp/out:/out:rw", joined, name)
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
        self.assertEqual(zizmor[-4:], ["--offline", "--format", "sarif", "/src/.github/workflows"])
        betterleaks = argv_of("betterleaks", self.root)
        self.assertIn("--redact=100", betterleaks)
        self.assertEqual(betterleaks[betterleaks.index("dir"):betterleaks.index("dir") + 2], ["dir", "/src"])
        trufflehog = argv_of("trufflehog", self.root)
        self.assertEqual(trufflehog[trufflehog.index("--entrypoint") + 1], "trufflehog")      # not the bash wrapper
        self.assertEqual(trufflehog[-5:], ["filesystem", "/src", "--json", "--no-verification", "--no-update"])
        for name in static_scan.SCANNERS:
            self.assertIn("HOME=/tmp", argv_of(name, self.root), name)

    def test_unknown_scanner_is_a_value_error(self):
        with self.assertRaises(ValueError):
            argv_of("semgrep", self.root)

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

    def test_update_db_stops_when_the_image_is_missing(self):
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "no such image")):
            self.assertEqual(call(["--root", str(self.root), "update-db", "--tool", "trivy", "--yes"]), 4)

    def test_every_scan_container_carries_the_run_label(self):                      # final review I4
        for name in static_scan.SCANNERS:
            argv = static_scan.scanner_argv(name, root=self.root, out=Path("/tmp/out"), lock=LOCK, environ={}, run=RUN)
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
        self.assertEqual([p["tool"] for p in plan["scanners"] if p["applies"]], list(static_scan.SCANNERS))
        bare = make_project(self, {"main.py": "x = 1\n"})
        (bare / ".deep-qa/runs" / RUN).mkdir(parents=True)
        r = run_py(SECQA / "static_scan.py", "--root", str(bare), "plan", "--run", RUN, cwd=bare, env=self.environ)
        applies = [p["tool"] for p in json.loads(r.stdout)["scanners"] if p["applies"]]
        self.assertEqual(applies, ["opengrep", "betterleaks", "trufflehog"])

    def plan(self, runner):
        out = io.StringIO()
        with mock.patch.object(static_scan, "RUNNER", runner), contextlib.redirect_stdout(out):
            self.assertEqual(static_scan.main(["--root", str(self.root), "plan", "--run", RUN]), 0)
        return {p["tool"]: p for p in json.loads(out.getvalue())["scanners"]}

    def test_plan_names_everything_that_is_still_missing(self):                # ruling T12-r1
        plan = self.plan(lambda argv, **kw: (1, "", "no such image"))
        install = "provision.py install --tool %s"
        self.assertEqual(plan["opengrep"]["missing"], [install % "opengrep", install % "debian-slim"])
        self.assertEqual(plan["osv-scanner"]["missing"], [install % "osv-scanner", "static_scan.py update-db --tool osv-scanner"])
        self.assertEqual(plan["trivy"]["missing"], [install % "trivy", "static_scan.py update-db --tool trivy"])
        for tool in ("syft", "zizmor", "betterleaks", "trufflehog"):
            self.assertEqual(plan[tool]["missing"], [install % tool], tool)

    def test_plan_has_nothing_missing_when_everything_is_there(self):
        for tool in ("trivy-db/db/trivy.db", "osv-db/x/all.zip"):
            path = self.tools / tool
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        with mock.patch.object(provision, "release_path", lambda *a, **kw: self.tools / "opengrep"):
            plan = self.plan(lambda argv, **kw: (0, "", ""))
        self.assertEqual({t: p["missing"] for t, p in plan.items()}, {t: [] for t in static_scan.SCANNERS})

    def test_a_skipped_opengrep_names_the_binary_and_the_image(self):
        with mock.patch.object(static_scan, "RUNNER", lambda argv, **kw: (1, "", "")):
            call(["--root", str(self.root), "run", "--run", RUN, "--tool", "opengrep"])
        (note,) = [n for n in self.notes() if n["scanner"] == "opengrep"]
        self.assertIn("provision.py install --tool opengrep", note["skipped"])
        self.assertIn("provision.py install --tool debian-slim", note["skipped"])

    def test_skill_step_two_installs_everything_the_scans_need(self):
        text = (SECQA.parent / "SKILL.md").read_text()
        installed = set(re.findall(r"provision\.py\" install --tool ([a-z0-9-]+) --yes", text))
        needed = {"debian-slim" if name == "opengrep" else name for name in static_scan.SCANNERS} | {"opengrep"}
        self.assertEqual(installed, needed)
        order = [m.group(0) for m in re.finditer(r"install --tool osv-scanner|update-db --tool osv-scanner", text)]
        self.assertEqual(order, ["install --tool osv-scanner", "update-db --tool osv-scanner"])   # the image comes first

    def test_unknown_tool_and_missing_run_are_usage_errors(self):
        self.assertEqual(call(["--root", str(self.root), "run", "--run", RUN, "--tool", "semgrep"]), 2)
        self.assertEqual(call(["--root", str(self.root), "run", "--run", "20261204-101500-ffff"]), 2)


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
