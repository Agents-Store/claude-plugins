"""LEDGER:173, 181, 188, 295, 297, 333, 334, 336: the static tools of plan 2 on real binaries and real images."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import provision  # noqa: E402
import secret_file  # noqa: E402
import secrets_scrub  # noqa: E402
import static_scan  # noqa: E402
from provision import Mount  # noqa: E402

SECQA = harness.SECQA
SAMPLES = harness.FIXTURES / "opengrep"
RULES = sorted((harness.PLUGIN / "skills/security-qa/assets/opengrep").glob("*.json"))
AST_RULES = harness.PLUGIN / "skills/deep-qa/assets/ast-grep"
TG_RULES = harness.PLUGIN / "skills/telegram-qa/assets/ast-grep-security"            # plan 5, task 15: the seven Telegram rules (R1 to R7), eight files
TG_FIXTURES = harness.FIXTURES / "astgrep" / "telegram"


class RulesLive(unittest.TestCase):
    def test_opengrep_rules_match_their_samples(self):                      # LEDGER:297
        live = harness.project(self)
        harness.need_tool("opengrep")
        harness.need_tool("debian-slim")
        lock = provision.load_lock()
        folder = provision.install_dir("opengrep", lock, os.environ)
        self.assertEqual(len(RULES), 12)
        for rule in RULES:
            for sample, want in ((next((SAMPLES / rule.stem).glob("bad.*")), True),
                                 (next((SAMPLES / rule.stem).glob("good.*")), False)):
                with self.subTest(rule=rule.stem, sample=sample.name):
                    self.assertEqual(self._matches(live, lock, folder, rule, sample), want)

    def _matches(self, live, lock, folder, rule, sample) -> bool:
        argv = static_scan._run_docker(
            "debian-slim", ["/tools/opengrep/opengrep", "scan", "--config", "/rules/%s" % rule.name, "--json",
                            "/src/%s" % sample.name],
            lock=lock, env=static_scan._container_env("opengrep"), run=live.run_id,
            mounts=[Mount(folder, "/tools/opengrep", "ro"), Mount(rule.parent, "/rules", "ro"),
                    Mount(sample.parent, "/src", "ro")])
        code, out, err = provision.run_command(argv, timeout=300.0)
        self.assertIn(code, (0, 1), "%s: %s" % (rule.stem, err[-300:]))
        found = json.loads(out)
        self.assertEqual(found["errors"], [], rule.stem)
        return bool(found["results"])

    def test_ast_grep_rules_match(self):                                    # LEDGER:173, 181, 188
        live = harness.project(self)
        harness.need_tool("ast-grep")
        harness.need_tool("debian-slim")
        lock = provision.load_lock()
        binary = provision.bin_path("ast-grep", "ast-grep", lock, os.environ)
        source = harness.FIXTURES / "live" / "ast"
        found = {}
        for rule in sorted(AST_RULES.glob("*.yml")):
            argv = provision.docker_argv(
                "debian-slim", ["scan", "-r", "/rules/%s" % rule.name, "--json=stream", "/src"], lock=lock,
                mounts=[Mount(binary, "/tools/ast-grep", "ro"), Mount(AST_RULES, "/rules", "ro"), Mount(source, "/src", "ro")],
                entrypoint="/tools/ast-grep", labels={provision.RUN_LABEL: live.run_id})
            code, out, err = provision.run_command(argv, timeout=300.0)
            self.assertIn(code, (0, 1), err[-300:])
            found[rule.stem] = [json.loads(line) for line in out.splitlines() if line.strip()]
            harness.record("astgrep", "%s.jsonl" % rule.stem, out)
        slugs = sorted(row["metaVariables"]["single"]["SLUG"]["text"].strip("'")
                       for row in found["payload-collection"])
        # collections only: a global (`header`, `footer`) or a block (`hero`) also has a slug and fields, but no REST route
        self.assertEqual(slugs, ["media", "orders", "posts", "users"])
        routes = sorted((row["metaVariables"]["single"]["METHOD"]["text"], row["metaVariables"]["single"]["PATH"]["text"])
                        for row in found["directus-endpoint"])
        self.assertEqual(routes, [("get", "'/ping'"), ("post", "'/points'")])
        self.telegram_rules_match(lock, binary, live)

    def telegram_rules_match(self, lock, binary, live):
        """Plan 5, task 15: every Telegram rule file matches its bad fixtures and not its good ones, in the same hardened container the app model's rules run in. The bad fixture of R7 holds a token-shaped
        literal: it is written here, into a temporary folder, from fragments, and is never committed."""
        import tempfile
        digits, tail = "110201543", ("AAHdqTcvCH1vGWJx", "fSeofSAs0K5PALDsaw")             # the 34-character example of the Bot API documentation, joined at run time

        def scan(rule, folder):
            argv = provision.docker_argv(
                "debian-slim", ["scan", "-r", "/rules/%s.yml" % rule, "--json=stream", "/src"], lock=lock,
                mounts=[Mount(binary, "/tools/ast-grep", "ro"), Mount(TG_RULES, "/rules", "ro"), Mount(folder, "/src", "ro")],
                entrypoint="/tools/ast-grep", labels={provision.RUN_LABEL: live.run_id})
            code, out, err = provision.run_command(argv, timeout=300.0)
            self.assertIn(code, (0, 1), err[-300:])
            return [json.loads(line) for line in out.splitlines() if line.strip()]

        rules = sorted(p.stem for p in TG_RULES.glob("*.yml"))
        self.assertEqual(len(rules), 8)
        for rule in rules:
            if rule == "token-literal":
                continue
            bad = [row["ruleId"] for row in scan(rule, TG_FIXTURES / "bad") if os.path.basename(row["file"]).split("--")[0] == rule]
            good = [row["ruleId"] for row in scan(rule, TG_FIXTURES / "good") if os.path.basename(row["file"]).split("--")[0] == rule]
            self.assertTrue(bad, rule)
            self.assertEqual(good, [], rule)
        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o755)
            token = digits + ":" + "".join(tail)
            for name, text in (("a.py", 'TOKEN = "%s"\n'), ("a.js", "const t = '%s';\n"), ("a.ts", 'export const t: string = "%s";\n'), ("a.json", '{"token": "%s"}\n'), ("a.yaml", 'token: "%s"\n')):
                with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
                    handle.write(text % token)
                os.chmod(os.path.join(folder, name), 0o644)
            self.assertEqual(sorted({row["ruleId"] for row in scan("token-literal", folder)}),
                             ["token-literal-js", "token-literal-json", "token-literal-py", "token-literal-ts", "token-literal-yaml"])
        self.assertEqual(scan("token-literal", TG_FIXTURES / "good"), [])


class ScannersLive(unittest.TestCase):
    NEEDED = ("debian-slim", "opengrep", "osv-scanner", "syft", "trivy", "zizmor", "betterleaks", "trufflehog")

    def secret_values(self, root):
        """The two secret-shaped values that the harness wrote into the demo project, read back from its files."""
        found = set()
        for name in ("deploy.env", "config.py"):
            text = (root / name).read_text()
            found.update(re.findall(r"gh" + r"p_[A-Za-z0-9]{36}|sk_" + r"live_[A-Za-z0-9]{24}", text))
        self.assertEqual(len(found), 2)
        return found

    def ensure_databases(self, live):
        for tool in ("trivy", "osv-scanner"):
            if not static_scan._database_ready(tool, os.environ):
                done = live.script(SECQA / "static_scan.py", "update-db", "--tool", tool, "--yes", timeout=1800.0)
                self.assertEqual(done.returncode, 0, done.stderr[-300:])

    def test_every_static_scanner_runs_with_its_pinned_flags(self):          # LEDGER:295, 333, 334, 336
        live = harness.project(self, repo=True)
        for tool in self.NEEDED:
            harness.need_tool(tool)
        self.ensure_databases(live)
        done = live.script(SECQA / "static_scan.py", "run", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = {row["tool"]: row for row in json.loads(done.stdout)["scanners"]}
        applicable = [name for name in static_scan.SCANNERS if static_scan.applies(name, live.root)[0]]     # mobsfscan reads a mobile project only: the web demo repo has none
        self.assertNotIn("mobsfscan", applicable)
        self.assertEqual(sorted(rows), sorted(applicable))
        for name, row in rows.items():
            self.assertEqual(row["status"], "ran", "%s: %s" % (name, row))
            self.assertIn(row["exit"], (0, 1), name)
            self.assertGreater(row["results"], 0, name)            # the demo repo has something for each of them
        evidence = live.runs_dir() / "evidence" / "security"
        for name in applicable:
            self.assertTrue(any((evidence / name).iterdir()), name)
        for tool, name, source in (("sarif", "opengrep.sarif", "opengrep/opengrep.sarif"), ("sarif", "osv.sarif", "osv-scanner/osv.sarif"),
                                   ("sarif", "trivy.sarif", "trivy/trivy.sarif"), ("sarif", "zizmor.sarif", "zizmor/zizmor.sarif"),
                                   ("sarif", "betterleaks.sarif", "betterleaks/betterleaks.sarif"),
                                   ("sarif", "sbom.cdx.json", "syft/sbom.cdx.json"),
                                   ("trufflehog", "out.ndjson", "trufflehog/trufflehog.ndjson")):
            harness.record(tool, name, (evidence / source).read_text())
        # real SARIF and TruffleHog output, through the scrub and the importer: no secret value anywhere downstream
        done = live.script(SECQA / "static_import.py", "candidates", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        candidates = json.loads((live.runs_dir() / "candidates" / "security-static.json").read_text())["candidates"]
        values = self.secret_values(live.root)
        for folder in (evidence, live.runs_dir() / "candidates"):
            for path in folder.rglob("*"):
                if path.is_file():
                    text = path.read_text(errors="replace")
                    for value in values:
                        self.assertNotIn(value, text, path.name)
        by_oracle = {}
        for candidate in candidates:
            by_oracle.setdefault(candidate["oracle"], []).append(candidate)
        self.assertEqual(sorted(by_oracle), ["iac", "sast", "sca", "secrets"])
        # what a person reads: the rule's own id and the file as the project spells it
        sast = {c["rule_id"] for c in by_oracle["sast"]}
        self.assertEqual(sast, {"dq-python-subprocess-shell-true", "dq-python-yaml-unsafe-load"})
        zizmor = [c for c in candidates if c["tool"] == "zizmor"]
        self.assertTrue(zizmor and all(c["route"] == ".github/workflows/ci.yml" for c in zizmor), zizmor)
        trivy_ids = {c["rule_id"]: c["oracle"] for c in candidates if c["tool"] == "trivy"}
        self.assertEqual(trivy_ids["DS-0002"], "iac")                         # a Dockerfile misconfiguration is not a package
        self.assertTrue(any(oracle == "sca" for oracle in trivy_ids.values()))

    def test_scanners_ignore_the_state_folder(self):                          # controller ruling C1
        tools = ("betterleaks", "trufflehog", "opengrep")
        for tool in ("debian-slim",) + tools:
            harness.need_tool(tool)
        clean = harness.project(self, repo=True)
        used = harness.project(self, repo=True)
        # a project that has run the API tools: raw output of CATS (with a token the target echoed) and a recorded Test file
        raw = used.runs_dir() / "api" / "cats" / "1"
        raw.mkdir(parents=True)
        harness.write_secrets(raw)
        for name in ("TestError.json", "TestWarn.json"):
            shutil.copyfile(str(harness.FIXTURES / "cats" / "live" / name), str(raw / name))
        seen = {}
        for label, live in (("clean", clean), ("used", used)):
            args = [a for tool in tools for a in ("--tool", tool)]
            done = live.script(SECQA / "static_scan.py", "run", "--run", live.run_id, *args)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual({r["status"] for r in json.loads(done.stdout)["scanners"]}, {"ran"})
            done = live.script(SECQA / "static_import.py", "candidates", "--run", live.run_id)
            self.assertEqual(done.returncode, 0, done.stderr)
            found = json.loads((live.runs_dir() / "candidates" / "security-static.json").read_text())["candidates"]
            seen[label] = sorted((c["tool"], c["rule_id"], c["route"]) for c in found)
        self.assertTrue(seen["clean"])
        self.assertEqual(seen["used"], seen["clean"])
        self.assertFalse([row for row in seen["used"] if row[2].startswith(".deep-qa")])

    def test_offline_databases_on_read_only_mounts(self):                    # LEDGER:336
        live = harness.project(self, repo=True)
        for tool in ("trivy", "osv-scanner"):
            harness.need_tool(tool)
        self.ensure_databases(live)
        lock = provision.load_lock()
        for name, report in (("trivy", "trivy.sarif"), ("osv-scanner", "osv.sarif")):
            with secret_file.private_dir() as raw:
                argv = static_scan.scanner_argv(name, root=live.root, out=raw, lock=lock, environ=os.environ, run=live.run_id)
                database = provision.tools_dir(os.environ) / static_scan.DB_DIR[name]
                mounted = [w for w in argv if w.startswith("%s:" % database)]
                self.assertEqual(len(mounted), 1, name)
                self.assertTrue(mounted[0].endswith(":ro"), mounted)
                self.assertEqual(argv[argv.index("--network") + 1], "none")
                code, _out, err = provision.run_command(argv, timeout=600.0)
                self.assertIn(code, (0, 1), "%s: %s" % (name, err[-300:]))
                document = json.loads((raw / report).read_text())
                ids = {r.get("ruleId") for r in document["runs"][0]["results"]}
                self.assertTrue(any(str(i).startswith(("CVE-", "GHSA-", "NSWG-")) for i in ids), (name, sorted(map(str, ids))[:5]))

    def test_raw_scanner_output_needs_the_scrub(self):                       # LEDGER:333, 334
        live = harness.project(self, repo=True)
        for tool in ("debian-slim", "betterleaks", "trufflehog"):
            harness.need_tool(tool)
        lock = provision.load_lock()
        values = self.secret_values(live.root)
        for name, report in (("trufflehog", "trufflehog.ndjson"), ("betterleaks", "betterleaks.sarif")):
            with secret_file.private_dir() as raw:
                argv = static_scan.scanner_argv(name, root=live.root, out=raw, lock=lock, environ=os.environ, run=live.run_id)
                code, out, err = provision.run_command(argv, timeout=300.0)
                self.assertIn(code, (0, 1), err[-300:])
                if name in static_scan.STDOUT_REPORTS:
                    (raw / report).write_text(out)
                text = (raw / report).read_text()
                if name == "trufflehog":
                    self.assertTrue(any(v in text for v in values), "TruffleHog's own output carries the value")
                clean = live.root / ("scrubbed-" + name)
                clean.mkdir()
                with secrets_scrub.active(live.root):             # the value scrub needs the project (plan 3, task 5)
                    kept, _skipped = static_scan.scrub_dir(name, raw, clean)
                self.assertGreater(kept, 0, name)
                for path in clean.iterdir():
                    for value in values:
                        self.assertNotIn(value, path.read_text(), name)


if __name__ == "__main__":
    unittest.main()
