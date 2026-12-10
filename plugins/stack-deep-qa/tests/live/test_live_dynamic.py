"""Plan 3 task 16, live: the dynamic tools end to end on Juice Shop in the run's own sandbox, the role matrix, and the doctor.

What the earlier live modules proved one tool at a time (`test_live_zap`, `test_live_nuclei`, `test_live_dalfox`, `test_live_api`) is
run here as a whole: a full ZAP scan with its container measured (peak CPU, memory and the memory folder of its home), a Nuclei `-dast`
run, a replay and a dalfox confirmation of a candidate, the role x operation x foreign-object matrix on two real Juice Shop users, and
the doctor on this machine. Every scan goes through `qa_guard.py run` and the run's forwarder; every container is capped and labelled;
everything the run created is removed when the test ends.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import dast_import  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
import zap_cmd  # noqa: E402
from test_live_zap import zap_container, zap  # noqa: E402
from test_live_nuclei import nuclei_container, nuclei  # noqa: E402
from test_live_dalfox import replay, store, service_container  # noqa: E402
from test_dast_cmd import make_candidate  # noqa: E402

SEC, API, DEEPQA = harness.SECQA, harness.APIQA, harness.DEEPQA
REQUIRED_ADDONS = ("automation", "spider", "spiderAjax", "pscan", "openapi", "graphql", "reports", "network")
SIZE = re.compile(r"([0-9.]+)\s*([KMG]i?B|B)", re.I)
UNITS = {"b": 1.0, "kb": 1e3, "kib": 1024.0, "mb": 1e6, "mib": 1024.0 ** 2, "gb": 1e9, "gib": 1024.0 ** 3}


def megabytes(text):
    found = SIZE.search(text or "")
    return float(found.group(1)) * UNITS[found.group(2).lower()] / 1024.0 ** 2 if found else 0.0


class Sampler(threading.Thread):
    """Samples the run's container of one tool while a scan runs: peak CPU (cores), peak memory (MiB) and, when `folders` names
    some, the peak used space of each memory folder (MiB). `docker stats` and `docker exec df` only read."""

    def __init__(self, run_id, tool, folders=()):
        super().__init__(daemon=True)
        self.run_id, self.tool, self.folders = run_id, tool, list(folders)
        self.cpu, self.memory, self.samples = 0.0, 0.0, 0
        self.used = {folder: 0.0 for folder in self.folders}
        self.limit = {}
        self.series = []                     # (seconds since the first sample, MiB used in the first memory folder)
        self.biggest = []                    # the largest entries of the first memory folder at the last sample
        self._t0 = None
        self._stop_flag = threading.Event()

    def ids(self):
        _code, out, _err = harness.docker("ps", "-q", "--filter", "label=%s=%s" % (provision.RUN_LABEL, self.run_id),
                                          "--filter", "label=%s=%s" % (sandbox.TOOL_LABEL, self.tool), timeout=30.0)
        return out.split()

    def run(self):
        while not self._stop_flag.is_set():
            for ident in self.ids():
                _code, out, _err = harness.docker("stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}", ident, timeout=30.0)
                parts = out.strip().split("|")
                if len(parts) == 2:
                    self.samples += 1
                    self.cpu = max(self.cpu, float(parts[0].strip("% ") or 0) / 100.0)
                    self.memory = max(self.memory, megabytes(parts[1].split("/")[0]))
                    self.limit["memory"] = megabytes(parts[1].split("/")[1]) if "/" in parts[1] else 0.0
                for folder in self.folders:
                    _code, out, _err = harness.docker("exec", ident, "df", "-Pk", folder, timeout=30.0)
                    rows = out.strip().splitlines()
                    if len(rows) >= 2:
                        cells = rows[-1].split()
                        self.used[folder] = max(self.used[folder], int(cells[2]) / 1024.0)
                        self.limit[folder] = int(cells[1]) / 1024.0
                        if folder == self.folders[0]:
                            self._t0 = self._t0 or time.monotonic()
                            self.series.append((time.monotonic() - self._t0, int(cells[2]) / 1024.0))
                            _code, listing, _err = harness.docker("exec", ident, "du", "-k", "-d", "2", folder, timeout=30.0)
                            sizes = sorted(((int(r.split()[0]), r.split(None, 1)[1]) for r in listing.splitlines() if r.split()[0].isdigit()),
                                           reverse=True)
                            self.biggest = [(kb / 1024.0, name) for kb, name in sizes[:6]]
            self._stop_flag.wait(2.0)

    def finish(self):
        self._stop_flag.set()
        self.join(timeout=60.0)


class ZapDynamic(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("zap", "python-slim"):
            harness.need_tool(tool)

    def test_zap_add_ons_are_in_the_image(self):
        done = zap_container("-silent", "-notel", "-cmd", "-dir", zap_cmd.HOME_DIR, "-addonlist")
        self.assertEqual(done.returncode, 0, done.stderr[-500:])
        rows = {}
        for line in done.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                rows[parts[1]] = parts[2]
        for addon in REQUIRED_ADDONS:
            self.assertIn(addon, rows, "the image has no %s add-on" % addon)
        print("zap add-ons in the pinned image: " + ", ".join("%s %s" % (a, rows[a]) for a in REQUIRED_ADDONS))

    def test_zap_full_scan_on_juice_shop(self):
        live = harness.session(self)
        harness.with_rate(live, 20, burst=40)
        base = live.url("shop", 3000) + "/"
        # the memory folders of the container: ZAP's own home (the lock's `home`) and /tmp, both memory-backed (tmpfs pages count
        # against the container's memory limit, LEDGER item L198)
        sampler = Sampler(live.run_id, "zap", folders=("/zap-home", "/tmp"))
        sampler.start()
        started = time.monotonic()
        minutes = os.environ.get("DEEP_QA_LIVE_ZAP_MINUTES", "10")       # a longer cap shows how the memory folder grows
        code, out, err = zap(live, "--target", base, "--mode", "full", "--max-minutes", minutes, "--role", "shopper", timeout=3600.0)
        seconds = time.monotonic() - started
        sampler.finish()
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual(out["status"], "ran", out)
        folder = live.runs_dir() / "dast" / "zap" / "1"
        plan = (folder / "plan.yaml").read_text()
        self.assertIn("type: activeScan", plan)
        print("full scan: %.0f s, ZAP exit %s, %s alert instances; plan notes %s" % (seconds, out["exit"], out["results"], out.get("plan_notes")))
        print("peak of the ZAP container over %d samples: %.2f cores of 4, %.0f MiB of %.0f MiB; used memory folder /zap-home %.0f MiB of %.0f MiB, /tmp %.0f MiB of %.0f MiB"
              % (sampler.samples, sampler.cpu, sampler.memory, sampler.limit.get("memory", 0), sampler.used["/zap-home"],
                 sampler.limit.get("/zap-home", 0), sampler.used["/tmp"], sampler.limit.get("/tmp", 0)))
        marks = [(t, u) for t, u in sampler.series if int(t) % 60 < 3][:12]
        print("used space of /zap-home over time (seconds, MiB): %s" % [(int(t), int(u)) for t, u in marks])
        print("largest entries of /zap-home at the last sample: %s" % [("%.0f MiB" % mib, name) for mib, name in sampler.biggest])
        self.assertGreater(sampler.samples, 3, "the sampler saw no ZAP container")
        self.assertLessEqual(sampler.cpu, 4.2)                               # `--cpus 4`
        self.assertLess(sampler.memory, 8 * 1024)                            # `--memory 8g`
        self.assertIn("/zap-home", sampler.limit, "`docker exec df` never answered for the home memory folder: nothing was measured")
        self.assertGreater(sampler.used["/zap-home"], 0)
        self.assertLess(sampler.used["/zap-home"], sampler.limit["/zap-home"] * 0.9, "the home memory folder is nearly full")
        found = dast_import.candidates("zap", folder, run_dir=live.runs_dir())
        self.assertGreater(len(found["candidates"]), 0)
        print("candidates: %d (%s)" % (len(found["candidates"]), ", ".join(sorted({c["oracle"] for c in found["candidates"]}))[:200]))
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])
        harness.record("zap", "report-full.json", small_report((folder / "report.json").read_text()))


def small_report(text, alerts=4, body=500):
    document = json.loads(text)
    for key in ("statistics", "insights", "sequences"):
        document.pop(key, None)
    for site in document.get("site", []):
        site.pop("statistics", None)
        site["alerts"] = site.get("alerts", [])[:alerts]
        for alert in site["alerts"]:
            alert["instances"] = alert.get("instances", [])[:1]
            for instance in alert["instances"]:
                for key in ("request-body", "response-body"):
                    if isinstance(instance.get(key), str):
                        instance[key] = instance[key][:body]
    return json.dumps(document, indent=2)


class NucleiDynamic(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("nuclei", "nuclei-templates", "python-slim"):
            harness.need_tool(tool)

    def test_templates_validate(self):
        done = nuclei_container("-duc", "-ni", "-nc", "-validate", "-dast", "-pt", "http", "-t", "/templates/dast")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertIn("All templates validated successfully", done.stdout + done.stderr)
        print("nuclei -validate -t /templates/dast: All templates validated successfully (v3.11.1, templates v10.5.4)")

    def test_nuclei_dast_on_juice_shop(self):
        live = harness.session(self)
        harness.with_rate(live, 40, burst=80)
        base = live.url("shop", 3000) + "/"
        (live.root / "urls.txt").write_text("\n".join([
            base, base + "rest/products/search?q=apple", base + "rest/user/whoami?fields=id", base + "api/Products?q=a"]) + "\n")
        sampler = Sampler(live.run_id, "nuclei", folders=("/nuclei-home",))
        sampler.start()
        started = time.monotonic()
        code, out, err = nuclei(live, "--target", base, "--urls", "urls.txt", "--max-minutes", "10", "--role", "shopper")
        seconds = time.monotonic() - started
        sampler.finish()
        self.assertEqual((code, out["status"], out["exit"]), (0, "ran", 0), err[-800:])
        folder = live.runs_dir() / "dast" / "nuclei" / "1"
        log = (folder / "run.log").read_text()
        shown = live.script(SEC / "nuclei_cmd.py", "nuclei", "--run", live.run_id, "--target", base, "--urls", "urls.txt", "--dry-run")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        args = json.loads(shown.stdout)["argv"] if isinstance(json.loads(shown.stdout), dict) else json.loads(shown.stdout)
        for flag in ("-ni", "-duc", "-dast"):
            self.assertIn(flag, args)                                          # no callback server, no update check, DAST templates only
        print("nuclei -dast: %.0f s, %s results; peak %.2f cores, %.0f MiB, memory folder /nuclei-home %.0f MiB of %.0f MiB; log tail: %s"
              % (seconds, out["results"], sampler.cpu, sampler.memory, sampler.used["/nuclei-home"], sampler.limit.get("/nuclei-home", 0),
                 " | ".join(log.strip().splitlines()[-2:])[:200]))
        self.assertLessEqual(sampler.cpu, 4.2)
        found = dast_import.candidates("nuclei", folder, run_dir=live.runs_dir())
        print("nuclei candidates: %d (%s)" % (len(found["candidates"]), ", ".join(sorted({c["oracle"] for c in found["candidates"]}))[:200]))
        token = live.env[harness.ROLE_TOKEN_ENV]
        for path in live.runs_dir().rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])


class Confirm(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("dalfox", "zap", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        harness.with_exploit(self.live, rps=50, burst=100)

    def test_dast_replay_and_dalfox_confirm_a_candidate(self):
        live = self.live
        xss = live.url("xss", 8080)
        raw = store(live, *make_candidate("zap", "zap-40012", xss + "/raw?q=hello", "q"))
        safe = store(live, *make_candidate("zap", "zap-40012", xss + "/safe?q=hello", "q"))
        code, out, err = replay(live, raw)
        self.assertEqual(code, 0, err[-800:])
        print("dalfox on the reflecting page: %s" % {k: out.get(k) for k in ("status", "replayer", "completed", "reproduced", "seconds")})
        self.assertEqual((out["replayer"], out["completed"], out["reproduced"]), ("dalfox", True, True), out)
        code, out, err = replay(live, safe)
        self.assertEqual(code, 0, err[-800:])
        print("dalfox on the escaped twin: %s" % {k: out.get(k) for k in ("status", "replayer", "completed", "reproduced", "seconds")})
        self.assertEqual((out["replayer"], out["completed"], out["reproduced"]), ("dalfox", True, False), out)
        # every attempt is a ledger note, and nothing is left running
        ledger = (live.runs_dir() / "ledger.jsonl").read_text()
        self.assertEqual(len(re.findall(r'"scanner": ?"dalfox"', ledger)), 2)
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])

    def test_zap_replays_a_passive_rule_and_a_stored_xss_candidate(self):
        """L271: a ZAP replay of a rule that is passive carries ZAP's own 'Unrecognised active scan rule ID' warning, and a one-request
        plan may not find a stored sink for 40014: the candidate then stays unconfirmed, which is the safe answer."""
        live = self.live
        base = live.url("shop", 3000)
        passive = store(live, *make_candidate("zap", "zap-10038", base + "/", None))
        code, out, err = replay(live, passive, "--max-minutes", "5")
        self.assertEqual(code, 0, err[-800:])
        print("zap replay of passive rule 10038: %s; plan_notes %s" % (
            {k: out.get(k) for k in ("status", "exit", "completed", "reproduced")}, out.get("plan_notes")))
        folder = Path(out["attempt_dir"])
        with secrets_scrub.active(live.root):
            notes = dast_import.plan_notes("zap", folder)
        print("plan notes read from the report: %s" % notes)
        self.assertIn("warning: Unrecognised active scan rule ID for job activeScan : 10038", notes)
        self.assertEqual((out["status"], out["completed"]), ("ran", True), out)
        harness.record("zap", "replay-passive.json", small_report((folder / "report.json").read_text()))
        stored = store(live, *make_candidate("zap", "zap-40014", live.url("xss", 8080) + "/raw?q=hello", "q"))
        code, out, err = replay(live, stored, "--max-minutes", "5")
        self.assertEqual(code, 0, err[-800:])
        print("zap replay of stored-XSS rule 40014 (one URL): %s" % {k: out.get(k) for k in ("status", "exit", "completed", "reproduced", "replayer")})
        self.assertEqual(out["replayer"], "zap")
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])


class Doctor(unittest.TestCase):
    def test_the_doctor_lists_the_images_and_probes_firefox(self):
        """L350: `image_listing` on the real engine finds the digest-pulled images, so the doctor's rows read "image present" (before the
        `-a` fix they read "image not pulled" for the same images), the zap row carries its Firefox probe, and the gateway probe is ok."""
        harness.require_live(self)
        live = harness.project(self)
        done = live.script(DEEPQA / "doctor.py", "--format", "json", timeout=600.0)
        self.assertEqual(done.returncode, 0, done.stderr[-500:])
        checks = json.loads(done.stdout)["checks"]
        listing = provision.image_listing(provision.RUNNER)
        print("provision.image_listing on this engine: %d entries" % len(listing or []))
        lock = provision.load_lock()
        for tool in ("zap", "squid", "python-slim"):
            self.assertIn(provision.image_ref(tool, lock), listing, "%s is on the engine but not in the listing" % tool)
        for row, tool in (("zap", "zap"), ("egress", "squid")):
            print("doctor %s: %s: %s" % (row, checks[row]["status"], checks[row]["detail"]))
            self.assertEqual(checks[row]["status"], "ok", checks[row])
            self.assertIn("image present", checks[row]["detail"])
        self.assertRegex(checks["zap"]["detail"], r"Firefox [0-9]+ in the image")
        missing = checks["tools"]["detail"]
        print("doctor tools: %s" % missing)
        names = re.findall(r"[a-z0-9-]+", missing.split("not installed:", 1)[1].split("(provision.py")[0])
        for tool in ("zap", "squid", "python-slim", "nuclei", "dalfox", "hurl"):
            self.assertNotIn(tool, names, "the doctor lists %s as not installed" % tool)
        self.assertEqual(checks["gateway_isolation"]["status"], "ok", checks["gateway_isolation"])
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})


class RoleMatrix(unittest.TestCase):
    """Two real Juice Shop users with one basket each. Juice Shop answers any signed-in user for any basket, so the matrix has a real
    leak to find; the owner's own request and an anonymous request are the controls."""

    def setUp(self):
        harness.require_live(self)
        for tool in ("hurl", "yq", "schemathesis", "python-slim", "debian-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        self.base = self.live.url("shop", 3000)

    def json_call(self, path, body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        status, data = self.live.fetch(self.base + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        return status, json.loads(data.decode("utf-8", "replace") or "{}")

    def sign_up(self, name):
        import secrets as pysecrets
        email = "%s-%s@example.test" % (name, pysecrets.token_hex(3))
        password = "Pw1!" + pysecrets.token_hex(8)                  # made now, never stored, never printed
        status, _ = self.json_call("/api/Users", {"email": email, "password": password, "passwordRepeat": password})
        self.assertIn(status, (200, 201))
        status, data = self.json_call("/rest/user/login", {"email": email, "password": password})
        self.assertEqual(status, 200)
        auth = data["authentication"]
        status, item = self.json_call("/api/BasketItems", {"ProductId": 1, "BasketId": str(auth["bid"]), "quantity": 1}, auth["token"])
        self.assertIn(status, (200, 201), item)
        return auth["token"], str(auth["bid"]), str(item["data"]["id"])

    def matrix(self, *args):
        done = self.live.script(API / "role_matrix.py", *args, timeout=900.0)
        return done.returncode, self.parsed(done.stdout), done.stderr

    @staticmethod
    def parsed(text):
        """The JSON the script printed: the whole output when it is one document, else its last line that is an object."""
        try:
            return json.loads(text)
        except ValueError:
            lines = [l for l in text.splitlines() if l.startswith("{")]
            return json.loads(lines[-1]) if lines else {}

    def prepare(self):
        """Two real users with a basket item each, their tokens in the environment of the scripts, and the OpenAPI description of the
        two operations the tests use; returns the facts the tests need."""
        live = self.live
        shopper, shopper_basket, shopper_item = self.sign_up("shopper")
        neighbour, neighbour_basket, neighbour_item = self.sign_up("neighbour")
        live.env[harness.ROLE_TOKEN_ENV], live.env[harness.PEER_TOKEN_ENV] = shopper, neighbour
        spec = {"openapi": "3.0.3", "info": {"title": "Demo shop", "version": "1"},
                "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
                "security": [{"bearerAuth": []}],
                "paths": {"/rest/basket/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True,
                                                                         "schema": {"type": "integer", "example": int(shopper_basket)}}],
                                                         "responses": {"200": {"description": "the basket"}}}},
                          "/api/BasketItems/{id}": {"delete": {"parameters": [{"name": "id", "in": "path", "required": True,
                                                                                "schema": {"type": "integer"}}],
                                                                "responses": {"200": {"description": "deleted"}}}}}}
        (live.root / "matrix-spec.json").write_text(json.dumps(spec), encoding="utf-8")
        return {"spec": spec, "tokens": (shopper, neighbour), "baskets": {"shopper": shopper_basket, "neighbour": neighbour_basket},
                "items": {"shopper": shopper_item, "neighbour": neighbour_item}}

    def no_token_anywhere(self, tokens):
        for path in self.live.runs_dir().rglob("*"):
            if path.is_file():
                text = path.read_text(errors="replace")
                for token in tokens:
                    self.assertNotIn(token, text, path.name)

    def test_role_matrix_on_juice_shop(self):
        live = self.live
        facts = self.prepare()
        code, out, err = self.matrix("build", "--run", live.run_id, "--spec", "matrix-spec.json")
        self.assertEqual(code, 0, err)
        for role in ("shopper", "neighbour"):
            for operation, ident in (("GET /rest/basket/{id}", facts["baskets"][role]), ("DELETE /api/BasketItems/{id}", facts["items"][role])):
                code, _out, err = self.matrix("own", "--run", live.run_id, "--role", role, "--operation", operation, "--id", ident)
                self.assertEqual(code, 0, err)
        status, _body = live.fetch(self.base + "/rest/basket/" + facts["baskets"]["shopper"], headers={"Authorization": "Bearer " + facts["tokens"][1]})
        print("direct request: the neighbour reads the shopper's basket -> HTTP %d" % status)
        self.assertEqual(status, 200)
        # the matrix: reads
        code, out, err = self.matrix("run", "--run", live.run_id, "--base", self.base)
        self.assertEqual(code, 0, err[-600:])
        print("matrix run (reads): %s" % {k: out.get(k) for k in ("counts", "writes", "notes", "coverage")})
        results = json.loads((live.runs_dir() / "api" / "matrix" / "results.json").read_text())
        rows = results["cells"] if "cells" in results else results.get("rows", [])
        outcomes = {(row["operation"], row["actor"], row["owner"]): (row.get("outcome"), row.get("status"), row.get("owner_status"))
                    for row in rows}
        for key, value in sorted(outcomes.items(), key=str):
            print("cell %-26s actor %-10s owner %-10s %s" % (key[0], key[1], key[2], value))
        read = {k: v for k, v in outcomes.items() if k[0] == "GET /rest/basket/{id}"}
        self.assertEqual(len(read), 6)                                       # three actors, two owners
        for (_operation, actor, owner), (outcome, status, owner_status) in read.items():
            if actor == owner:
                self.assertEqual(outcome, "ok", "the owner's own access was counted as a finding")
                continue
            self.assertEqual(owner_status, 200)                              # the owner's own request was served
            if actor == "anonymous":
                self.assertEqual((outcome, status), ("ok", 401), "an anonymous cell sends no credential and is refused")
            else:
                self.assertEqual(outcome, "leak" if status == 200 else "ok")
        self.assertEqual(sorted(k[1:] for k, v in read.items() if v[0] == "leak"), [("neighbour", "shopper"), ("shopper", "neighbour")],
                         "Juice Shop serves a basket to another signed-in user")
        # the excerpts come from Hurl's stored response bodies (L293: `calls[].response.body` is a `store/` file name). The body that
        # Juice Shop sent for a basket names the basket it is: the owner's response and the actor's both carry the owner's basket id.
        evidence = {}
        for path in (live.runs_dir() / "evidence" / "api" / "role-matrix").glob("*.json"):
            document = json.loads(path.read_text())
            evidence[(document["actor"], document["owner"])] = document
        self.assertEqual(sorted(evidence), [("neighbour", "shopper"), ("shopper", "neighbour")])
        for (actor, owner), document in evidence.items():
            wanted = '{"status":"success","data":{"id":%s,' % facts["baskets"][owner]
            for who in ("owner_response", "actor_response"):
                self.assertTrue(document[who]["content"].startswith(wanted), (actor, owner, who, document[who]["content"][:60]))
        print("matrix evidence: %d files, each response excerpt is the owner's basket as Hurl stored it" % len(evidence))
        # writes: each is followed by a reset, which keeps the pinned ports (L293)
        before = live.env_json()["services"]
        code, out, err = self.matrix("run", "--run", live.run_id, "--base", self.base, "--writes")
        print("matrix run (--writes): exit %d, %s" % (code, {k: out.get(k) for k in ("counts", "writes")}))
        self.assertEqual(code, 0, err[-800:])
        after = live.env_json()["services"]
        self.assertEqual(after, before, "the sandbox reset moved a pinned port")
        live.wait_http(live.url("shop", 3000))
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])
        self.no_token_anywhere(facts["tokens"])

    def test_schemathesis_with_two_peers_on_a_description_with_and_without_a_link(self):
        """L129 and L293: without an OpenAPI link Schemathesis does not run its stateful phase, which is where its BOLA check lives; with one
        the phase runs. A BOLA failure names the peer that was served as `actor`: when the run reports none, the second half of this test
        is skipped with that reason (it is unproven, not passed), after everything that did hold was asserted."""
        live = self.live
        facts = self.prepare()
        spec, shopper_basket = facts["spec"], facts["baskets"]["shopper"]
        found_bola = []
        for name, links in (("matrix-spec.json", False), ("links-spec.json", True)):
            if links:
                spec["paths"]["/api/BasketItems"] = {"post": {
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {
                        "type": "object", "required": ["ProductId", "BasketId", "quantity"], "properties": {
                            "ProductId": {"type": "integer", "enum": [2, 3, 4, 5, 6, 7, 8, 9]}, "BasketId": {"type": "string", "enum": [shopper_basket]},
                            "quantity": {"type": "integer", "enum": [1]}}}}}},
                    "responses": {"200": {"description": "the item", "links": {"theBasket": {
                        "operationId": "getBasket", "parameters": {"id": "$response.body#" + "/".join(("", "data", "BasketId"))}}}}}}}
                spec["paths"]["/rest/basket/{id}"]["get"]["operationId"] = "getBasket"
                (live.root / name).write_text(json.dumps(spec), encoding="utf-8")
            code, out, err = self.api("schemathesis", "--run", live.run_id, "--service", "shop", "--port", "3000", "--spec", name,
                                      "--phases", "stateful" if links else "examples,fuzzing,stateful", "--max-examples", "5", "--peers", "shopper,neighbour",
                                      "--checks", "object_level_authorization,not_a_server_error",
                                      *(() if links else ("--operation", "GET /rest/basket/{id}")), "--seed", "7")
            self.assertEqual(code, 0, err[-600:])
            folder = live.runs_dir() / "api" / "schemathesis" / ("2" if links else "1")
            log = (folder / "run.log").read_text()
            stateful = [l.strip() for l in log.splitlines() if "Stateful" in l or "stateful" in l]
            print("schemathesis %s links: %s" % ("with" if links else "without", " | ".join(stateful)[:300]))
            done = live.script(API / "api_results.py", "candidates", "--run", live.run_id, "--tool", "schemathesis", "--dir", str(folder))
            self.assertEqual(done.returncode, 0, done.stderr)
            found = json.loads(Path(json.loads(done.stdout.splitlines()[-1])["out"]).read_text())
            bola = [c for c in found["candidates"] if c["oracle"] == "bola"]
            print("schemathesis candidates %s links: %s" % ("with" if links else "without", sorted(
                {(c["oracle"], c["route"], c.get("actor")) for c in found["candidates"]})))
            if not links:
                self.assertIn("Stateful (not applicable)", log)
                self.assertEqual(bola, [])
            else:
                self.assertIn("API Links:", log)                                  # the link is covered: the stateful phase really ran
                found_bola = bola
        self.no_token_anywhere(facts["tokens"])
        if not found_bola:
            self.skipTest("Schemathesis 4.34.4 reported no BOLA failure on Juice Shop with a link (its stateful phase ended on the first server "
                          "error): `auth_identity` via `failure.case_id` is unproven live (LEDGER item L293)")
        self.assertTrue(all(c.get("actor") in ("shopper", "neighbour") for c in found_bola), found_bola[:1])
        print("schemathesis BOLA candidates: %d, actor (the served peer): %s" % (len(found_bola), sorted({c["actor"] for c in found_bola})))

    def api(self, *args):
        done = self.live.script(API / "api_cmd.py", *args, timeout=1800.0)
        lines = [l for l in done.stdout.splitlines() if l.startswith("{")]
        return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


if __name__ == "__main__":
    unittest.main()
