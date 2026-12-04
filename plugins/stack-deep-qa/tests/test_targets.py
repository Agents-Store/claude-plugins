from __future__ import annotations

from helpers import *  # noqa: F401,F403
import cmdline
import execute
import qa_guard
import scope
import targets


class Split(unittest.TestCase):
    def test_moved_names_are_re_exported(self):
        for name in ("CLASSES", "ENVS", "KINDS", "LEVELS", "Rate", "Ownership", "Target", "TargetError",
                     "DEFAULT_RATE"):
            self.assertIs(getattr(scope, name), getattr(targets, name), name)
        self.assertIs(scope._parse_target, targets.parse_target)
        self.assertIs(scope._parse_rate, targets.parse_rate)
        self.assertIs(qa_guard._candidates, cmdline.candidates)
        self.assertIs(qa_guard.redact_argv, cmdline.redact_argv)
        self.assertIs(qa_guard._execute, execute.execute)

    def test_rate_values_are_bounded(self):                                     # triage 147
        problems: list = []
        self.assertEqual(targets.parse_rate({"rps": 1000, "burst": 10000}, problems), targets.Rate(1000.0, 10000))
        self.assertEqual(problems, [])
        for bad in ({"rps": 1000.5, "burst": 1}, {"rps": 1, "burst": 10001}, {"rps": 0, "burst": 1},
                    {"rps": "1e400", "burst": 1}, {"rps": float("inf"), "burst": 1},
                    {"rps": float("nan"), "burst": 1}):
            problems = []
            self.assertEqual(targets.parse_rate(bad, problems), targets.DEFAULT_RATE, repr(bad))
            self.assertTrue(problems, repr(bad))

    def test_the_bounds_are_named_in_the_problem(self):
        problems: list = []
        targets.parse_rate({"rps": 1000.5, "burst": 1}, problems)
        targets.parse_rate({"rps": 1, "burst": 10001}, problems)
        self.assertEqual(problems, ["rate.rps must be at most 1000", "rate.burst must be at most 10000"])
