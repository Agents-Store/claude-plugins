"""Plan 3 task 7: Nuclei 3.11.1 on the pinned templates as `nuclei_cmd.py` runs it, on Juice Shop in the run's own sandbox.

Without a network the image validates the pinned `dast` templates (`nuclei -validate`); on the sandbox a `-dast` run goes through
`qa_guard.py run` and the run's forwarder, with a URL list and with an OpenAPI spec, and its JSONL is recorded as a fixture
(`DEEP_QA_LIVE_RECORD=1`). Two tiny servers in the sandbox prove what reaches a target: one prints, per request, whether an
`Authorization` header came (its scheme and length, never the value), so a `--role` run is shown to deliver the token and a run
without a role to send none; the timestamps of its log show the pace of the scope's rate, at half a request a second and at two.
The staging route (the egress proxy) is unit-tested; its live check is task 16.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import dast_import  # noqa: E402
import nuclei_cmd  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402

SEC = harness.SECQA
with_rate = harness.with_rate
LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T[0-9:.]+)Z (REQ .*)$")


def nuclei_container(*args, timeout=300.0):
    """The pinned image with the limits and the labels `nuclei_cmd.py` uses, the pinned templates mounted read-only, no network."""
    lock = provision.load_lock()
    templates = provision.release_path("nuclei-templates", lock, os.environ)
    argv = provision.docker_argv("nuclei", list(args), lock=lock, network="none", mounts=[provision.Mount(templates, "/templates", "ro")],
                                 labels={provision.RUN_LABEL: provision.UNSCOPED_RUN})
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def nuclei(live, *args, timeout=1800.0):
    done = live.script(SEC / "nuclei_cmd.py", "nuclei", "--run", live.run_id, *args, timeout=timeout)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


def service_container(live, service):
    found = subprocess.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=qa-%s" % live.run_id,
                            "--filter", "label=com.docker.compose.service=%s" % service, "--format", "{{.Names}}"],
                           capture_output=True, text=True).stdout.split()
    assert len(found) == 1, found
    return found[0]


def request_log(container):
    """`[(seconds since the epoch, 'REQ GET auth=...')]` of the header-logging server, from the engine's own timestamps."""
    done = subprocess.run(["docker", "logs", "-t", container], capture_output=True, text=True)
    rows = []
    for line in (done.stdout + done.stderr).splitlines():
        found = LOG_LINE.match(line)
        if found:
            stamp = found.group(1)
            seconds = datetime.strptime(stamp[:26], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
            rows.append((seconds, found.group(2)))
    return rows


def small(text, lines=12, body=700):
    """A recorded JSONL cut down for a fixture: the first results, request and response at most `body` characters, and none of
    the fields the importer never reads (the template's text, its path in this machine's tools folder, the curl command)."""
    kept = []
    for line in text.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        for key in ("template-path", "curl-command", "meta"):
            record.pop(key, None)
        info = record.get("info") or {}
        for key in ("description", "reference", "remediation", "metadata", "author", "tags", "impact"):
            info.pop(key, None)
        for key in ("request", "response"):
            if isinstance(record.get(key), str):
                record[key] = record[key][:body]
        kept.append(json.dumps(record))
        if len(kept) >= lines:
            break
    return "\n".join(kept) + "\n"


class NucleiImage(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        harness.need_tool("nuclei")
        harness.need_tool("nuclei-templates")

    def test_the_pinned_templates_load_in_the_pinned_engine_with_no_network(self):
        version = nuclei_container("-duc", "-version", "-nc")
        self.assertEqual(version.returncode, 0, version.stderr[-500:])
        self.assertIn("v3.11.1", version.stdout + version.stderr)
        self.assertIn("/nuclei-home/.config/nuclei", version.stdout + version.stderr)         # HOME is the memory folder, not a path in a user's home folder
        done = nuclei_container("-duc", "-ni", "-nc", "-validate", "-dast", "-pt", "http", "-t", "/templates/dast")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertIn("All templates validated successfully", done.stdout + done.stderr)
        print("nuclei -validate -t /templates/dast: %s" % "All templates validated successfully")
        listed = nuclei_container("-duc", "-ni", "-nc", "-dast", "-pt", "http", "-t", "/templates/dast", "-tl", "-silent")
        count = len([line for line in listed.stdout.splitlines() if line.strip().endswith(".yaml")])
        print("dast templates listed: %d" % count)
        self.assertGreater(count, 100)


class NucleiOnJuiceShop(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("nuclei", "nuclei-templates", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        self.base = self.live.url("shop", 3000) + "/"

    def test_a_dast_run_over_a_url_list_goes_through_the_guard_and_the_forwarder(self):
        live = self.live
        with_rate(live, 40, burst=80)
        (live.root / "urls.txt").write_text("\n".join([
            self.base, self.base + "rest/products/search?q=apple", self.base + "rest/user/whoami?fields=id",
            self.base + "redirect?to=https://github.com/juice-shop/juice-shop",
            "http://other.example.test/ignored?id=1"]) + "\n", encoding="utf-8")
        started = time.monotonic()
        code, out, err = nuclei(live, "--target", self.base, "--urls", "urls.txt", "--max-minutes", "10")
        seconds = time.monotonic() - started
        self.assertEqual(code, 0, err[-800:])
        self.assertEqual((out["status"], out["exit"], out["input"], out["urls"], out["dropped"]), ("ran", 0, "list", 4, 1), out)
        folder = live.runs_dir() / "dast" / "nuclei" / "1"
        for name in ("urls.txt", "invocation.json", "nuclei.jsonl", "run.log"):
            self.assertTrue((folder / name).is_file(), (name, sorted(p.name for p in folder.iterdir())))
        self.assertNotIn("other.example.test", (folder / "urls.txt").read_text())
        print("urls run: %.0f s, exit %s, %s results, input %s (%s urls, %s dropped)" % (seconds, out["exit"], out["results"], out["input"], out["urls"], out["dropped"]))
        raw = (folder / "nuclei.jsonl").read_text()
        log = (folder / "run.log").read_text()
        print("run.log tail: %s" % " | ".join(log.strip().splitlines()[-4:])[:400])
        found = dast_import.candidates("nuclei", folder, run_dir=live.runs_dir())
        print("candidates: %d (%s)" % (len(found["candidates"]), ", ".join(sorted({c["oracle"] for c in found["candidates"]}))[:300]))
        if out["results"]:
            self.assertGreater(len(found["candidates"]), 0)
            harness.record("nuclei", "nuclei.jsonl", small(raw))
        # the same list with a role: the token is on the wire, so it is in Nuclei's own file until the wrapper hides it by value
        code, out, err = nuclei(live, "--target", self.base, "--urls", "urls.txt", "--max-minutes", "10", "--role", "shopper")
        self.assertEqual((code, out["status"], out["exit"]), (0, "ran", 0), err[-800:])
        authed = live.runs_dir() / "dast" / "nuclei" / "2"
        raw_role = (authed / "nuclei.jsonl").read_text()
        token = live.env[harness.ROLE_TOKEN_ENV]
        self.assertNotIn(token, raw_role)
        for path in live.runs_dir().rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)
        print("role run: %s results; Authorization lines in the file: %d" % (out["results"], len(re.findall(r"Authorization: \*\*\*", raw_role))))
        if out["results"]:
            self.assertIn("Authorization: ***", raw_role)          # the header was sent, and its value is hidden in the file
            harness.record("nuclei", "nuclei-role.jsonl", small(raw_role))
        ledger = (live.runs_dir() / "ledger.jsonl").read_text()
        self.assertEqual(len(re.findall(r'"scanner": ?"nuclei"', ledger)), 2)
        self.assertEqual(sandbox.tool_containers(live.root, live.run_id), [])            # the container is gone (--rm)
        self.assertEqual(live.labelled()["containers"].count("nuclei"), 0)

    def test_a_dast_run_over_an_ordinary_openapi_spec_sends_requests_whatever_the_spec_says(self):
        """An ordinary spec has a required path parameter with no example and a `security` requirement; Nuclei 3.11.1 exits 1 on the
        first and ends in a silent skip of every request on the second. The wrapper's copy has neither problem."""
        live = self.live
        with_rate(live, 40, burst=80)
        spec = {"openapi": "3.0.3", "info": {"title": "Demo shop", "version": "1"}, "servers": [{"url": "https://prod.example.test/api"}],
                "security": [{"bearerAuth": []}],
                "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
                "paths": {"/rest/products/search": {"get": {"parameters": [{"name": "q", "in": "query", "required": True,
                                                                               "schema": {"type": "string"}}],
                                                            "responses": {"200": {"description": "ok"}}}},
                          "/rest/products/{id}/reviews": {"servers": [{"url": "https://elsewhere.example.test"}], "get": {
                              "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                              "responses": {"200": {"description": "ok"}}}},
                          "/rest/user/login": {"post": {"security": [],
                              "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {
                                  "email": {"type": "string"}, "password": {"type": "string"}}}}}},
                              "responses": {"200": {"description": "ok"}}}}}}
        (live.root / "api.json").write_text(json.dumps(spec), encoding="utf-8")
        for number, extra in ((1, ()), (2, ("--role", "shopper"))):
            started = time.monotonic()
            code, out, err = nuclei(live, "--target", self.base, "--openapi", "api.json", "--max-minutes", "10", *extra)
            seconds = time.monotonic() - started
            self.assertEqual(code, 0, err[-800:])
            self.assertEqual((out["status"], out["exit"], out["input"]), ("ran", 0, "openapi"), out)
            folder = live.runs_dir() / "dast" / "nuclei" / str(number)
            written = json.loads((folder / "spec.json").read_text())
            self.assertEqual(written["servers"], [{"url": self.base.rstrip("/")}])
            self.assertNotIn("example.test", (folder / "spec.json").read_text())
            self.assertNotIn("security", written)
            log = (folder / "run.log").read_text()
            loaded = re.search(r"Targets loaded for current scan: ([0-9]+)", log)
            self.assertIsNotNone(loaded, log[-600:])
            self.assertGreaterEqual(int(loaded.group(1)), 3)                      # a request per operation was loaded, none skipped
            exists = (folder / "nuclei.jsonl").exists()
            print("ordinary spec %s: %.0f s, exit %s, %s results, targets loaded %s, nuclei.jsonl exists: %s (%d bytes)"
                  % ("with a role" if extra else "without a role", seconds, out["exit"], out["results"], loaded.group(1), exists,
                     (folder / "nuclei.jsonl").stat().st_size if exists else -1))
            if out["results"] == 0:
                self.assertTrue(exists, "Nuclei 3.11.1 writes -o even with no results; the wrapper copes with a version that does not")
            found = dast_import.candidates("nuclei", folder, run_dir=live.runs_dir())
            print("ordinary spec candidates: %d (%s)" % (len(found["candidates"]), ", ".join(sorted({c["oracle"] for c in found["candidates"]}))[:200]))


