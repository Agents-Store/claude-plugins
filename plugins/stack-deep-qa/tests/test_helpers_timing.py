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


class Blips(unittest.TestCase):
    """S5c: a short timing is the best of three, so a scheduling blip of milliseconds on one repetition cannot turn a ratio of 2.0 into 2.7."""

    def run_with(self, costs_small, costs_large, floor=0.005, small=1 << 13):
        clock = FakeClock()
        calls = {small: list(costs_small), 2 * small: list(costs_large)}

        def run(size):
            queue = calls[size]
            clock.now += queue.pop(0) if len(queue) > 1 else queue[0]            # the scripted timings first, then the last one for ever

        with mock.patch.object(helpers, "SLOW", False):
            assert_linear(self, lambda size: {"case": size}, run, small, 1.0, floor=floor, clock=clock)

    def test_one_inflated_timing_of_three_does_not_fail_a_linear_reader(self):            # the gate's numbers: 0.011 s at 8 KiB, 0.029 s once at 16 KiB, 0.022 s otherwise
        self.run_with([0.011], [0.029, 0.022])

    def test_a_lucky_low_timing_of_the_smaller_size_is_corrected_by_the_retry(self):
        self.run_with([0.004, 0.011], [0.022])

    def test_a_reader_that_is_slow_on_every_repetition_still_fails(self):                 # the best of three of a quadratic reader is still four times the smaller one
        with self.assertRaises(AssertionError):
            self.run_with([0.011], [0.044, 0.046, 0.045], floor=0.005)

    def test_a_run_of_inflated_timings_longer_than_five_turns_does_not_fail_a_linear_reader(self):     # guard lane A2: a machine under a load of 100 spoiled five stretches in a row
        self.run_with([0.011], [0.05] * 8 + [0.022])

    def test_a_quadratic_reader_still_fails_after_nine_turns(self):
        with self.assertRaises(AssertionError):
            self.run_with([0.011], [0.044, 0.046, 0.045] * 10, floor=0.005)

    def test_a_long_timing_is_taken_once(self):
        taken = []
        clock = FakeClock()

        def run():
            taken.append(1)
            clock.now += 0.5

        self.assertEqual(helpers.best_quick_time(run, clock), 0.5)
        self.assertEqual(len(taken), 1)
        run_short = lambda: setattr(clock, "now", clock.now + 0.01)                    # noqa: E731
        taken.clear()
        self.assertAlmostEqual(helpers.best_quick_time(lambda: (taken.append(1), run_short())[1], clock), 0.01)
        self.assertEqual(len(taken), 3)


    def test_the_sizes_are_timed_alternately_with_the_collector_off(self):                # S5c: both sizes see the same weather, and a collection cannot land on the larger one by chance
        import gc
        order, states = [], []
        clock = FakeClock()

        def at(name):
            def run():
                order.append(name)
                states.append(gc.isenabled())
                clock.now += 0.01
            return run

        helpers.best_paired_times(at("small"), at("large"), clock, 3)
        self.assertEqual(order, ["small", "large"] * 3)
        self.assertEqual(states, [False] * 6)
        self.assertTrue(gc.isenabled())
        order.clear()
        helpers.best_paired_times(at("small"), at("large"), clock, 3, settled=(2.3, 0.0))      # fix round 1: a long timing is no reason to stop after one pair; the settled ratio is checked from the second turn
        self.assertEqual(order, ["small", "large"] * 2)


