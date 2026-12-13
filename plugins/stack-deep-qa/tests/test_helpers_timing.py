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


if __name__ == "__main__":
    unittest.main()
