import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import helpers  # noqa: F401
from socialkit import boundary, postiz, week

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
ALLOWED = {"ig1": "instagram", "fb1": "facebook"}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeClient:
    def __init__(self, fail_on_call=None):
        self.created = []
        self.uploads = []
        self.fail_on_call = fail_on_call

    def upload(self, path):
        self.uploads.append(Path(path).name)
        return {"id": f"m{len(self.uploads)}", "path": f"https://cdn.example/{Path(path).name}"}

    def create_post(self, channel_id, identifier, date_iso, text, media):
        self.created.append((channel_id, identifier, date_iso, text, media))
        if self.fail_on_call == len(self.created):
            raise postiz.PostizError(500, "boom")
        return f"post-{len(self.created)}"


class WeekTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "social"
        (self.ws / "drafts").mkdir(parents=True)
        (self.ws / "media" / "2026-W51").mkdir(parents=True)
        (self.ws / "media" / "2026-W51" / "a.png").write_bytes(b"png")
        self.path = self.ws / "drafts" / "2026-W51.json"

    def tearDown(self):
        self.tmp.cleanup()

    def item(self, n, network="facebook", channel="fb1", hours=24, text="Hello", images=None, status="draft"):
        return {"id": f"d{n}", "network": network, "channel": channel, "date": iso(NOW + timedelta(hours=hours)),
                "text": text, "images": images if images is not None else [], "status": status,
                "postizId": None, "error": None}

    def write(self, items):
        self.path.write_text(json.dumps({"brand": "putlive", "week": "2026-W51", "items": items}, indent=2))

    def read(self):
        return json.loads(self.path.read_text())["items"]

    def run_week(self, client, dry_run=False):
        return week.schedule_week(self.path, client, ALLOWED, NOW, dry_run=dry_run)

    def test_schedules_drafts_and_marks_them(self):
        self.write([self.item(1), self.item(2, hours=30),
                    self.item(3, network="instagram", channel="ig1", images=["media/2026-W51/a.png"])])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(result.scheduled, 3)
        self.assertEqual(len(client.created), 3)
        items = self.read()
        self.assertEqual([i["status"] for i in items], ["scheduled"] * 3)
        self.assertEqual([i["postizId"] for i in items], ["post-1", "post-2", "post-3"])
        self.assertEqual(client.created[2][1], "instagram")
        self.assertEqual(client.created[2][4], [{"id": "m1", "path": "https://cdn.example/a.png"}])

    def test_second_run_creates_no_duplicates(self):
        self.write([self.item(1), self.item(2, hours=30), self.item(3, hours=40)])
        self.run_week(FakeClient())
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(client.created, [])
        self.assertEqual(result.skipped, 3)
        self.assertEqual(result.scheduled, 0)

    def test_rejects_past_and_too_soon(self):
        self.write([self.item(1, hours=-1), self.item(2, hours=5 / 60), self.item(3, hours=1)])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual([c[2] for c in client.created], [iso(NOW + timedelta(hours=1))])
        self.assertEqual(sorted(r[0] for r in result.rejected), ["d1", "d2"])
        items = self.read()
        self.assertEqual([i["status"] for i in items], ["draft", "draft", "scheduled"])
        self.assertTrue(items[0]["error"])

    def test_rejects_beyond_30_days(self):
        self.write([self.item(1, hours=31 * 24)])
        result = self.run_week(FakeClient())
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_instagram_needs_image(self):
        self.write([self.item(1, network="instagram", channel="ig1", images=[])])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(client.uploads, [])
        self.assertEqual(client.created, [])
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_text_limits(self):
        img = ["media/2026-W51/a.png"]
        self.write([self.item(1, network="instagram", channel="ig1", images=img, text="x" * 2201),
                    self.item(2, network="instagram", channel="ig1", images=img, text="x" * 2200)])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual([r[0] for r in result.rejected], ["d1"])
        self.assertEqual(len(client.created), 1)

    def test_network_outside_stage_rejected(self):
        self.write([self.item(1, network="x", channel="fb1")])
        result = self.run_week(FakeClient())
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_foreign_channel_stops_before_any_call(self):
        self.write([self.item(1), self.item(2, channel="fb-sumarket")])
        before = self.path.read_bytes()
        client = FakeClient()
        with self.assertRaises(boundary.ForeignChannel):
            self.run_week(client)
        self.assertEqual(client.created, [])
        self.assertEqual(client.uploads, [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_dry_run_changes_nothing(self):
        self.write([self.item(1), self.item(2, hours=-1)])
        before = self.path.read_bytes()
        client = FakeClient()
        result = self.run_week(client, dry_run=True)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual((client.created, client.uploads), ([], []))
        self.assertEqual(result.scheduled, 1)
        self.assertEqual([r[0] for r in result.rejected], ["d2"])

    def test_api_error_keeps_item_draft(self):
        self.write([self.item(1), self.item(2, hours=30), self.item(3, hours=40)])
        result = self.run_week(FakeClient(fail_on_call=2))
        items = self.read()
        self.assertEqual([i["status"] for i in items], ["scheduled", "draft", "scheduled"])
        self.assertIn("500", items[1]["error"])
        self.assertEqual(result.scheduled, 2)

    def test_rejected_by_person_is_skipped(self):
        self.write([self.item(1, status="rejected"), self.item(2)])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(result.skipped, 1)

    def test_missing_image_file_rejected(self):
        self.write([self.item(1, network="instagram", channel="ig1", images=["media/2026-W51/nope.png"])])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(client.created, [])
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_image_outside_media_is_rejected(self):
        secret = Path(self.tmp.name) / "decoy.png"
        secret.write_bytes(b"not for upload")
        (self.ws / ".env.png").write_bytes(b"x")
        self.write([
            self.item(1, network="instagram", channel="ig1", images=["../decoy.png"]),
            self.item(2, network="instagram", channel="ig1", images=[str(secret)]),
            self.item(3, network="instagram", channel="ig1", images=[".env.png"]),
        ])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(client.uploads, [])
        self.assertEqual(sorted(r[0] for r in result.rejected), ["d1", "d2", "d3"])

    def test_symlinked_media_or_picture_is_rejected(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "decoy.png").write_bytes(b"not for upload")
        (self.ws / "media" / "2026-W51" / "link.png").symlink_to(outside / "decoy.png")
        self.write([self.item(1, network="instagram", channel="ig1", images=["media/2026-W51/link.png"])])
        client = FakeClient()
        self.assertEqual([r[0] for r in self.run_week(client).rejected], ["d1"])

        ws2 = Path(self.tmp.name) / "ws2" / "social"
        (ws2 / "drafts").mkdir(parents=True)
        (ws2 / "media").symlink_to(outside)
        path2 = ws2 / "drafts" / "2026-W51.json"
        path2.write_text(json.dumps({"brand": "putlive", "week": "2026-W51", "items": [
            self.item(1, network="instagram", channel="ig1", images=["media/decoy.png"])]}))
        result = week.schedule_week(path2, client, ALLOWED, NOW, dry_run=False)
        self.assertEqual([r[0] for r in result.rejected], ["d1"])
        self.assertIn("link", result.rejected[0][1])
        self.assertEqual(client.uploads, [])

    def test_non_image_file_is_rejected(self):
        (self.ws / "media" / "2026-W51" / "notes.txt").write_text("x")
        self.write([self.item(1, network="facebook", images=["media/2026-W51/notes.txt"])])
        client = FakeClient()
        result = self.run_week(client)
        self.assertEqual(client.uploads, [])
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_dry_run_lists_pictures(self):
        self.write([self.item(1, network="instagram", channel="ig1", images=["media/2026-W51/a.png"])])
        result = self.run_week(FakeClient(), dry_run=True)
        self.assertIn("media/2026-W51/a.png", week.describe(result, dry_run=True))


if __name__ == "__main__":
    unittest.main()
