"""The deadline fires (the Task 5b ruling): a lease with the shortest deadline `lease.py` allows is left alone, and its own timer deletes it.

One machine that is ordered and never prepared (an unprepared lease costs its first started hour and nothing else), checked to be ours, then left alone until its deadline
passed. The test only reads from then on: the API must answer 404 for it within a few minutes after the deadline, the lease record must say `deleted_at` and the timer must
be gone. If the machine is still there by then, the harness cleanup (registered before the order, as for the main class) deletes it and the test fails with what was seen.

It needs the same environment as `test_live_android.py` and skips by itself without it. It takes about 35 minutes: start it first, in its own process, and let the main class run
meanwhile (the two use different projects and different runs).
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import lease_harness as lh  # noqa: E402

import lease  # noqa: E402
import scw_api  # noqa: E402

SHORTEST_TTL_MINUTES = lease.TTL_RANGE[0]
GRACE_S = 10 * 60.0                  # after the deadline: the timer's accuracy, the delete's own polling (up to five minutes) and one retry of the unit (after 60 s)
POLL_S = 60.0


def server_state(client: Any, rec: Dict[str, Any]) -> str:
    """`gone` for a 404, else the status the API gave (read only)."""
    try:
        server = client.get(lease._server_path(rec["kind"], rec["zone"], rec["server_id"]))
    except scw_api.ApiError as exc:
        if exc.status == 404:
            return "gone"
        return "error %s" % exc.status
    return str(server.get("status"))


def wait_until_gone(client: Any, rec: Dict[str, Any], give_up_at: float, *, clock=time.time, sleep=time.sleep, poll: float = POLL_S) -> Dict[str, Any]:
    """Poll (read only) until the API answers 404 for the machine or `give_up_at` passes: `{"gone": bool, "seen_at": epoch, "last": status, "looks": n}`."""
    looks, last = 0, "unknown"
    while True:
        looks += 1
        last = server_state(client, rec)
        if last == "gone":
            return {"gone": True, "seen_at": clock(), "last": last, "looks": looks}
        if clock() >= give_up_at:
            return {"gone": False, "seen_at": clock(), "last": last, "looks": looks}
        sleep(poll)


class DeadlineLive(unittest.TestCase):
    session: lh.LeaseSession

    @classmethod
    def setUpClass(cls) -> None:
        cls.session = lh.leased(cls, apps=[("app-a", "com.example.deadline")], ttl_minutes=SHORTEST_TTL_MINUTES)
        live = cls.session
        cls.created = live.create(SHORTEST_TTL_MINUTES, os.environ.get(lh.ZONE_VAR))
        cls.ours = live.verify_ours()                                 # the first paid step: the machine passes lease.ours() and the name filter

    def test_the_timer_deletes_the_machine_and_the_api_answers_404(self):
        live = self.session
        rec = live.record()
        self.assertEqual(rec["ttl_minutes"], SHORTEST_TTL_MINUTES)
        deadline = lease.parse_stamp(rec["deadline_at"])
        ordered = lease.parse_stamp(rec["created_at"])
        self.assertEqual(deadline - ordered, lease.deadline_seconds(SHORTEST_TTL_MINUTES))
        self.assertTrue(rec["deadline_how"].startswith(("systemd-run:", "sleeper:")), rec["deadline_how"])
        unit = lease.unit_name(str(rec["id"]))
        armed = lh._timer_active(unit) if rec["deadline_how"].startswith("systemd-run:") else None
        client = live._client()[0]
        self.assertNotEqual(server_state(client, rec), "gone")        # alive while the deadline is in the future
        found = wait_until_gone(client, rec, deadline + GRACE_S)
        late = found["seen_at"] - deadline
        summary = {"offer": rec.get("offer"), "zone": rec.get("zone"), "ttl_minutes": rec["ttl_minutes"], "deadline_s": int(deadline - ordered),
                   "deadline_how": rec["deadline_how"].split(":")[0], "timer_active_while_waiting": armed, "gone": found["gone"],
                   "seconds_after_deadline_when_404_seen": round(late, 1), "looks": found["looks"], "create_timings": live.timings.seconds()}
        lh.record_output(live, "android", "deadline-proof.json", json.dumps(summary, indent=2, sort_keys=True))
        sys.stderr.write("[deadline] %s\n" % json.dumps(summary))
        self.assertTrue(found["gone"], "the machine was still there %.0fs after its deadline (status %s): the harness cleanup deletes it" % (late, found["last"]))
        self.assertLessEqual(late, GRACE_S)
        live.sleep(15)                                                # the bookkeeping child that closes the record runs right after the delete
        closed = live.record()
        self.assertTrue(closed.get("deleted_at"), "the record was not closed by the timer's delete: %s" % {k: closed.get(k) for k in ("state", "deleted_at")})
        if rec["deadline_how"].startswith("systemd-run:"):
            self.assertFalse(lh._timer_active(unit))


if __name__ == "__main__":
    unittest.main()
