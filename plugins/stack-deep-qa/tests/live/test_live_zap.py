"""Plan 3 task 6: OWASP ZAP 2.17.1 as `zap_cmd.py` runs it, on Juice Shop in the run's own sandbox.

Without a network the image answers `-addonlist` and `-version` (the add-ons the plans need are there, `-notel` is a real
option); on the sandbox a baseline plan and a short, time-capped active scan run through `qa_guard.py run` and the run's
forwarder, one thread at the scope's rate, and their `traditional-json-plus` and `sarif-json` reports are recorded as
fixtures (`DEEP_QA_LIVE_RECORD=1`). Another test counts the requests that reach a tiny server, per second, to show that
the pace of the scope holds. The staging route (the egress proxy) is unit-tested; its live check is task 16.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import confirmations  # noqa: E402
import dast_import  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import zap_cmd  # noqa: E402

SEC = harness.SECQA
REQUIRED_ADDONS = ("automation", "spider", "spiderAjax", "pscan", "openapi", "graphql", "reports", "network")
RATE_LINE = re.compile(r'\[(\d{2}/\w{3}/\d{4} \d{2}:\d{2}:\d{2})\] "')


def zap_container(*args, timeout=300.0):
    """The pinned image with the same limits and labels `zap_cmd.py` uses, but no network and no run."""
    lock = provision.load_lock()
    argv = provision.docker_argv("zap", ["zap.sh", *args], lock=lock, network="none", labels={provision.RUN_LABEL: provision.UNSCOPED_RUN})
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def with_rate(live, rps):
    """The harness scope with another rate for the sandbox target, confirmed again (the confirmation is bound to the text)."""
    text = harness.SCOPE_TEXT.replace("rate: {rps: 50, burst: 100}", "rate: {rps: %s, burst: 5}" % rps)      # the burst is 5
    assert text != harness.SCOPE_TEXT
    (live.root / paths.STATE_DIR / "scope.yml").write_text(text, encoding="utf-8")
    scope = qa_guard.need_scope(live.root)
    confirmations.confirm(paths.approvals_dir(live.root), run_id=live.run_id, scope_sha256=scope.sha256,
                          answer="yes, this scope is right (live harness plays the human)")


def zap(live, *args, timeout=1800.0):
    done = live.script(SEC / "zap_cmd.py", "zap", "--run", live.run_id, *args, timeout=timeout)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


def small(text, alerts=6, body=700):
    """A recorded ZAP report cut down for a fixture: the first alerts, every body at most `body` characters, and none of the
    run's counters (`statistics`, `insights`), which are many lines of tool bookkeeping the importer never reads."""
    document = json.loads(text)
    for key in ("statistics", "insights", "sequences"):
        document.pop(key, None)
    for site in document.get("site", []):
        site.pop("statistics", None)
        site["alerts"] = site.get("alerts", [])[:alerts]
        for alert in site["alerts"]:
            alert["instances"] = alert.get("instances", [])[:2]
            for instance in alert["instances"]:
                for key in ("request-body", "response-body"):
                    if isinstance(instance.get(key), str):
                        instance[key] = instance[key][:body]
    return json.dumps(document, indent=2)


