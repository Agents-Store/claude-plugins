import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import helpers  # noqa: F401
from socialkit import boundary, postiz, week

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
ALLOWED = {"ig1": "instagram", "fb1": "facebook", "x1": "x"}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeClient:
    """Postiz as seen by schedule_week. `fail` maps a create_post call number to the exception it raises;
    `customers` maps a channel id to its Postiz group; `existing` is what posts() lists."""

    def __init__(self, fail_on_call=None, fail=None, customers=None, existing=None):
        self.created = []
        self.uploads = []
        self.fail = dict(fail or {})
        if fail_on_call:
            self.fail[fail_on_call] = postiz.PostizError(500, "boom")
        self.customers = customers if customers is not None else {"fb1": "putlive", "ig1": "putlive"}
        self.existing = list(existing or [])
        self.windows = []

    def integrations(self):
        return [{"id": cid, "identifier": ALLOWED.get(cid, "facebook"), "customer": {"name": name}}
                for cid, name in self.customers.items()]

    def posts(self, start_iso, end_iso):
        self.windows.append((start_iso, end_iso))
        return list(self.existing)

    def upload(self, path, content=None):
        self.uploads.append(Path(path).name)
        self.contents = getattr(self, "contents", []) + [content]
        return {"id": f"m{len(self.uploads)}", "path": f"https://cdn.example/{Path(path).name}"}

    def create_post(self, channel_id, identifier, date_iso, text, media):
        self.created.append((channel_id, identifier, date_iso, text, media))
        if len(self.created) in self.fail:
            raise self.fail[len(self.created)]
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

    def run_week(self, client, dry_run=False, allowed=ALLOWED):
        # A real run carries the approval code of the dry run the person read.
        code = None if dry_run else week.approval_code(self.path)
        return week.schedule_week(self.path, client, allowed, NOW, dry_run=dry_run, brand="putlive", expect=code)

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

    def test_x_text_is_counted_the_way_x_counts_it(self):
        # X counts a link as 23 characters and an emoji or a CJK character as 2.
        link = "https://example.com/" + "a" * 60
        self.write([self.item(1, network="x", channel="x1", text="x" * 280),
                    self.item(2, network="x", channel="x1", text="x" * 281),
                    self.item(3, network="x", channel="x1", text="x" * 255 + " " + link + "."),
                    self.item(4, network="x", channel="x1", text="x" * 256 + " " + link + "."),
                    self.item(5, network="x", channel="x1", text="\U0001F600" * 140),
                    self.item(6, network="x", channel="x1", text="\U0001F600" * 141),
                    self.item(7, network="x", channel="x1", text="x" * 255 + " example.com."),
                    self.item(8, network="x", channel="x1", text="x" * 256 + " example.com.")])
        client = FakeClient(customers={"x1": "putlive"})
        result = self.run_week(client)
        self.assertEqual([r[0] for r in result.rejected], ["d2", "d4", "d6", "d8"])
        self.assertEqual(len(client.created), 4)
        self.assertEqual({c[1] for c in client.created}, {"x"})

    # Lengths X itself counts (twitter-text 3.1.0, run by the review of PR #125); Postiz counts the text after HTML
    # escaping (& is 5). EXACT: the check must give this number. AT_LEAST: the check may count more, never less.
    X_EXACT = [
        ("x" * 280, 280),
        ("\U0001F600" * 140, 280),
        ("x" * 255 + " https://example.com/" + "a" * 60 + ".", 280),
        ("x" * 255 + " example.com.", 280),
        ("\u0416" * 255 + " \u00abhttps://example.com/a\u00bb", 281),
        ("Q&A " + "x" * 276, 284),
    ]
    X_AT_LEAST = [
        ("\u65b0\u6a5f\u80fd https://example.com/blog" + "\u3092\u516c\u958b\u3057\u307e\u3057\u305f\u3002" * 12, 222),
        ("x" * 230 + " https://example.com/a" + "\U0001F680" * 20, 294),
        ("x" * 256 + " https://example.com/a\u2026", 282),
        ("x" * 250 + " https://example.com/page\u2014check it", 283),
        ("x" * 256 + " https://example.com/a~", 281),
        ("x" * 256 + " docker-compose.override.yml", 284),
        ("x" * 256 + " http://localhost:3000/dashboard/settings", 297),
        ("x" * 256 + " www." + "a" * 40, 301),
        ("https://example.notatld/" + "a" * 60, 84),
        ("x" + "https://example.com/" + "a" * 60, 81),
        ("\u095b" * 141, 282),  # one code point that X decomposes (NFC) into two
        ("my-very-long-example-name.co.uk", 31),
        ("\u8a73\u3057\u304f\u306fexample.com", 31),
        ("a.com,b.com", 47),
    ]

    def test_x_length_matches_x_or_counts_more(self):
        for text, expected in self.X_EXACT:
            with self.subTest(text=text[-40:]):
                self.assertEqual(week.text_length("x", text), expected)
        for text, at_least in self.X_AT_LEAST:
            with self.subTest(text=text[-40:]):
                self.assertGreaterEqual(week.text_length("x", text), at_least)

    def test_facebook_and_instagram_count_like_postiz(self):
        # Postiz counts JavaScript string length after HTML escaping: an emoji is 2, & is 5, a link is its length.
        self.assertEqual(week.text_length("instagram", "\U0001F600" * 1100), 2200)
        self.assertEqual(week.text_length("facebook", "Q&A <3"), 13)
        self.assertEqual(week.text_length("facebook", "https://example.com/" + "a" * 60), 80)
        self.assertEqual(week.text_length("instagram", "x\u00a0y"), 8)

    def test_x_takes_four_pictures_and_a_gif_alone(self):
        media = self.ws / "media" / "2026-W51"
        for name in ("b.png", "c.png", "d.png", "e.png", "f.gif"):
            (media / name).write_bytes(b"img")
        pics = [f"media/2026-W51/{n}" for n in ("a.png", "b.png", "c.png", "d.png", "e.png")]
        self.write([self.item(1, network="x", channel="x1", images=pics[:4]),
                    self.item(2, network="x", channel="x1", images=pics),
                    self.item(3, network="x", channel="x1", images=["media/2026-W51/f.gif"]),
                    self.item(4, network="x", channel="x1", images=["media/2026-W51/f.gif", pics[0]])])
        client = FakeClient(customers={"x1": "putlive"})
        result = self.run_week(client)
        self.assertEqual([r[0] for r in result.rejected], ["d2", "d4"])
        self.assertEqual(len(client.created), 2)

    def test_channel_of_a_network_that_only_starts_like_x_is_refused(self):
        self.write([self.item(1, network="x", channel="xing1")])
        result = self.run_week(FakeClient(customers={"xing1": "putlive"}), allowed={"xing1": "xing"})
        self.assertEqual([r[0] for r in result.rejected], ["d1"])

    def test_x_needs_no_picture(self):
        self.write([self.item(1, network="x", channel="x1", text="Hello", images=[])])
        client = FakeClient(customers={"x1": "putlive"})
        self.assertEqual(self.run_week(client).rejected, [])
        self.assertEqual(len(client.created), 1)

    def test_network_outside_stage_rejected(self):
        self.write([self.item(1, network="tiktok", channel="fb1")])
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

    def test_clean_refusal_keeps_item_draft_and_a_retry_sends_it(self):
        self.write([self.item(1), self.item(2, hours=30), self.item(3, hours=40)])
        result = self.run_week(FakeClient(fail={2: postiz.PostizError(400, "bad date")}))
        items = self.read()
        self.assertEqual([i["status"] for i in items], ["scheduled", "draft", "scheduled"])
        self.assertIn("400", items[1]["error"])
        self.assertEqual(result.scheduled, 2)
        client = FakeClient()
        self.run_week(client)
        self.assertEqual(len(client.created), 1)
        self.assertEqual(self.read()[1]["status"], "scheduled")

    def test_unclear_outcome_is_never_sent_twice(self):
        for err in (postiz.PostizError(500, "boom"), postiz.PostizError(502, "bad gateway"),
                    postiz.PostizError(499, "client closed"), postiz.PostizError(0, "no answer (timeout)"),
                    postiz.PostizError(200, "the answer has no postId")):
            with self.subTest(err=str(err)):
                self.write([self.item(1)])
                result = self.run_week(FakeClient(fail={1: err}))
                self.assertEqual(self.read()[0]["status"], "sending")
                self.assertIn("unclear", result.rejected[0][1])
                again = FakeClient()  # Postiz shows nothing at that time: refused, not sent again
                result = self.run_week(again)
                self.assertEqual(again.created, [])
                self.assertEqual(self.read()[0]["status"], "sending")
                self.assertIn("Postiz calendar", result.rejected[0][1])

    def test_unclear_send_found_in_postiz_is_marked_scheduled(self):
        self.write([self.item(1), self.item(2, hours=30)])
        self.run_week(FakeClient(fail={1: postiz.PostizError(502, "bad gateway")}))
        when = NOW + timedelta(hours=24)
        found = FakeClient(existing=[
            {"id": "p-other", "publishDate": iso(when), "integration": {"id": "fb-x"}},
            {"id": "p-saved", "publishDate": when.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "integration": {"id": "fb1"}},
        ])
        result = self.run_week(found)
        self.assertEqual(found.created, [])
        items = self.read()
        self.assertEqual((items[0]["status"], items[0]["postizId"]), ("scheduled", "p-saved"))
        self.assertEqual(items[1]["status"], "scheduled")
        self.assertEqual(result.rejected, [])

    def test_crash_after_the_request_leaves_the_post_marked_sending(self):
        self.write([self.item(1)])
        with self.assertRaises(KeyboardInterrupt):
            self.run_week(FakeClient(fail={1: KeyboardInterrupt()}))
        self.assertEqual(self.read()[0]["status"], "sending")

    def test_real_run_needs_the_approval_code_of_the_texts_read(self):
        self.write([self.item(1, text="Hello")])
        code = week.approval_code(self.path)
        for expect in (None, "", "0" * 12):
            with self.subTest(expect=expect), self.assertRaises(week.NotApproved):
                week.schedule_week(self.path, FakeClient(), ALLOWED, NOW, dry_run=False, brand="putlive",
                                   expect=expect)
        self.write([self.item(1, text="Hello, changed after the dry run")])
        before = self.path.read_bytes()
        client = FakeClient()
        with self.assertRaises(week.NotApproved):
            week.schedule_week(self.path, client, ALLOWED, NOW, dry_run=False, brand="putlive", expect=code)
        self.assertEqual((client.created, self.path.read_bytes()), ([], before))

    def test_the_code_covers_the_very_data_that_is_sent(self):
        from unittest import mock
        self.write([self.item(1, text="Approved text")])
        code = week.approval_code(self.path)
        swapped = json.dumps({"brand": "putlive", "week": "2026-W51", "items": [self.item(1, text="Swapped text")]})
        approved = self.path.read_text()
        reads = iter([swapped] + [approved] * 10)  # the file changes between two reads of one run
        client = FakeClient()
        with mock.patch.object(Path, "read_text", lambda self_, *a, **k: next(reads)), \
                self.assertRaises(week.NotApproved):
            week.schedule_week(self.path, client, ALLOWED, NOW, dry_run=False, brand="putlive", expect=code)
        self.assertEqual(client.created, [])

    def test_picture_swapped_after_the_approval_is_not_uploaded(self):
        pic = self.ws / "media" / "2026-W51" / "a.png"
        self.write([self.item(1, network="instagram", channel="ig1", images=["media/2026-W51/a.png"])])
        client = FakeClient()
        original = client.integrations

        def swap_then_list():  # runs after the code check, before the upload
            pic.write_bytes(b"another picture")
            return original()
        client.integrations = swap_then_list
        result = self.run_week(client)
        self.assertEqual((client.uploads, client.created), ([], []))
        self.assertIn("changed", result.rejected[0][1])
        self.assertEqual(self.read()[0]["status"], "draft")

    def test_uploads_the_bytes_that_were_approved(self):
        self.write([self.item(1, network="instagram", channel="ig1", images=["media/2026-W51/a.png"])])
        client = FakeClient()
        self.run_week(client)
        self.assertEqual(client.contents, [b"png"])

    def test_approval_code_follows_texts_dates_channels_and_pictures(self):
        img = ["media/2026-W51/a.png"]
        self.write([self.item(1, network="instagram", channel="ig1", images=img)])
        base = week.approval_code(self.path)
        (self.ws / "media" / "2026-W51" / "a.png").write_bytes(b"another picture")
        self.assertNotEqual(week.approval_code(self.path), base)
        for change in ({"text": "Other"}, {"date": iso(NOW + timedelta(hours=25))}, {"channel": "fb1"}):
            with self.subTest(change=change):
                item = self.item(1, network="instagram", channel="ig1", images=img)
                item.update(change)
                self.write([item])
                self.assertNotEqual(week.approval_code(self.path), base)

    def test_dry_run_prints_every_text_and_the_code(self):
        self.write([self.item(1, text="First line\nSecond line"), self.item(2, hours=30, text="Other post")])
        result = self.run_week(FakeClient(), dry_run=True)
        out = week.describe(result, dry_run=True)
        for text in ("First line", "Second line", "Other post", "--expect " + week.approval_code(self.path)):
            self.assertIn(text, out)

    def test_channel_of_another_group_in_postiz_stops_the_week(self):
        tampered = dict(ALLOWED, fb2="facebook")  # channels.json edited to hold another brand's channel
        self.write([self.item(1), self.item(2, channel="fb2")])
        before = self.path.read_bytes()
        for customers in ({"fb1": "putlive", "fb2": "sumarket"}, {"fb1": "putlive"}):
            with self.subTest(customers=customers):
                client = FakeClient(customers=customers)
                with self.assertRaises(boundary.ForeignChannel):
                    self.run_week(client, allowed=tampered)
                self.assertEqual((client.created, client.uploads), ([], []))
                self.assertEqual(self.path.read_bytes(), before)

    def test_week_of_another_brand_is_refused(self):
        self.path.write_text(json.dumps({"brand": "sumarket", "week": "2026-W51", "items": [self.item(1)]}))
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), self.assertRaises(boundary.ForeignChannel):
                self.run_week(FakeClient(), dry_run=dry_run)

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
        result = week.schedule_week(path2, client, ALLOWED, NOW, dry_run=False, expect=week.approval_code(path2))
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
