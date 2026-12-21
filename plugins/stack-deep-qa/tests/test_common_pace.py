"""`common.Pace`, `common.pace_for` and `common.guarded`: the pace a scope sets and the one guard command line."""
from __future__ import annotations

import contextlib
import io
import json
import os
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_cmd
import common
import nuclei_cmd
import provision
import zap_cmd

RUN = "20261209-101500-abcd"
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: fast
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 5, burst: 10}
  - id: slow
    kind: host
    match: slow.example.test
    env: staging
    classes: [observe, mutate, active-scan]
    rate: {rps: 0.7, burst: 2}
  - id: bare
    kind: host
    match: bare.example.test
    env: staging
    classes: [observe, mutate, active-scan]
roles: []
"""


def scope_of(test):
    import qa_guard
    root = make_project(test, {".deep-qa/scope.yml": SCOPE})
    return root, qa_guard.need_scope(root)


class PaceFor(unittest.TestCase):
    def test_a_target_rate_is_requests_per_second_and_per_minute(self):
        _root, scope = scope_of(self)
        rate = common.pace_for(scope, "http://shop.example.test/")
        self.assertEqual((rate.rps, rate.per_minute, rate.delay_ms), (5, 300, 200))

    def test_a_fractional_scope_rate_never_rounds_up_to_a_faster_one(self):
        _root, scope = scope_of(self)
        rate = common.pace_for(scope, "http://slow.example.test/")
        self.assertEqual(rate.per_minute, 42)                  # int(0.7 * 60), as api_cmd always paced it
        self.assertEqual(rate.delay_ms, 1429)                  # ceil(60000 / 42)
        self.assertEqual(rate.rps, 1)                          # whole requests per second: at least 1, for tools that take no less
        self.assertLessEqual(rate.per_minute, 0.7 * 60)

    def test_a_target_with_no_rate_gets_the_guards_default_and_an_unknown_one_too(self):
        _root, scope = scope_of(self)
        self.assertEqual(common.pace_for(scope, "http://bare.example.test/").per_minute, 120)
        self.assertEqual(common.pace_for(scope, "http://elsewhere.example.test/").per_minute, 120)

    def test_the_slowest_covering_target_sets_the_pace(self):
        import qa_guard
        text = SCOPE.replace("match: bare.example.test", "match: shop.example.test")
        root = make_project(self, {".deep-qa/scope.yml": text})
        scope = qa_guard.need_scope(root)
        self.assertEqual(common.pace_for(scope, "http://shop.example.test/").per_minute, 120)

    def test_a_rate_built_by_hand_has_whole_seconds(self):
        rate = common.Pace(3)
        self.assertEqual((rate.rps, rate.per_minute, rate.delay_ms), (3, 180, 334))
        with self.assertRaises(ValueError):
            common.Pace(0)
        with self.assertRaises(ValueError):
            common.Pace(True)


class WrapperPace(unittest.TestCase):
    """Plan 6, T8 (R2): a wrapper's own pace flag is derived from the scope's rate through `common.pace_for`, so the number in its
    command line is the number of the guard's bucket for the same target (`qa_guard.cmd_run` takes `rate.rps` of the decided target)."""

    RUN = "20261209-101500-abcd"
    PORT = 49153
    BASE = "http://127.0.0.1:%d" % PORT

    def scope_text(self, rate):
        return """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan]
%sroles: []
""" % (("    rate: {rps: %s, burst: 10}\n" % rate) if rate is not None else "")

    def project(self, rate):
        root = make_project(self, {".deep-qa/scope.yml": self.scope_text(rate), "openapi.json": json.dumps({"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {}}), "urls.txt": self.BASE + "/\n"})
        run_dir = root / ".deep-qa/runs" / self.RUN
        run_dir.mkdir(parents=True)
        (run_dir / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "project": "qa-" + self.RUN, "compose_files": ["compose.yaml"],
                                                      "seeds": [], "services": {"web": {"3000": self.PORT}}}))
        return root

    def dry(self, module, root, *args):
        out, err = io.StringIO(), io.StringIO()
        templates = make_project(self, {"nuclei-templates-10.5.4/dast/x.yaml": "id: demo\n"}) / "nuclei-templates-10.5.4"
        with mock.patch.object(module, "RUNNER", lambda argv, **kw: (0, "", "")), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), mock.patch.object(provision, "release_path", lambda *a, **k: templates):
            rc = module.main(["--root", str(root), *args, "--dry-run"])
        self.assertEqual(rc, 0, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue())

    @staticmethod
    def after(argv, word):
        return argv[argv.index(word) + 1]

    def bucket_per_minute(self, root):
        """What the guard's bucket allows for the target: the rate of the scope target that decides it, as `qa_guard.cmd_run` reads it."""
        import qa_guard
        from scope import match_targets
        scope = qa_guard.need_scope(root)
        return int(match_targets(scope, self.BASE + "/")[0].rate.rps * 60)

    def test_each_wrapper_pace_flag_matches_the_guard_rule_for_the_same_target(self):
        for rate, per_minute in ((None, 120), (5, 300), (10, 600)):
            with self.subTest(rate=rate):
                root = self.project(rate)
                self.assertEqual(self.bucket_per_minute(root), per_minute)               # the guard: 2 a second by default, else the scope's own
                zap = self.dry(zap_cmd, root, "zap", "--run", self.RUN, "--target", self.BASE + "/")
                cap = next(w for w in zap if w.startswith("network.ratelimit.rules.rule(0).reqsPerSec="))
                self.assertEqual(int(cap.split("=")[1]) * 60, per_minute)                  # ZAP's per-host cap, in whole requests a second
                pace = common.pace_for(__import__("qa_guard").need_scope(root), self.BASE + "/")
                plan = zap_cmd.plan_yaml([self.BASE + "/"], mode="full", openapi=None, graphql=None, rate=pace, auth=False, proxy=None)
                active = [j for j in __import__("scope_yaml").loads(plan)["jobs"] if j["type"] == "activeScan"][0]["parameters"]
                self.assertEqual(active["threadPerHost"] * 60000 // active["delayInMs"], per_minute)      # and the threads and the delay say the same
                nuclei = self.dry(nuclei_cmd, root, "nuclei", "--run", self.RUN, "--target", self.BASE + "/", "--openapi", "openapi.json")
                self.assertEqual(int(self.after(nuclei, "-rl")) * 60, per_minute)
                self.assertNotIn("-rld", nuclei)                                          # a whole request rate needs no window
                sche = self.dry(api_cmd, root, "schemathesis", "--run", self.RUN, "--service", "web", "--port", "3000", "--spec", "openapi.json")
                self.assertEqual(self.after(sche, "--rate-limit"), "%d/m" % per_minute)

    def test_the_pace_is_the_scope_target_rate_with_nothing_added(self):
        for rate in (1, 2, 5, 10):
            pace = common.pace_for(__import__("qa_guard").need_scope(self.project(rate)), self.BASE + "/")
            self.assertEqual((pace.rps, pace.per_minute), (rate, rate * 60))


class Guarded(unittest.TestCase):
    def test_the_guard_command_names_the_class_the_surface_and_a_timeout_under_the_runners(self):
        argv = common.guarded(Path("/tmp/p"), "http://shop.example.test/", "active-scan", RUN, "security", 3600.0,
                              ["docker", "run", "x"])
        self.assertEqual(argv[3:], ["--root", "/tmp/p", "run", "--target", "http://shop.example.test/", "--class",
                                    "active-scan", "--run", RUN, "--surface", "security", "--timeout", "3570", "--",
                                    "docker", "run", "x"])
        self.assertTrue(argv[2].endswith("qa_guard.py"))

    def test_a_short_timeout_is_still_at_least_one_second(self):
        argv = common.guarded(Path("/tmp/p"), "http://a.example.test/", "observe", RUN, "api", 10.0, ["x"])
        self.assertEqual(argv[argv.index("--timeout") + 1], "1")


if __name__ == "__main__":
    unittest.main()