class ZapImage(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        harness.need_tool("zap")

    def test_the_addons_the_plans_need_are_in_the_image_and_notel_is_an_option(self):
        done = zap_container("-silent", "-notel", "-cmd", "-dir", zap_cmd.HOME_DIR, "-addonlist")
        self.assertEqual(done.returncode, 0, done.stderr[-500:])
        rows = {}
        for line in done.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                rows[parts[1]] = (parts[2], parts[3])
        for addon in REQUIRED_ADDONS:
            self.assertIn(addon, rows, "the image has no %s add-on" % addon)
        self.assertEqual(rows["automation"][0], "v0.62.0")
        print("zap add-ons: " + ", ".join("%s %s" % (a, rows[a][0]) for a in REQUIRED_ADDONS))
        self.assertIn("firefox", subprocess.run(
            provision.docker_argv("zap", ["-c", "command -v firefox-esr firefox"], lock=provision.load_lock(),
                                  entrypoint="bash", labels={provision.RUN_LABEL: provision.UNSCOPED_RUN}),
            capture_output=True, text=True).stdout, "the AJAX spider needs Firefox in the image")
        good = zap_container("-silent", "-notel", "-cmd", "-dir", zap_cmd.HOME_DIR, "-version")
        bad = zap_container("-silent", "-notelbogus", "-cmd", "-dir", zap_cmd.HOME_DIR, "-version")
        self.assertEqual(good.returncode, 0)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Unsupported option", bad.stdout + bad.stderr)
        self.assertIn("2.17.1", good.stdout)


class ZapOnJuiceShop(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        self.base = self.live.url("shop", 3000) + "/"

    def left_over(self):
        return self.live.labelled()

    def no_token_anywhere(self, folder):
        token = self.live.env[harness.ROLE_TOKEN_ENV]
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)

    def test_a_baseline_plan_and_a_short_active_scan_through_the_forwarder(self):
        live = self.live
        with_rate(live, 1.5)                                         # 90 a minute: one thread, 667 ms between requests
        started = time.monotonic()
        code, out, err = zap(live, "--target", self.base, "--mode", "baseline", "--max-minutes", "4")
        baseline_seconds = time.monotonic() - started
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual(out["status"], "ran", out)
        self.assertIn(out["exit"], (0, 1, 2), out)
        folder = live.runs_dir() / "dast" / "zap" / "1"
        for name in ("plan.yaml", "invocation.json", "report.json", "report.sarif.json", "run.log"):
            self.assertTrue((folder / name).is_file(), (name, sorted(p.name for p in folder.iterdir())))
        self.assertNotIn("activeScan", (folder / "plan.yaml").read_text())
        print("baseline: %.0f s, exit %s, %s alert instances" % (baseline_seconds, out["exit"], out["results"]))
        self.assertGreater(out["results"], 0)
        raw = (folder / "report.json").read_text()
        document = json.loads(raw)
        self.assertEqual(document["@programName"], "ZAP")
        self.assertEqual(document["@version"], "2.17.1")
        instance = document["site"][0]["alerts"][0]["instances"][0]
        self.assertIn("request-header", instance)                  # traditional-json-plus keeps the messages
        harness.record("zap", "report.json", small(raw))
        harness.record("zap", "report.sarif.json", small_sarif((folder / "report.sarif.json").read_text()))
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])      # the ZAP container is gone (--rm)
        # the active scan, one thread, time-capped, with the role's token
        started = time.monotonic()
        code, out, err = zap(live, "--target", self.base, "--mode", "full", "--max-minutes", "6", "--role", "shopper")
        full_seconds = time.monotonic() - started
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual(out["status"], "ran", out)
        full = live.runs_dir() / "dast" / "zap" / "2"
        plan = (full / "plan.yaml").read_text()
        self.assertIn("type: activeScan", plan)
        self.assertIn("threadPerHost: 1", plan)
        self.assertIn("delayInMs: 667", plan)
        self.no_token_anywhere(live.runs_dir())
        print("full: %.0f s, exit %s, %s alert instances" % (full_seconds, out["exit"], out["results"]))
        self.assertLess(full_seconds, 6 * 60 + 5 * 60 + 180)
        # the ledger knows both runs, through the guard
        ledger = (live.runs_dir() / "ledger.jsonl").read_text()
        self.assertEqual(len(re.findall(r'"scanner": ?"zap"', ledger)), 2)
        self.assertGreaterEqual(ledger.count('"event":"action.start"') + ledger.count('"event": "action.start"'), 2)
        # nothing is left behind
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])
        found = dast_import.candidates("zap", full, run_dir=live.runs_dir())
        self.assertGreater(len(found["candidates"]), 0)


def small_sarif(text):
    """A recorded SARIF report cut down for a fixture: the first results of the run, and the rules those results use."""
    document = json.loads(text)
    for run in document.get("runs", []):
        run["results"] = run.get("results", [])[:8]
        used = {r.get("ruleId") for r in run["results"]}
        driver = run.get("tool", {}).get("driver", {})
        driver["rules"] = [r for r in driver.get("rules", []) if r.get("id") in used or any(
            str(u).startswith(str(r.get("id"))) for u in used)][:8]
    return json.dumps(document, indent=2)