class Settled(unittest.TestCase):
    """S5d: a pair of timings whose ratio is already settled (2.3 of the allowed 2.6) is the answer; the repetitions exist to rescue a blip, and a linear reader has none to rescue."""

    def run_with(self, costs_small, costs_large, floor=0.005, small=1 << 13):
        clock = FakeClock()
        calls = {small: list(costs_small), 2 * small: list(costs_large)}
        taken = []

        def run(size):
            taken.append(size)
            queue = calls[size]
            clock.now += queue.pop(0) if len(queue) > 1 else queue[0]

        with mock.patch.object(helpers, "SLOW", False):
            assert_linear(self, lambda size: {"case": size}, run, small, 1.0, floor=floor, clock=clock)
        return [size for size in taken if size >= small]                                  # the warm-up reads a tiny input first: it is not a timing

    def test_a_linear_reader_is_timed_twice_at_each_size_and_warmed_once(self):                    # never settled on one pair
        self.assertEqual(self.run_with([0.011], [0.022]), [1 << 13, 1 << 14] * 2)

    def test_a_reader_whose_first_pair_is_not_settled_is_repeated_as_before(self):               # 2.64 is over 2.3: the second pair is 2.0, and the least of two is 0.011 and 0.022
        self.assertEqual(self.run_with([0.011], [0.029, 0.022]), [1 << 13, 1 << 14] * 2)

    def test_a_quadratic_reader_is_not_settled_and_fails(self):                                 # 4.0 against 2.3, on every repetition
        with self.assertRaises(AssertionError):
            self.run_with([0.011], [0.044])

    def test_a_quadratic_reader_with_one_inflated_small_timing_is_still_repeated_and_fails(self):   # 0.018 against 0.044 is 2.4: not settled; the next small timing is 0.011
        with self.assertRaises(AssertionError):
            self.run_with([0.018, 0.011], [0.044])

    def test_the_settled_ratio_is_a_share_of_the_allowed_one(self):
        taken = []
        clock = FakeClock()

        def at(name, cost):
            def run():
                taken.append(name)
                clock.now += cost
            return run

        helpers.best_paired_times(at("small", 0.010), at("large", 0.0228), clock, 3, settled=(2.6 * helpers.SETTLED, 0.0))      # 2.28: settled, on the second pair
        self.assertEqual(taken, ["small", "large"] * 2)
        taken.clear()
        helpers.best_paired_times(at("small", 0.010), at("large", 0.0235), clock, 3, settled=(2.6 * helpers.SETTLED, 0.0))      # 2.35: repeated
        self.assertEqual(taken, ["small", "large"] * 3)

    def test_the_floor_counts_for_a_smaller_timing(self):                                       # 0.002 s at the small size counts as the floor 0.005: 0.011 is 2.2 times that
        clock = FakeClock()
        taken = []

        def at(name, cost):
            def run():
                taken.append(name)
                clock.now += cost
            return run

        helpers.best_paired_times(at("small", 0.002), at("large", 0.011), clock, 3, settled=(2.3, 0.005))
        self.assertEqual(taken, ["small", "large"] * 2)


class OnePairProofs(unittest.TestCase):
    """Fix round 1: a quadratic reader must not pass `assert_linear` on one cold or noisy pair. The subjects are costs on a fake clock; each test says what the old rule did with it."""

    def run_subject(self, cost, small=1 << 14, floor=0.02):
        clock = FakeClock()
        calls = []

        def run(size):
            calls.append(size)
            clock.now += cost(size, len(calls))

        with mock.patch.object(helpers, "SLOW", False):
            assert_linear(self, lambda size: {"case": size}, run, small, 1.0, floor=floor, clock=clock)
        return calls

    def test_a_cold_start_quadratic_reader_fails(self):                  # the first call of the process pays 0.05 s (a compile); the old rule took 0.07 s and 0.08 s as the answer: 1.1
        def cost(size, call):
            return (0.05 if call == 1 else 0.0) + 0.02 * (size / (1 << 14)) ** 2
        with self.assertRaises(AssertionError):
            self.run_subject(cost)

    def test_the_cold_start_of_a_linear_reader_is_not_its_time(self):      # the same 0.05 s on a linear reader: the warm-up takes it and the ratio is 2.0
        def cost(size, call):
            return (0.05 if call == 1 else 0.0) + 0.03 * (size / (1 << 14))
        self.run_subject(cost)

    def test_a_borderline_reader_with_a_linear_part_fails_on_a_noisy_first_pair(self):    # 0.02 s linear and 0.02 s quadratic at 16 KiB: 0.04 s and 0.12 s, a true ratio of 3.0; the first small timing is 1.35 times
        seen = {"small": 0}

        def cost(size, call):
            x = size / (1 << 14)
            took = 0.02 * x + 0.02 * x * x
            if size == 1 << 14 and seen["small"] == 0 and call > 1:
                seen["small"] = 1
                took *= 1.35                                           # one pair at 0.054 s and 0.12 s is 2.2: the old rule settled on it
            return took
        with self.assertRaises(AssertionError):
            self.run_subject(cost)

    def test_a_linear_reader_passes_with_a_noisy_first_pair(self):
        seen = {"small": 0}

        def cost(size, call):
            took = 0.03 * size / (1 << 14)
            if size == 1 << 14 and seen["small"] == 0 and call > 1:
                seen["small"] = 1
                took *= 1.35
            return took
        self.run_subject(cost)

    def test_a_linear_reader_is_timed_twice_at_each_size(self):
        calls = self.run_subject(lambda size, call: 0.03 * size / (1 << 14))
        self.assertEqual([c for c in calls if c >= 1 << 14], [1 << 14, 1 << 15] * 2)


