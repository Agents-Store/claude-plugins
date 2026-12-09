"""`common.Pace`, `common.pace_for` and `common.guarded`: the pace a scope sets and the one guard command line."""
from __future__ import annotations

from helpers import *  # noqa: F401,F403
import common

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
