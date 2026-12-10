"""LEDGER:233, 255, 264, 272, 304, 480: Schemathesis, CATS, Hurl and mitmproxy2swagger as api_cmd.py runs them, on Juice Shop."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import api_cmd  # noqa: E402
import provision  # noqa: E402

LIVE = harness.FIXTURES / "live"
API = harness.APIQA


def api(live, *args, timeout=1800.0):
    """`api_cmd.py ARGS` in the live project; the exit code, the JSON line it printed (if any) and stderr."""
    done = live.script(API / "api_cmd.py", *args, timeout=timeout)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


def candidates(live, tool, folder):
    done = live.script(API / "api_results.py", "candidates", "--run", live.run_id, "--tool", tool, "--dir", str(folder))
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout.splitlines()[-1])
    with open(out["out"]) as handle:
        return json.loads(handle.read()), out


class ApiLive(unittest.TestCase):
    def setUp(self):
        for tool in ("schemathesis", "hurl", "debian-slim", "cats"):
            harness.need_tool(tool)
        self.live = harness.session(self)
        shutil.copyfile(str(LIVE / "openapi.yaml"), str(self.live.root / "openapi.yaml"))
        for name in ("catalogue.hurl", "runtime-error.hurl"):
            shutil.copyfile(str(LIVE / "hurl" / name), str(self.live.root / name))
        self.token = self.live.env[harness.ROLE_TOKEN_ENV]
        self.base = self.live.url("shop", 3000)

    def no_token_anywhere(self, folder):
        for path in folder.rglob("*"):
            if path.is_file() and path.name != "invocation.json":
                self.assertNotIn(self.token, path.read_text(errors="replace"), path.name)

    def test_schemathesis_cats_hurl_against_juice_shop(self):
        live = self.live
        # ---- Schemathesis 4.34.4: every flag api_cmd passes, read-only root, --workdir /out
        code, out, err = api(live, "schemathesis", "--run", live.run_id, "--service", "shop", "--port", "3000",
                             "--spec", "openapi.yaml", "--phases", "examples,fuzzing", "--max-examples", "3",
                             "--operation", "POST /rest/user/login", "--operation", "GET /rest/products/search",
                             "--role", "shopper", "--seed", "7")
        self.assertEqual((code, out["exit"]), (0, 1), err)                     # exit 1: the tool found failures
        folder = live.runs_dir() / "api" / "schemathesis" / "1"
        names = sorted(p.name for p in folder.iterdir())
        for prefix in ("ndjson-", "json-", "junit-"):
            self.assertTrue(any(n.startswith(prefix) for n in names), names)
        self.assertIn("invocation.json", names)
        log = (folder / "run.log").read_text()
        self.assertIn("2 selected / 4 total", log)                            # --include-name, a hidden option, works at the pin
        self.assertIn("Loaded specification from /spec/openapi.yaml", log)
        self.no_token_anywhere(folder)                                         # the NDJSON sanitises the header
        big = next(folder.glob("ndjson-*.ndjson"))
        self.assertGreater(big.stat().st_size, 1024 * 1024)                    # the line of a failed scenario holds every case
        found, _ = candidates(live, "schemathesis", folder)
        oracles = {(c["oracle"], c["route"]) for c in found["candidates"]}
        self.assertIn(("http-5xx", "GET /rest/products/search"), oracles, log[-1500:])      # the search breaks on a long input
        self.assertIn(("negative-data-accepted", "GET /rest/products/search"), oracles, log[-1500:])
        for c in found["candidates"]:
            self.assertEqual(c["invocation"]["service"], "shop")
        # peers with a Web Fuzzing Commons file, through the config file
        code, out, err = api(live, "schemathesis", "--run", live.run_id, "--service", "shop", "--port", "3000",
                             "--spec", "openapi.yaml", "--phases", "examples,fuzzing,stateful", "--max-examples", "2",
                             "--peers", "shopper,neighbour", "--checks", "object_level_authorization,not_a_server_error",
                             "--operation", "GET /api/Products")
        self.assertEqual((code, out["exit"]), (0, 0), err)
        self.assertIn("Configuration:", (live.runs_dir() / "api" / "schemathesis" / "2" / "run.log").read_text())
        # a small run is the fixture: one operation that breaks on an odd body, a few cases (the tool itself sanitises headers)
        code, out, err = api(live, "schemathesis", "--run", live.run_id, "--service", "shop", "--port", "3000",
                             "--spec", "openapi.yaml", "--phases", "fuzzing", "--max-examples", "5", "--seed", "7",
                             "--operation", "POST /rest/user/login")
        self.assertEqual((code, out["exit"]), (0, 1), err)
        small = live.runs_dir() / "api" / "schemathesis" / "3"
        self.no_token_anywhere(small)
        self.assertLess(next(small.glob("ndjson-*.ndjson")).stat().st_size, 200 * 1024)
        harness.record("schemathesis", "events.ndjson", next(small.glob("ndjson-*.ndjson")).read_text())
        # ---- CATS 15.6.0 in debian-slim: the native binary, --no-checkUpdate, a role header from the environment
        code, out, err = api(live, "cats", "--run", live.run_id, "--service", "shop", "--port", "3000",
                             "--spec", "openapi.yaml", "--paths", "/api/Products,/rest/admin/application-version",
                             "--role", "shopper")
        self.assertEqual((code, out["exit"]), (0, 1), err)
        cats = live.runs_dir() / "api" / "cats" / "1"
        tests = sorted(cats.glob("Test*.json"), key=lambda p: int(re.sub(r"\D", "", p.stem)))
        self.assertGreater(len(tests), 40)
        self.assertTrue((cats / "junit.xml").is_file() and (cats / "cats-summary-report.json").is_file())
        self.assertIn("CATS finished", (cats / "run.log").read_text())
        self.assertTrue((cats / "invocation.json").is_file(), "CATS empties its report folder: the invocation must survive")
        found, summary = candidates(live, "cats", cats)
        self.assertGreater(len(found["candidates"]), 0)
        self.assertTrue(all(c["invocation"].get("service") == "shop" for c in found["candidates"]), found["candidates"][0])
        by_result = {}
        for path in tests:
            by_result.setdefault(json.loads(path.read_text())["result"], []).append(path)
        for result, listed in sorted(by_result.items()):
            harness.record("cats", "Test%s.json" % ("Error" if result == "error" else result.capitalize()), listed[0].read_text())
        # ---- Hurl 8.1.0: one assertion fails, one file cannot even start
        code, out, err = api(live, "hurl", "--run", live.run_id, "--target", self.base, "--file", "catalogue.hurl",
                             "--file", "runtime-error.hurl", "--role", "shopper")
        self.assertEqual((code, out["exit"]), (0, 3), err)                     # Hurl: 3 is a failed assertion or a runtime error
        hurl = live.runs_dir() / "api" / "hurl" / "1"
        self.no_token_anywhere(hurl)
        harness.record("hurl", "report.json", (hurl / "report.json").read_text())
        found, _ = candidates(live, "hurl", hurl)
        self.assertEqual([(c["oracle"], c["signature"]) for c in found["candidates"]], [("hurl-assert", "catalogue.hurl:15")])
        self.assertFalse(any("runtime-error" in c["signature"] for c in found["candidates"]))
        # ---- docker's own exit 125 (an engine error) arrives as 123, so it is never read as a refusal of the guard
        subprocess.run(["docker", "stop", "qa-%s-fwd" % live.run_id], capture_output=True, timeout=60)
        code, out, err = api(live, "hurl", "--run", live.run_id, "--target", self.base, "--file", "catalogue.hurl")
        self.assertEqual((code, out["exit"]), (0, 123), err)
        self.assertIn("No such container", err)
        self.assertIn("exited with 123", err)                                 # the message names the cause and carries Docker's text

    def test_hurl_option_allow_list_matches_the_binary(self):                  # LEDGER:480
        live = self.live
        lock = provision.load_lock()
        # hurlfmt parses a file without running it and, for an unknown option, lists every valid name
        (live.root / "probe.hurl").write_text("GET http://shop.example.test/\n[Options]\nno-such-option: 1\nHTTP 200\n")
        argv = provision.docker_argv("hurl", ["--out", "json", "/in/probe.hurl"], lock=lock, entrypoint="hurlfmt",
                                     mounts=[provision.Mount(live.root / "probe.hurl", "/in/probe.hurl", "ro")],
                                     labels={provision.RUN_LABEL: live.run_id})
        code, out, err = provision.run_command(argv, timeout=120.0)
        listed = re.search(r"Valid values are ([a-z0-9., -]+)", out + err)
        self.assertIsNotNone(listed, out + err)
        names = {n.strip() for n in listed.group(1).split(",") if n.strip()}
        self.assertEqual(names, set(api_cmd.HURL_ALL_OPTIONS))
        self.assertEqual(len(names), 48)
        self.assertEqual(set(api_cmd.HURL_ALLOWED_OPTIONS) | set(api_cmd.HURL_REFUSED_OPTIONS), names)


if __name__ == "__main__":
    unittest.main()