class ZapPace(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)

    def test_the_requests_that_reach_the_target_stay_at_the_scopes_rate(self):
        live = self.live
        rps, burst = 2, 5
        with_rate(live, rps)
        listing = subprocess.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=qa-%s" % live.run_id,
                                  "--filter", "label=com.docker.compose.service=redirect", "--format", "{{.Names}}"],
                                 capture_output=True, text=True).stdout.split()
        self.assertEqual(len(listing), 1, listing)
        target = live.url("redirect", 8080) + "/"
        code, out, err = zap(live, "--target", target, "--mode", "full", "--max-minutes", "3")
        self.assertEqual(code, 0, err[-800:])
        logs = subprocess.run(["docker", "logs", listing[0]], capture_output=True, text=True)
        stamps = RATE_LINE.findall(logs.stdout + logs.stderr)
        per_second = {}
        for stamp in stamps:
            per_second[stamp] = per_second.get(stamp, 0) + 1
        print("pace: %d requests in %d seconds, busiest second %d (scope %s a second), plan exit %s"
              % (len(stamps), len(per_second), max(per_second.values() or [0]), rps, out.get("exit")))
        self.assertGreater(len(stamps), 30, "the scan sent too little to say anything about its pace")
        seconds = max(1, len(per_second))
        # the limiter works on whole windows, so one clock second can hold the end of one window and the start of the next:
        # the busiest second stays within the scope's burst, and the average within its rate
        self.assertLessEqual(max(per_second.values()), burst)
        self.assertLessEqual(float(len(stamps)) / seconds, rps)


class ZapAuth(unittest.TestCase):
    """A scan that is silently unauthenticated would pass every other test: the same alerts come back. Here a tiny server in the
    sandbox prints, per request, whether an `Authorization` header came (its scheme and length, never the value)."""

    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)

    def requests_seen(self, container):
        done = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
        return [line for line in (done.stdout + done.stderr).splitlines() if line.startswith("REQ ")]

    def test_the_role_token_reaches_the_target_and_a_run_without_a_role_sends_none(self):
        live = self.live
        with_rate(live, 2)
        container = subprocess.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=qa-%s" % live.run_id,
                                    "--filter", "label=com.docker.compose.service=headers", "--format", "{{.Names}}"],
                                   capture_output=True, text=True).stdout.split()
        self.assertEqual(len(container), 1, container)
        target = live.url("headers", 8080) + "/"
        token = live.env[harness.ROLE_TOKEN_ENV]
        # without a role: requests come, none carries a credential
        code, out, err = zap(live, "--target", target, "--mode", "baseline", "--max-minutes", "2")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        plain = self.requests_seen(container[0])
        self.assertGreater(len(plain), 3, plain)
        self.assertTrue(all(line.endswith("auth=absent") for line in plain), sorted(set(plain))[:5])
        # with a role: every request carries `Authorization: Bearer <the role's token>` (one length: "Bearer " and the token)
        code, out, err = zap(live, "--target", target, "--mode", "baseline", "--max-minutes", "2", "--role", "shopper")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        both = self.requests_seen(container[0])
        authenticated = both[len(plain):]
        self.assertGreater(len(authenticated), 3, authenticated)
        expected = "auth=present scheme=Bearer len=%d" % len("Bearer " + token)
        self.assertEqual({line.split(" ", 2)[2] for line in authenticated}, {expected}, sorted(set(authenticated))[:5])
        print("auth header: %d requests without a role, none with one; %d with the role, all '%s'"
              % (len(plain), len(authenticated), expected.replace(str(len("Bearer " + token)), "N")))
        # the token is in no log line of the container and no file of the run
        done = subprocess.run(["docker", "logs", container[0]], capture_output=True, text=True)
        self.assertNotIn(token, done.stdout + done.stderr)
        for path in live.runs_dir().rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)


class ZapAjax(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)

    def test_the_ajax_spider_starts_firefox_in_the_hardened_container(self):
        live = self.live
        with_rate(live, 2)
        code, out, err = zap(live, "--target", live.url("shop", 3000) + "/", "--mode", "baseline", "--ajax", "--max-minutes", "5")
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual(out["status"], "ran", out)
        print("ajax: exit %s, %s alert instances, plan notes %s" % (out["exit"], out["results"], out.get("plan_notes")))
        log = (live.runs_dir() / "dast" / "zap" / "1" / "run.log").read_text(errors="replace")
        found = re.search(r"Job spiderAjax found ([0-9]+) URLs", log)
        print("ajax spider: %s" % (found.group(0) if found else "no line"))
        self.assertIsNotNone(found, "the plan has an AJAX spider job: its progress is in the log")
        self.assertGreater(int(found.group(1)), 0, "the browser did not start: the AJAX spider found nothing")
        self.assertIn(out["exit"], (0, 1, 2))


if __name__ == "__main__":
    unittest.main()
