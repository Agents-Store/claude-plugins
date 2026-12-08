import json
import tempfile
import unittest
from pathlib import Path

from helpers import FakeOpener
from socialkit import postiz

KEY = "secret-api-key-123"
BASE = "https://postiz.example.com"


class PostizClientTest(unittest.TestCase):
    def test_client_sends_raw_key_and_never_leaks_it(self):
        op = FakeOpener([(200, [])])
        postiz.PostizClient(BASE, KEY, opener=op).integrations()
        call = op.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], BASE + "/api/public/v1/integrations")
        self.assertEqual(call["headers"]["Authorization"], KEY)

        op = FakeOpener([(401, '{"msg":"bad key %s"}' % KEY)])
        with self.assertRaises(postiz.PostizError) as ctx:
            postiz.PostizClient(BASE, KEY, opener=op).integrations()
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn(KEY, str(ctx.exception))

    def test_base_url_trailing_slash(self):
        op = FakeOpener([(200, [])])
        postiz.PostizClient(BASE + "/", KEY, opener=op).integrations()
        self.assertEqual(op.calls[0]["url"], BASE + "/api/public/v1/integrations")

    def test_create_post_body(self):
        op = FakeOpener([(201, [{"postId": "p1", "integration": "c1"}])])
        pid = postiz.PostizClient(BASE, KEY, opener=op).create_post(
            "c1", "instagram", "2026-12-15T09:00:00Z", "Hello", [{"id": "m1", "path": "https://cdn.example/m1.png"}])
        self.assertEqual(pid, "p1")
        call = op.calls[0]
        self.assertEqual((call["method"], call["url"]), ("POST", BASE + "/api/public/v1/posts"))
        body = json.loads(call["body"])
        self.assertEqual(body["type"], "schedule")
        self.assertEqual(body["date"], "2026-12-15T09:00:00Z")
        self.assertFalse(body["shortLink"])
        post = body["posts"][0]
        self.assertEqual(post["integration"], {"id": "c1"})
        self.assertEqual(post["value"][0]["content"], "Hello")
        self.assertEqual(post["value"][0]["image"], [{"id": "m1", "path": "https://cdn.example/m1.png"}])
        self.assertEqual(post["settings"]["__type"], "instagram")
        self.assertEqual(post["settings"]["post_type"], "post")

    def test_upload_multipart(self):
        op = FakeOpener([(201, {"id": "m1", "path": "https://cdn.example/m1.png", "name": "a.png"})])
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.png"
            f.write_bytes(b"\x89PNG fake")
            media = postiz.PostizClient(BASE, KEY, opener=op).upload(f)
        self.assertEqual(media, {"id": "m1", "path": "https://cdn.example/m1.png"})
        call = op.calls[0]
        self.assertEqual(call["url"], BASE + "/api/public/v1/upload")
        self.assertTrue(call["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="file"; filename="a.png"', call["body"])
        self.assertIn(b"\x89PNG fake", call["body"])

    def test_posts_window(self):
        op = FakeOpener([(200, {"posts": [{"id": "p1"}]})])
        posts = postiz.PostizClient(BASE, KEY, opener=op).posts("2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z")
        self.assertEqual(posts, [{"id": "p1"}])
        self.assertIn("startDate=2026-12-01T00%3A00%3A00Z", op.calls[0]["url"])
        self.assertIn("endDate=2026-12-08T00%3A00%3A00Z", op.calls[0]["url"])


class ChannelsCommandTest(unittest.TestCase):
    def test_channels_keeps_only_brand_customer(self):
        import social  # the CLI module
        op = FakeOpener([(200, [
            {"id": "c1", "name": "putlive", "identifier": "instagram", "disabled": False,
             "customer": {"id": "g1", "name": "putlive"}},
            {"id": "c2", "name": "Sumarket", "identifier": "facebook", "disabled": False,
             "customer": {"id": "g2", "name": "sumarket"}},
            {"id": "c3", "name": "loose", "identifier": "x", "disabled": False},
        ])])
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            client = postiz.PostizClient(BASE, KEY, opener=op)
            social.write_channels(ws, client, "putlive")
            data = json.loads((ws / "channels.json").read_text())
        self.assertEqual(data["brand"], "putlive")
        self.assertEqual([c["id"] for c in data["channels"]], ["c1"])
        self.assertEqual(data["channels"][0]["identifier"], "instagram")


if __name__ == "__main__":
    unittest.main()
