"""The Scaleway Apple silicon live check of Task 16: pending.

No Mac mini was in stock on 2026-12-12 (`lease.py stock --kind apple-silicon` showed `no_stock` for every type of both zones), so the live iOS run used a Namespace Mac
(`test_live_ios.py`). The Scaleway kind is covered at unit level against fixtures recorded with read-only calls. This test skips, with that reason and the date, until a
person writes the live run for it (the five tests of `test_live_ios.py` are the model: prepare, boot, build and Maestro over ssh, a static scan of the `.ipa`, and a deletion
that waits for `deletable_at`).
"""
from __future__ import annotations

import unittest

PENDING = "no Apple silicon stock on 2026-12-12; tests ran on Namespace"


class AppleSiliconLive(unittest.TestCase):
    def test_scaleway_apple_silicon_live_check_is_pending(self):
        self.skipTest(PENDING)


if __name__ == "__main__":
    unittest.main()
