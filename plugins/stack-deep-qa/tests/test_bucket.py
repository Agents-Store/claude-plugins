from __future__ import annotations

import email.utils
import json
import subprocess
import sys

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import bucket
import guard
import paths
from bucket import RateLimitTimeout, backoff, parse_flood_wait, parse_retry_after, take

RUN = "20261209-101500-abcd"


class Clock:
    """A fake clock whose sleep advances it and records the waits."""

    def __init__(self, start: float = 0.0):
        self.t = start
        self.waits = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.t += seconds


class StateFolder(unittest.TestCase):
    def test_bucket_state_lives_in_the_guarded_cache(self):                    # LEDGER:405 / README: the buckets are guarded state
        root = make_project(self, {})
        folder = bucket.state_dir(root, RUN)
        self.assertEqual(folder, root / ".deep-qa" / "cache" / "buckets" / RUN)
        self.assertEqual(folder, paths.cache_dir(root) / "buckets" / RUN)
        take(folder, "prod", 2.0, 3)
        self.assertTrue((folder / "prod.json").is_file())
        self.assertFalse((root / ".deep-qa" / "runs").exists())                # nothing under the run folder any more
        # the hook asks before the agent writes there, as it does for the ownership cache
        self.assertTrue(guard.path_is_guarded(str(folder / "prod.json")))
        self.assertTrue(guard.path_is_guarded(str(folder)))
        self.assertTrue(guard.path_is_guarded(str(root / ".deep-qa" / "cache" / "ownership.json")))
        self.assertFalse(guard.path_is_guarded(str(root / ".deep-qa" / "cache" / "notes.txt")))

    def test_a_hostile_run_id_names_no_folder(self):
        root = make_project(self, {})
        for bad in ("", "../x", "20261209-101500-abcd/../..", "20261209-101500-abcd\n", "x", None, 7,
                    "20261209-101500-ABCD", "/etc"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                bucket.state_dir(root, bad)  # type: ignore[arg-type]

    def test_a_redirected_buckets_folder_is_refused_like_the_other_state_folders(self):
        root = make_project(self, {})
        elsewhere = make_project(self, {})
        (root / ".deep-qa" / "cache").mkdir(parents=True)
        (root / ".deep-qa" / "cache" / "buckets").symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(paths.StateDirError):
            paths.check_state_dir(root)


class Bucket(unittest.TestCase):
    def setUp(self):
        self.d = make_project(self, {}) / "cache"
        self.c = Clock()

    def take(self, key="prod", rps=2.0, burst=3, **kw):
        return take(self.d, key, rps, burst, clock=self.c.clock, sleep=self.c.sleep, **kw)

    def test_burst_then_steady_rate(self):
        self.assertEqual([self.take() for _ in range(3)], [0, 0, 0])
        self.assertAlmostEqual(self.take(), 0.5, places=2)
        self.assertAlmostEqual(self.take(), 0.5, places=2)

    def test_idle_time_refills_only_up_to_the_burst(self):
        self.assertEqual([self.take() for _ in range(3)], [0, 0, 0])
        self.c.t += 1000
        self.assertEqual([self.take() for _ in range(3)], [0, 0, 0])
        self.assertAlmostEqual(self.take(), 0.5, places=2)

    def test_keys_have_separate_buckets(self):
        self.assertEqual([self.take("a", burst=1), self.take("b", burst=1)], [0, 0])
        self.assertTrue((self.d / "a.json").is_file())
        self.assertTrue((self.d / "b.json").is_file())

    def test_backoff_blocks_until_retry_after(self):
        until = backoff(self.d, "prod", 30, clock=self.c.clock)
        self.assertEqual(until, 30)
        self.assertGreaterEqual(self.take(), 30)

    def test_backoff_never_shortens_an_existing_block(self):
        backoff(self.d, "prod", 100, clock=self.c.clock)
        self.assertEqual(backoff(self.d, "prod", 10, clock=self.c.clock), 100)
        self.assertEqual(backoff(self.d, "prod", -5, clock=self.c.clock), 100)
        self.assertEqual(backoff(self.d, "prod", 200, clock=self.c.clock), 200)

    def test_negative_backoff_counts_as_zero(self):
        self.assertEqual(backoff(self.d, "prod", -5, clock=self.c.clock), 0)

    def test_wait_longer_than_the_limit_raises(self):
        backoff(self.d, "prod", 3600, clock=self.c.clock)
        with self.assertRaises(RateLimitTimeout):
            self.take()
        self.assertEqual(self.c.waits, [])           # it refused before sleeping

    def test_the_limit_counts_the_whole_wait(self):
        for _ in range(3):
            self.take()
        with self.assertRaises(RateLimitTimeout):
            self.take(max_wait_s=0.1)

    def test_hostile_keys_are_refused(self):
        for key in ["../x", "a/b", "", "UPPER", "prod\n", "-x", "a" * 64, "a.b"]:
            with self.assertRaises(ValueError, msg=repr(key)):
                self.take(key)
            with self.assertRaises(ValueError, msg=repr(key)):
                backoff(self.d, key, 1, clock=self.c.clock)
        self.assertFalse(self.d.exists())

    def test_bad_rate_or_burst_is_refused(self):
        for rps, burst in [(0, 3), (-1.0, 3), (float("nan"), 3), (float("inf"), 3), (2.0, 0), (2.0, -1)]:
            with self.assertRaises(ValueError, msg=(rps, burst)):
                self.take(rps=rps, burst=burst)

    def test_unusable_state_restarts_at_zero_tokens_and_is_overwritten(self):
        self.d.mkdir(parents=True)
        bad = [b"not json", b"[]", b"{}", b'{"tokens": "x", "updated": 0, "blocked_until": 0}',
               b'{"tokens": NaN, "updated": 0, "blocked_until": 0}',
               b'{"tokens": 99, "updated": 0}', b"[" * 100000, b"\xff\xfe",
               b" " * 100000 + b'{"tokens": 3, "updated": 0, "blocked_until": 0}']
        for raw in bad:
            (self.d / "prod.json").write_bytes(raw)
            self.c.t = 0.0
            self.assertAlmostEqual(self.take(), 0.5, places=2, msg=raw[:20])   # empty, not full
            state = json.loads((self.d / "prod.json").read_text())
            self.assertEqual(set(state), {"tokens", "updated", "blocked_until"})

    def test_integers_too_large_for_a_float_are_malformed_state_not_a_crash(self):
        self.d.mkdir(parents=True)
        huge = "9" * 400
        for field in ("tokens", "updated", "blocked_until"):
            fields = {"tokens": 3, "updated": 0, "blocked_until": 0}
            raw = json.dumps(fields).replace('"%s": 0' % field, '"%s": %s' % (field, huge)).replace(
                '"%s": 3' % field, '"%s": %s' % (field, huge))
            self.assertIn(huge, raw)
            (self.d / "prod.json").write_text(raw)
            self.c.t = 0.0
            self.assertAlmostEqual(self.take(), 0.5, places=2, msg=field)    # restarted empty
            (self.d / "prod.json").write_text(raw)
            self.assertEqual(backoff(self.d, "prod", 5, clock=self.c.clock), self.c.t + 5)
        for bad in (10 ** 400, float("nan")):
            with self.assertRaises(ValueError):
                backoff(self.d, "prod", bad, clock=self.c.clock)
            with self.assertRaises(ValueError):
                self.take(rps=bad)

    def test_a_directory_in_place_of_the_state_does_not_crash_the_read(self):
        self.d.mkdir(parents=True)
        (self.d / "prod.json").mkdir()
        with self.assertRaises(OSError):             # the write fails, the read did not
            self.take()

    def test_missing_state_starts_full(self):
        self.assertEqual([self.take(burst=5) for _ in range(5)], [0] * 5)

    def test_state_file_holds_the_documented_fields(self):
        self.take()
        state = json.loads((self.d / "prod.json").read_text())
        self.assertEqual(set(state), {"tokens", "updated", "blocked_until"})
        self.assertEqual(state["tokens"], 2)

    def test_retry_after_forms(self):
        self.assertEqual(parse_retry_after("120", now=0), 120)
        then = email.utils.parsedate_to_datetime("Wed, 21 Oct 2015 07:28:00 GMT").timestamp()
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=then - 60), 60)
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=then + 60), 0)
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 -0000", now=then - 60), 60)
        self.assertEqual(parse_retry_after(" 7 ", now=0), 7)
        self.assertEqual(parse_retry_after("-5", now=0), 0)
        for bad in ["soon", "", "inf", "nan", "1e3", "9" * 400, "١٢", "12\n3"]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_retry_after(bad, now=0)

    def test_flood_wait_forms(self):
        self.assertEqual(parse_flood_wait("FLOOD_WAIT_37"), 37)
        self.assertEqual(parse_flood_wait("A wait of 420 seconds is required (caused by SendMessageRequest)"), 420)
        self.assertEqual(parse_flood_wait("Too Many Requests: retry after 15"), 15)
        self.assertEqual(parse_flood_wait("flood_wait_5"), 5)
        self.assertEqual(parse_flood_wait("Retry After 9"), 9)
        self.assertIsNone(parse_flood_wait("ok"))
        self.assertIsNone(parse_flood_wait(""))
        self.assertLess(parse_flood_wait("FLOOD_WAIT_" + "9" * 5000), float("inf"))

    def test_state_is_shared_between_processes(self):
        env = dict(os.environ, PYTHONPATH=str(GUARD))
        first = ("import bucket,sys; from pathlib import Path; "
                 "bucket.take(Path(sys.argv[1]), 'k', 0.2, 1)")
        second = ("import bucket,sys; from pathlib import Path\n"
                  "try:\n"
                  "    bucket.take(Path(sys.argv[1]), 'k', 0.2, 1, max_wait_s=0.01)\n"
                  "except bucket.RateLimitTimeout:\n"
                  "    sys.exit(7)\n")
        r1 = subprocess.run([sys.executable, "-B", "-c", first, str(self.d)], env=env,
                            capture_output=True, text=True, timeout=60)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = subprocess.run([sys.executable, "-B", "-c", second, str(self.d)], env=env,
                            capture_output=True, text=True, timeout=60)
        self.assertEqual(r2.returncode, 7, r2.stderr)


if __name__ == "__main__":
    unittest.main()
