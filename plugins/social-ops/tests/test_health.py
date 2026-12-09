import unittest
from datetime import datetime, timedelta, timezone

import helpers  # noqa: F401
from socialkit import health

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
ALLOWED = {"ig1": "instagram", "fb1": "facebook"}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def channel(cid, identifier, **extra):
    row = {"id": cid, "name": f"putlive {identifier}", "identifier": identifier, "disabled": False,
           "customer": {"id": "g1", "name": "putlive"}}
    row.update(extra)
    return row


def post(pid, cid, minutes, state, error=None):
    return {"id": pid, "content": "Hello", "publishDate": iso(NOW + timedelta(minutes=minutes)), "state": state,
            "error": error, "releaseURL": None, "integration": {"id": cid, "providerIdentifier": "facebook",
                                                                 "name": "putlive"}}


class FakeClient:
    def __init__(self, channels, posts):
        self.channels, self.post_rows, self.windows = channels, posts, []

    def integrations(self):
        return self.channels

    def posts(self, start_iso, end_iso):
        self.windows.append((start_iso, end_iso))
        return self.post_rows


class HealthTest(unittest.TestCase):
    def kinds(self, channels, posts):
        return [p.kind for p in health.check(FakeClient(channels, posts), ALLOWED, NOW)]

    def healthy_channels(self):
        return [channel("ig1", "instagram"), channel("fb1", "facebook")]

    def test_all_good_is_empty(self):
        posts = [post("p1", "fb1", -60, "PUBLISHED"), post("p2", "ig1", 120, "QUEUE"), post("p3", "fb1", -5, "QUEUE")]
        self.assertEqual(self.kinds(self.healthy_channels(), posts), [])

    def test_queued_post_past_its_time_is_stuck(self):
        self.assertEqual(self.kinds(self.healthy_channels(), [post("p1", "fb1", -30, "QUEUE")]), ["stuck"])

    def test_failed_post_is_error_with_its_message(self):
        problems = health.check(FakeClient(self.healthy_channels(),
                                           [post("p1", "ig1", -90, "ERROR", "Invalid token")]), ALLOWED, NOW)
        self.assertEqual([p.kind for p in problems], ["error"])
        self.assertIn("Invalid token", problems[0].detail)

    def test_disabled_refresh_needed_or_missing_channel_is_disconnected(self):
        self.assertEqual(self.kinds([channel("ig1", "instagram", disabled=True), channel("fb1", "facebook")], []),
                         ["disconnected"])
        self.assertEqual(self.kinds([channel("ig1", "instagram", refreshNeeded=True), channel("fb1", "facebook")],
                                    []), ["disconnected"])
        self.assertEqual(self.kinds([channel("fb1", "facebook")], []), ["disconnected"])

    def test_other_brands_posts_are_ignored(self):
        self.assertEqual(self.kinds(self.healthy_channels(), [post("p9", "fb-sumarket", -90, "ERROR", "x")]), [])

    def test_looks_back_three_days(self):
        client = FakeClient(self.healthy_channels(), [])
        health.check(client, ALLOWED, NOW)
        start, end = client.windows[0]
        self.assertTrue(start.startswith("2026-12-11T09:00"))
        self.assertTrue(end.startswith("2026-12-14T10:00"))


if __name__ == "__main__":
    unittest.main()