class NucleiAuth(unittest.TestCase):
    """A scan that is silently unauthenticated would pass every other test. Here a tiny server in the sandbox prints, per request,
    whether an `Authorization` header came (its scheme and length, never the value)."""

    def setUp(self):
        harness.require_live(self)
        for tool in ("nuclei", "nuclei-templates", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)

    def test_the_role_token_reaches_the_target_and_a_run_without_a_role_sends_none(self):
        live = self.live
        with_rate(live, 20, burst=40)
        container = service_container(live, "headers")
        target = live.url("headers", 8080) + "/"
        (live.root / "urls.txt").write_text(target + "?id=1&name=a\n" + target + "item?q=x\n", encoding="utf-8")
        token = live.env[harness.ROLE_TOKEN_ENV]
        code, out, err = nuclei(live, "--target", target, "--urls", "urls.txt", "--max-minutes", "5")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        plain = request_log(container)
        self.assertGreater(len(plain), 3, plain)
        self.assertTrue(all(line.endswith("auth=absent") for _t, line in plain), sorted({l for _t, l in plain})[:5])
        code, out, err = nuclei(live, "--target", target, "--urls", "urls.txt", "--max-minutes", "5", "--role", "shopper")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        authenticated = request_log(container)[len(plain):]
        self.assertGreater(len(authenticated), 3, authenticated)
        expected = "auth=present scheme=Bearer len=%d" % len("Bearer " + token)
        kinds = {line.split(" ", 2)[2] for _t, line in authenticated}
        self.assertEqual(kinds, {expected}, sorted(kinds)[:5])
        print("auth header: %d requests without a role, none with a credential; %d with the role, all '%s'"
              % (len(plain), len(authenticated), expected.replace(str(len("Bearer " + token)), "N")))
        done = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
        self.assertNotIn(token, done.stdout + done.stderr)                       # the server prints presence, scheme and length only
        for path in live.runs_dir().rglob("*"):
            if path.is_file():
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)
        folder = live.runs_dir() / "dast" / "nuclei" / "2"
        self.assertNotIn(token, (folder / "invocation.json").read_text())


    def test_a_spec_with_a_path_parameter_and_a_bearer_requirement_is_sent_with_and_without_a_role(self):
        live = self.live
        with_rate(live, 20, burst=40)
        container = service_container(live, "headers")
        target = live.url("headers", 8080) + "/"
        token = live.env[harness.ROLE_TOKEN_ENV]
        spec = {"openapi": "3.0.3", "info": {"title": "Demo", "version": "1"}, "servers": [{"url": "https://prod.example.test/api"}],
                "security": [{"bearerAuth": []}], "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
                "paths": {"/items/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}},
                                                                   {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}],
                                                  "responses": {"200": {"description": "ok"}}}}}}
        (live.root / "api.json").write_text(json.dumps(spec), encoding="utf-8")
        code, out, err = nuclei(live, "--target", target, "--openapi", "api.json", "--max-minutes", "5")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        plain = request_log(container)
        self.assertGreater(len(plain), 10, plain)                                            # requests were sent, not skipped
        self.assertTrue(all(line.endswith("auth=absent") for _t, line in plain), sorted({l for _t, l in plain})[:5])
        code, out, err = nuclei(live, "--target", target, "--openapi", "api.json", "--max-minutes", "5", "--role", "shopper")
        self.assertEqual((code, out["status"]), (0, "ran"), err[-500:])
        authenticated = request_log(container)[len(plain):]
        self.assertGreater(len(authenticated), 10, authenticated)
        expected = "auth=present scheme=Bearer len=%d" % len("Bearer " + token)
        self.assertEqual({line.split(" ", 2)[2] for _t, line in authenticated}, {expected})
        print("spec with a path parameter and bearer security: %d requests without a role (none authenticated), %d with the role (all '%s')"
              % (len(plain), len(authenticated), expected.replace(str(len("Bearer " + token)), "N")))

    def test_an_openapi_spec_is_sent_to_the_target_whatever_servers_it_names(self):
        live = self.live
        with_rate(live, 20, burst=40)
        container = service_container(live, "headers")
        target = live.url("headers", 8080) + "/"
        spec = {"openapi": "3.0.3", "info": {"title": "Demo", "version": "1"}, "servers": [{"url": "https://prod.example.test/api"}],
                "paths": {"/items": {"servers": [{"url": "https://elsewhere.example.test"}],
                                     "get": {"servers": [{"url": "https://other.example.test"}],
                                             "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                                             "responses": {"200": {"description": "ok"}}}},
                          "/orders": {"post": {"requestBody": {"content": {"application/json": {"schema": {
                              "type": "object", "properties": {"note": {"type": "string"}}}}}},
                                               "responses": {"200": {"description": "ok"}}}}}}
        (live.root / "api.json").write_text(json.dumps(spec), encoding="utf-8")
        code, out, err = nuclei(live, "--target", target, "--openapi", "api.json", "--max-minutes", "5")
        self.assertEqual((code, out["status"], out["input"]), (0, "ran", "openapi"), err[-500:])
        seen = request_log(container)
        methods = {line.split(" ")[1] for _t, line in seen}
        print("openapi to the headers server: %d requests, methods %s" % (len(seen), sorted(methods)))
        self.assertGreater(len(seen), 10)
        self.assertIn("GET", methods)
        self.assertIn("POST", methods)                    # both operations of the spec reached the target, and nothing went elsewhere
        folder = live.runs_dir() / "dast" / "nuclei" / "1"
        self.assertEqual(json.loads((folder / "spec.json").read_text())["servers"], [{"url": target.rstrip("/")}])


class NucleiPace(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("nuclei", "nuclei-templates", "python-slim"):
            harness.need_tool(tool)
        self.live = harness.session(self)

    def measure(self, rps, minutes):
        live = self.live
        with_rate(live, rps, burst=5)
        container = service_container(live, "headers")
        target = live.url("headers", 8080) + "/"
        (live.root / "urls.txt").write_text(target + "?id=1&name=a&q=b\n", encoding="utf-8")
        before = len(request_log(container))
        started = time.monotonic()
        code, out, err = nuclei(live, "--target", target, "--urls", "urls.txt", "--max-minutes", str(minutes))
        seconds = time.monotonic() - started
        rows = request_log(container)[before:]
        return code, out, err, rows, seconds

    def check(self, rps, rows):
        stamps = [t for t, _l in rows]
        self.assertGreater(len(stamps), 10, "the scan sent too little to say anything about its pace")
        span = max(stamps) - min(stamps)
        per_second = {}
        for t in stamps:
            per_second[int(t)] = per_second.get(int(t), 0) + 1
        busiest = max(per_second.values())
        # a window limiter lets a window's requests through at once and then waits for the next one; a window of one request every
        # 1/rps seconds (rps < 1) or `rps` requests a second keeps the average at the scope's rate
        average = (len(stamps) - 1) / span if span else float("inf")
        print("pace: scope %s a second: %d requests in %.1f s (average %.2f a second, busiest clock second %d)"
              % (rps, len(stamps), span, average, busiest))
        self.assertLessEqual(average, rps * 1.15 + 0.05)
        self.assertLessEqual(busiest, max(1, int(rps)) * 2)
        return average

    def test_half_a_request_a_second_is_kept(self):
        code, out, err, rows, seconds = self.measure(0.5, 1)
        self.assertEqual((out["status"], out["exit"]), ("timeout", 124), out)      # the budget ends the run: far more requests than a minute allows
        self.assertIn('"status":"failed"', (self.live.runs_dir() / "ledger.jsonl").read_text())          # and the ledger knows it as failed
        self.assertEqual(sandbox.tool_containers(self.live.root, self.live.run_id), [])
        self.check(0.5, rows)
        args = json.loads((self.live.runs_dir() / "dast" / "nuclei" / "1" / "invocation.json").read_text())
        self.assertEqual(args["rate_per_minute"], 30)

    def test_two_requests_a_second_are_kept(self):
        code, out, err, rows, seconds = self.measure(2, 1)
        self.assertEqual((out["status"], out["exit"]), ("timeout", 124), out)
        self.assertEqual(sandbox.tool_containers(self.live.root, self.live.run_id), [])
        self.check(2, rows)


if __name__ == "__main__":
    unittest.main()