class CpuUnder(unittest.TestCase):
    """S5d: an absolute bound on CPU time is the least of up to three runs."""

    def run_costs(self, costs, bound=5.0):
        clock = FakeClock()
        queue = list(costs)
        taken = []

        def run():
            taken.append(1)
            clock.now += queue.pop(0) if len(queue) > 1 else queue[0]

        helpers.assert_cpu_under(self, bound, run, clock=clock)
        return len(taken)

    def test_a_run_under_the_bound_is_taken_once(self):
        self.assertEqual(self.run_costs([4.0]), 1)

    def test_a_blip_over_the_bound_is_rescued_by_a_repeat(self):                               # 5.86 s once at load 20, 4.2 s otherwise
        self.assertEqual(self.run_costs([5.86, 4.2]), 2)

    def test_a_reader_that_is_over_the_bound_every_time_fails_after_three_runs(self):
        with self.assertRaises(AssertionError):
            self.run_costs([5.86])

    def test_a_quadratic_reader_at_a_million_characters_fails(self):                           # sixteen times the budget of the hook's limit
        with self.assertRaises(AssertionError):
            self.run_costs([80.0])


class LeastOf(unittest.TestCase):
    """S5d: an in-process decision whose answer a test reads too is run again while it is over its wall-clock bound; the answer of the quickest run comes back with its time."""

    def run_costs(self, costs, bound=5.0):
        clock = FakeClock()
        queue = list(costs)
        taken = []

        def run():
            taken.append(1)
            clock.now += queue.pop(0) if len(queue) > 1 else queue[0]
            return "answer %d" % len(taken)

        got, took = helpers.least_of(run, bound, clock=clock)
        return got, took, len(taken)

    def test_a_run_under_the_bound_is_taken_once(self):
        self.assertEqual(self.run_costs([1.0]), ("answer 1", 1.0, 1))

    def test_a_blip_is_rescued_and_the_answer_is_the_quickest_runs(self):
        self.assertEqual(self.run_costs([6.5, 2.0]), ("answer 2", 2.0, 2))

    def test_a_reader_over_the_bound_every_time_is_still_over_after_three_runs(self):
        got, took, runs = self.run_costs([6.5, 6.0, 7.0])
        self.assertEqual((got, took, runs), ("answer 2", 6.0, 3))
        self.assertGreaterEqual(took, 5.0)


class SameDecisions(unittest.TestCase):
    """Fix round 1: the reruns of `least_of` (and of the hook runners) say the same thing; the quickest run's answer is not a way to hide a decision that changes."""

    def run_answers(self, answers_and_costs, same_below=4.5, bound=2.0):
        clock = FakeClock()
        queue = list(answers_and_costs)

        def run():
            answer, cost = queue.pop(0) if len(queue) > 1 else queue[0]
            clock.now += cost
            return answer

        return helpers.least_of(run, bound, clock=clock, same_below=same_below)

    def test_equal_answers_across_the_reruns_pass(self):
        self.assertEqual(self.run_answers([("ask", 3.0), ("ask", 1.0)]), ("ask", 1.0))

    def test_an_answer_that_changes_between_reruns_fails(self):                            # the slow run said ask, the quick one said nothing: neither is a decision of the reader
        with self.assertRaises(AssertionError):
            self.run_answers([("ask", 3.0), (None, 1.0)])

    def test_a_run_at_the_hooks_own_deadline_is_not_compared(self):
        self.assertEqual(self.run_answers([("ask", 5.2), (None, 1.0)]), (None, 1.0))

    def test_without_a_limit_nothing_is_compared(self):
        self.assertEqual(self.run_answers([("ask", 3.0), (None, 1.0)], same_below=None), (None, 1.0))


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
