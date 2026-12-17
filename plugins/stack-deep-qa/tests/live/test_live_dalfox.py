"""Plan 3 task 8: dalfox 3.3.0 and the replay of a dynamic candidate, as `dast_cmd.py` runs them, in the run's own sandbox.

Without a network the pinned image answers `--version` and its help lists every flag the wrapper passes. On the sandbox:

- a tiny demo service of the harness (`xss`: `/raw` writes the `q` parameter into the page as it came, `/safe` writes it escaped) shows
  that dalfox confirms the first and finds nothing on the second, through `qa_guard.py run`, class `exploit`, and the run's forwarder;
- the header-logging server shows that a role's token reaches dalfox only through the private config file, on every request, and that a
  replay without a role sends none;
- the request log of the demo service shows the pace of the scope's rate;
- a recorded Nuclei candidate (the Juice Shop error-based SQL injection) and a ZAP candidate are replayed on Juice Shop through the
  guard and the forwarder, each with its one template or one rule, and say `reproduced`.

The real dalfox output is recorded as a fixture with `DEEP_QA_LIVE_RECORD=1`. The staging route (the egress proxy) is unit-tested; its
live check is task 16.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import dast_cmd  # noqa: E402
import dast_import  # noqa: E402
import findings  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
from test_dast_cmd import make_candidate  # noqa: E402

SEC = harness.SECQA
DEEPQA = harness.DEEPQA
LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T[0-9:.]+)Z (REQ .*)$")


def dalfox_container(*args, timeout=120.0):
    """The pinned image with the limits and the labels `dast_cmd.py` uses, no network."""
    lock = provision.load_lock()
    argv = provision.docker_argv("dalfox", [dast_cmd.DALFOX_BIN, *args], lock=lock, network="none", labels={provision.RUN_LABEL: provision.UNSCOPED_RUN})
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def replay(live, candidate, *args, timeout=1800.0):
    done = live.script(SEC / "dast_cmd.py", "replay", "--run", live.run_id, "--candidate", candidate, *args, timeout=timeout)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


def store(live, candidate, evidence=None):
    """Put a candidate (and its evidence file) where the verifier finds it: `candidates/dast-<tool>.json`."""
    folder = live.runs_dir() / "candidates"
    folder.mkdir(exist_ok=True)
    path = folder / ("dast-%s.json" % candidate["tool"])
    known = json.loads(path.read_text())["candidates"] if path.exists() else []
    path.write_text(json.dumps({"candidates": [c for c in known if c["id"] != candidate["id"]] + [candidate]}))
    if evidence is not None:
        target = live.runs_dir() / candidate["evidence"][0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(evidence))
    return candidate["id"]


def service_container(live, service):
    found = subprocess.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=qa-%s" % live.run_id,
                            "--filter", "label=com.docker.compose.service=%s" % service, "--format", "{{.Names}}"],
                           capture_output=True, text=True).stdout.split()
    assert len(found) == 1, found
    return found[0]


def request_log(container):
    """`[(seconds since the epoch, 'REQ ...')]` of a demo server, from the engine's own timestamps."""
    done = subprocess.run(["docker", "logs", "-t", container], capture_output=True, text=True)
    rows = []
    for line in (done.stdout + done.stderr).splitlines():
        found = LOG_LINE.match(line)
        if found:
            stamp = found.group(1)
            seconds = datetime.strptime(stamp[:26], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
            rows.append((seconds, found.group(2)))
    return rows


class DalfoxImage(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        harness.need_tool("dalfox")

    def test_the_pinned_image_is_dalfox_3_3_0_and_knows_every_flag_the_wrapper_passes(self):
        version = dalfox_container("--version")
        self.assertEqual(version.returncode, 0, version.stderr[-300:])
        self.assertIn("3.3.0", version.stdout + version.stderr)
        helped = dalfox_container("scan", "--help")
        self.assertEqual(helped.returncode, 0, helped.stderr[-300:])
        text = helped.stdout + helped.stderr
        for flag in ("--param", "--proxy", "--config", "--skip-mining", "--include-request", "--include-response", "--scan-timeout", "--rate-limit",
                     "--workers", "--delay", "--timeout", "--format", "--output", "--no-color", "--skip-reflection-header",
                     "--skip-reflection-cookie", "--skip-reflection-path"):
            self.assertIn(flag, text, flag)
        print("dalfox scan --help names: --param --proxy --config --skip-mining --include-request --include-response --scan-timeout --rate-limit "
              "--workers --delay --timeout --format --output --no-color")
        # the flags that reach a third party exist in the binary, which is why the wrapper never passes them
        for flag in ("--remote-payloads", "--remote-wordlists", "--blind-oob", "--blind", "--analyze-external-js", "--follow-redirects"):
            self.assertIn(flag, text, flag)


class DalfoxOnTheDemoService(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("dalfox", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        harness.with_exploit(self.live, rps=50, burst=100)
        self.xss = self.live.url("xss", 8080)

    def candidate(self, path, oracle="zap-40012", role=None):
        return make_candidate("zap", oracle, "%s%s" % (self.xss, path), "q", role=role)

    def test_dalfox_confirms_the_page_that_reflects_and_finds_nothing_on_the_escaped_twin(self):
        live = self.live
        raw = store(live, *self.candidate("/raw?q=hello"))
        safe = store(live, *self.candidate("/safe?q=hello"))
        code, out, err = replay(live, raw)
        self.assertEqual(code, 0, err[-800:])
        print("raw replay: %s" % {k: out.get(k) for k in ("status", "exit", "results", "seconds", "replayer", "completed", "reproduced")})
        self.assertEqual((out["status"], out["exit"], out["replayer"], out["completed"], out["reproduced"]), ("ran", 1, "dalfox", True, True), out)
        folder = Path(out["attempt_dir"])
        for name in ("invocation.json", "dalfox.json", "run.log"):
            self.assertTrue((folder / name).is_file(), (name, sorted(p.name for p in folder.iterdir())))
        self.assertEqual(json.loads((folder / "invocation.json").read_text())["mode"], "replay")
        report = json.loads((folder / "dalfox.json").read_text())
        verified = [f for f in report["findings"] if f.get("type") == "V"]
        self.assertTrue(verified, report["findings"][:2])
        print("dalfox meta: %s" % json.dumps({k: report["meta"].get(k) for k in ("dalfox_version", "incomplete", "failed_requests", "findings_count", "total_requests")}))
        print("dalfox finding keys: %s" % sorted(verified[0]))
        shown = json.loads(Path(out["candidates_file"]).read_text())
        self.assertEqual([c["oracle"] for c in shown["candidates"]], ["dalfox-xss"])
        evidence = dast_import.read_evidence(live.runs_dir(), shown["candidates"][0])
        self.assertIn("raw", evidence["request"]["raw"].lower() + evidence["request"]["line"].lower())
        self.assertTrue(evidence["response"]["raw"])
        harness.record("dalfox", "dalfox.json", (folder / "dalfox.json").read_text())
        # the escaped twin: a completed attempt that did not reproduce, and nothing verified
        for attempt in (1, 2):
            code, out, err = replay(live, safe)
            self.assertEqual(code, 0, err[-800:])
            self.assertEqual((out["status"], out["exit"], out["completed"], out["reproduced"]), ("ran", 0, True, False), out)
            clean = json.loads((Path(out["attempt_dir"]) / "dalfox.json").read_text())
            self.assertEqual([f for f in clean["findings"] if f.get("type") == "V"], [])
        print("escaped twin: exit 0, no verified finding, completed twice")
        # a second reproduction of the raw page, then the finding: two reproductions from the evidence, and only then
        code, out, err = replay(live, raw)
        self.assertEqual((code, out["reproduced"]), (0, True), err[-500:])
        add = live.script(DEEPQA / "findings.py", "add", "--run", live.run_id, "--candidate", raw, "--reproductions", "2", "--attempts", "2",
                          "--confidence", "high", "--oracle-level", "1")
        self.assertEqual(add.returncode, 0, add.stderr[-500:])
        stored = [json.loads(line) for line in (live.runs_dir() / "findings.jsonl").read_text().splitlines()]
        self.assertTrue(findings.is_confirmed(stored[-1]))
        self.assertEqual(stored[-1]["reproductions"], {"passed": 2, "attempts": 2})
        # every attempt is a ledger note with the scanner and the replay marker
        ledger = (live.runs_dir() / "ledger.jsonl").read_text()
        self.assertEqual(len(re.findall(r'"scanner": ?"dalfox"', ledger)), 4)
        self.assertEqual(len(re.findall(r'"replay": ?true', ledger)), 4)
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])
        self.assertEqual(live.labelled()["containers"].count("dalfox"), 0)

    def test_a_role_reaches_dalfox_on_every_request_and_a_replay_without_one_sends_none(self):
        live = self.live
        headers = live.url("headers", 8080)
        container = service_container(live, "headers")
        candidate = store(live, *make_candidate("zap", "zap-40012", headers + "/?q=hello", "q", role="shopper"))
        before = len(request_log(container))
        code, out, err = replay(live, candidate)                                    # the candidate's own role
        self.assertEqual(code, 0, err[-800:])
        self.assertTrue(out["completed"], out)
        rows = request_log(container)[before:]
        token = live.env[harness.ROLE_TOKEN_ENV]
        present = [r for _t, r in rows if "auth=present scheme=Bearer" in r]
        absent = [r for _t, r in rows if "auth=absent" in r]
        print("role replay: %d requests with a Bearer header, %d without" % (len(present), len(absent)))
        self.assertGreater(len(present), 0)
        self.assertEqual(absent, [])
        for path in live.runs_dir().rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)
        before = len(request_log(container))
        code, out, err = replay(live, candidate, "--role", "neighbour")              # another role replaces it
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual([r for _t, r in request_log(container)[before:] if "auth=absent" in r], [])
        # a candidate found without a role is replayed without one
        plain = store(live, *make_candidate("zap", "zap-40012", headers + "/?q=other", "q"))
        before = len(request_log(container))
        code, out, err = replay(live, plain)
        self.assertEqual(code, 0, err[-800:])
        rows = request_log(container)[before:]
        print("plain replay: %d requests, none with the role's Bearer header" % len(rows))
        self.assertGreater(len(rows), 0)
        self.assertEqual([r for _t, r in rows if "scheme=Bearer" in r], [])                # dalfox's own probes may set a header, never the role's

    def test_the_pace_is_the_scopes(self):
        """At 2 requests a second dalfox caps its workers globally (`-r 2`); at 1.5 the wrapper rounds down to `-r 1`, never above the
        scope. The demo service's own log, stamped by the engine, shows both. (Under 1 a second no dalfox flag holds the pace: the
        replay is the finding scanner's then, which the unit tests cover.)"""
        live = self.live
        container = service_container(live, "xss")
        raw = store(live, *self.candidate("/raw?q=hello"))
        for rps, allowed in ((2, 3), (1.5, 2)):
            harness.with_exploit(live, rps=rps, burst=2)
            before = len(request_log(container))
            code, out, err = replay(live, raw, "--max-minutes", "3")
            self.assertEqual(code, 0, err[-800:])
            self.assertEqual((out["status"], out["completed"], out["replayer"]), ("ran", True, "dalfox"), out)
            stamps = [t for t, _r in request_log(container)[before:]]
            self.assertGreater(len(stamps), 4, stamps)
            busiest = max(sum(1 for t in stamps if start <= t < start + 1.0) for start in stamps)
            print("pace %s rps: %d requests in %.1f s, at most %d in any second" % (rps, len(stamps), stamps[-1] - stamps[0], busiest))
            self.assertLessEqual(busiest, allowed)                       # the cap is whole requests a second; a window may catch the edge of one more


class ReplayOnJuiceShop(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("nuclei", "nuclei-templates", "zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        harness.with_exploit(self.live, rps=40, burst=80)
        self.base = self.live.url("shop", 3000)

    def recorded(self, tool, name, oracle):
        """The candidate of `oracle` that the importer makes of a recorded live output, aimed at this run's Juice Shop."""
        live = self.live
        folder = live.runs_dir() / "dast" / tool / "9"
        folder.mkdir(parents=True)
        source = harness.FIXTURES / tool / "live" / name
        shutil.copyfile(str(source), str(folder / {"zap": "report.json", "nuclei": "nuclei.jsonl"}[tool]))
        with secrets_scrub.active(live.root):
            found = dast_import.candidates(tool, folder, run_dir=live.runs_dir())
        candidate = next(c for c in found["candidates"] if c["oracle"] == oracle)
        parts = urlsplit(candidate["location"]["uri"])
        candidate["location"]["uri"] = self.base + parts.path + ("?" + parts.query if parts.query else "")
        evidence = json.loads((live.runs_dir() / candidate["evidence"][0]).read_text())
        return store(live, candidate, evidence), candidate

    def test_the_recorded_nuclei_sqli_is_replayed_with_its_one_template_and_reproduces(self):
        live = self.live
        cid, candidate = self.recorded("nuclei", "nuclei.jsonl", "nuclei-sqli-error-based")
        print("recorded candidate: %s %s %s" % (cid, candidate["route"], candidate["location"].get("parameter")))
        shown = live.script(SEC / "dast_cmd.py", "replay", "--run", live.run_id, "--candidate", cid, "--dry-run")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        args = json.loads(shown.stdout)["argv"]
        self.assertIn("-id", args)
        self.assertEqual(args[args.index("-id") + 1], "sqli-error-based")
        code, out, err = replay(live, cid)
        self.assertEqual(code, 0, err[-800:])
        print("nuclei replay: %s" % {k: out.get(k) for k in ("status", "exit", "results", "seconds", "replayer", "completed", "reproduced")})
        self.assertEqual((out["replayer"], out["status"], out["completed"]), ("nuclei", "ran", True), out)
        self.assertTrue(out["reproduced"], out)
        log = (Path(out["attempt_dir"]) / "run.log").read_text()
        self.assertIn("Templates loaded for current scan: 1", log)                   # one template, not the pinned folder
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])

    def test_a_zap_candidate_is_replayed_with_only_its_rule_and_reproduces(self):
        live = self.live
        cid, candidate = self.recorded("zap", "report.json", "zap-10038")
        code, out, err = replay(live, cid, "--max-minutes", "5")
        self.assertEqual(code, 0, err[-800:])
        print("zap replay: %s" % {k: out.get(k) for k in ("status", "exit", "results", "seconds", "replayer", "completed", "reproduced")})
        self.assertEqual((out["replayer"], out["status"], out["completed"]), ("zap", "ran", True), out)
        self.assertTrue(out["reproduced"], out)
        folder = Path(out["attempt_dir"])
        self.assertIn("defaultThreshold", (folder / "plan.yaml").read_text())
        report = json.loads((folder / "report.json").read_text())
        rules = sorted({a["pluginid"] for site in report["site"] for a in site["alerts"]})
        print("zap alerts in the replay report: %s" % rules)
        self.assertIn("10038", rules)


class ZapFallbackOnTheDemoService(unittest.TestCase):
    """Under 1 request a second dalfox cannot keep the pace, so an XSS candidate is replayed by ZAP with its one rule."""

    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        harness.with_exploit(self.live, rps=0.5, burst=2)

    def test_zap_replays_an_xss_candidate_with_only_its_rule_and_at_the_scopes_pace(self):
        live = self.live
        container = service_container(live, "xss")
        url = live.url("xss", 8080) + "/raw?q=hello"
        cid = store(live, *make_candidate("zap", "zap-40012", url, "q"))
        shown = live.script(SEC / "dast_cmd.py", "replay", "--run", live.run_id, "--candidate", cid, "--dry-run")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["replayer"], "zap")
        self.assertIn("less than 1 request a second", json.loads(shown.stdout)["fallback"])
        before = len(request_log(container))
        code, out, err = replay(live, cid, "--max-minutes", "6")
        self.assertEqual(code, 0, err[-800:])
        rows = request_log(container)[before:]
        print("zap replay of rule 40012 at 0.5 rps: %s; %d requests reached the page; plan_notes=%s"
              % ({k: out.get(k) for k in ("status", "exit", "results", "seconds", "completed", "reproduced")}, len(rows), out.get("plan_notes")))
        self.assertEqual((out["replayer"], out["status"], out["completed"]), ("zap", "ran", True), out)
        self.assertTrue(out["reproduced"], out)
        folder = Path(out["attempt_dir"])
        report = json.loads((folder / "report.json").read_text())
        rules = sorted({a["pluginid"] for site in report["site"] for a in site["alerts"]})
        print("zap alerts in the replay report: %s" % rules)
        self.assertIn("40012", rules)
        # one rule: a default active scan of one page sends hundreds of requests; this one a few dozen at most
        self.assertLess(len(rows), 150)
        stamps = [t for t, _r in rows]
        busiest = max(sum(1 for t in stamps if start <= t < start + 1.0) for start in stamps)
        print("at most %d requests in any second" % busiest)
        self.assertLessEqual(busiest, 2)
