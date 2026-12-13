from __future__ import annotations

import time
import unittest
from unittest import mock

import helpers
from helpers import assert_linear


class FakeClock:
    """A clock that a `run` advances by hand, so no real time is measured."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class AssertLinear(unittest.TestCase):
    """Final fix wave B7: the default run asserts the ratio and a generous cap; the absolute bound is kept for `DEEP_QA_SLOW=1`."""

    def run_case(self, per_item: float, small: int = 100, bound: float = 1.0, exponent: float = 1.0) -> None:
        clock = FakeClock()

        def cases(size):
            return {"case": size}

        def run(size):
            clock.now += per_item * (size / small) ** exponent * 1.0

        assert_linear(self, cases, run, small, bound, clock=clock)

    def test_a_linear_case_that_is_slow_in_absolute_terms_passes_the_default_run(self):          # a loaded machine: 5 s where the bound says 1 s
        with mock.patch.object(helpers, "SLOW", False):
            self.run_case(per_item=5.0)

    def test_the_same_case_fails_the_full_run_by_its_absolute_bound(self):
        with mock.patch.object(helpers, "SLOW", True):
            with self.assertRaises(AssertionError):
                self.run_case(per_item=5.0)

    def test_a_quadratic_case_fails_the_default_run_by_its_ratio(self):
        with mock.patch.object(helpers, "SLOW", False):
            with self.assertRaises(AssertionError):
                self.run_case(per_item=0.1, exponent=2.0)

    def test_a_case_over_the_generous_cap_still_fails_the_default_run(self):
        with mock.patch.object(helpers, "SLOW", False):
            with self.assertRaises(AssertionError):
                self.run_case(per_item=500.0)


class DefaultSize(unittest.TestCase):
    """S5: the default run times its readers at `LINEAR_SMALL` and twice that, with the floor `LINEAR_FLOOR`; this is the proof that a reader of the size the hook must never reach can
    still fail there (a reader that takes `HOOK_BUDGET_S` seconds at `HOOK_LIMIT_BYTES` and grows with the square of the size)."""

    def run_reader(self, exponent: float, small: int = helpers.LINEAR_SMALL, floor: float = helpers.LINEAR_FLOOR) -> None:
        clock = FakeClock()
        cost_at_small = helpers.HOOK_BUDGET_S * (small / helpers.HOOK_LIMIT_BYTES) ** exponent          # a linear reader takes the same budget per 256 KiB; a quadratic one the square of it

        def run(size):
            clock.now += cost_at_small * (size / small) ** exponent

        with mock.patch.object(helpers, "SLOW", False):
            assert_linear(self, lambda size: {"case": size}, run, small, 1.0, floor=floor, clock=clock)

    def test_a_quadratic_reader_at_the_hooks_limit_fails_at_the_default_size(self):
        with self.assertRaises(AssertionError):
            self.run_reader(2.0)

    def test_a_linear_reader_at_the_hooks_limit_passes_at_the_default_size(self):
        self.run_reader(1.0)

    def test_the_default_size_and_floor_are_the_pair_that_sees_it(self):
        self.assertTrue(helpers.floor_sees_a_quadratic_reader(helpers.LINEAR_SMALL, helpers.LINEAR_FLOOR))
        self.assertTrue(helpers.floor_sees_a_quadratic_reader(1 << 13, 0.005))                # the smallest pair a test uses
        self.assertFalse(helpers.floor_sees_a_quadratic_reader(1 << 14, 0.04))                 # lowering the size and keeping the old floor hides it, and the helper says so
        self.assertFalse(helpers.floor_sees_a_quadratic_reader(1 << 13, 0.01))

    def test_a_floor_that_hides_a_quadratic_reader_lets_it_pass(self):                          # the same reader, the old floor: the case this guards against
        self.run_reader(2.0, floor=0.5)


class RunMain(unittest.TestCase):
    """S5: `run_main` is the script's own `main` with the streams, the exit code, the working directory and the environment of the real script."""

    def setUp(self):
        import flows
        self.flows = flows
        self.root = helpers.make_project(self, {})
        (self.root / ".deep-qa/runs/20261204-101500-abcd").mkdir(parents=True)

    def test_it_answers_as_the_real_script_does(self):
        args = ("--root", str(self.root), "list", "--run", "20261204-101500-abcd")
        child = helpers.run_py(helpers.DEEPQA / "flows.py", *args, cwd=self.root)
        here = helpers.run_main(self.flows, *args, cwd=self.root)
        self.assertEqual((here.returncode, here.stdout, here.stderr), (child.returncode, child.stdout, child.stderr))
        bad = ("--root", str(self.root), "list", "--run", "../x")
        self.assertEqual(helpers.run_main(self.flows, *bad, cwd=self.root).returncode, helpers.run_py(helpers.DEEPQA / "flows.py", *bad, cwd=self.root).returncode)

    def test_the_working_directory_the_environment_and_the_streams_are_put_back(self):
        import os
        import sys
        before = (os.getcwd(), dict(os.environ), sys.stdout, sys.stderr, sys.stdin)
        helpers.run_main(self.flows, "--root", str(self.root), "list", "--run", "20261204-101500-abcd", cwd=self.root, env={"DEEP_QA_RUN_MAIN_PROBE": "1"}, stdin="x")
        self.assertEqual((os.getcwd(), dict(os.environ), sys.stdout, sys.stderr, sys.stdin), before)

    def test_what_a_started_command_writes_to_the_inherited_streams_is_captured(self):
        import subprocess
        import sys

        class Starts:
            __name__ = "starts"

            @staticmethod
            def main(argv):
                subprocess.run([sys.executable, "-c", "import sys; print('to stdout'); print('to stderr', file=sys.stderr)"], check=True)
                return 3

        done = helpers.run_main(Starts, cwd=self.root)
        self.assertEqual((done.returncode, done.stdout.strip(), done.stderr.strip()), (3, "to stdout", "to stderr"))


if __name__ == "__main__":
    unittest.main()
