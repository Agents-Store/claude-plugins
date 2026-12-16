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

    def test_x_post_settings(self):
        op = FakeOpener([(201, [{"postId": "p2", "integration": "c2"}])])
        postiz.PostizClient(BASE, KEY, opener=op).create_post("c2", "x", "2026-12-15T09:00:00Z", "Hello", [])
        settings = json.loads(op.calls[0]["body"])["posts"][0]["settings"]
        self.assertEqual(settings, {"__type": "x", "who_can_reply_post": "everyone", "post_type": "post"})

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

    def test_upload_sends_the_bytes_given(self):
        opener = FakeOpener([(201, {"id": "m1", "path": "https://cdn/a.png"})])
        client = postiz.PostizClient("https://postiz.example.com", "k", opener=opener, environ={})
        with tempfile.TemporaryDirectory() as tmp:
            pic = Path(tmp) / "a.png"
            pic.write_bytes(b"on disk now")
            client.upload(pic, b"approved bytes")
        self.assertIn(b"approved bytes", opener.calls[0]["body"])
        self.assertNotIn(b"on disk now", opener.calls[0]["body"])

    def test_posts_window(self):
        op = FakeOpener([(200, {"posts": [{"id": "p1"}]})])
        posts = postiz.PostizClient(BASE, KEY, opener=op).posts("2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z")
        self.assertEqual(posts, [{"id": "p1"}])
        self.assertIn("startDate=2026-12-01T00%3A00%3A00Z", op.calls[0]["url"])
        self.assertIn("endDate=2026-12-08T00%3A00%3A00Z", op.calls[0]["url"])

    def test_writes_refused_in_headless_run(self):
        op = FakeOpener([(200, [])])
        client = postiz.PostizClient(BASE, KEY, opener=op, environ={"SOCIAL_OPS_HEADLESS": "1"})
        with self.assertRaises(postiz.HeadlessRefused):
            client.create_post("c1", "facebook", "2026-12-15T09:00:00Z", "Hi", [])
        with self.assertRaises(postiz.HeadlessRefused):
            client.upload(Path("/nonexistent.png"))
        self.assertEqual(op.calls, [])
        client.integrations()
        self.assertEqual(len(op.calls), 1)


class UnclearAnswerTest(unittest.TestCase):
    def test_no_answer_or_a_broken_answer_is_a_postiz_error(self):
        import http.client
        import urllib.error

        def raising(err):
            def opener(method, url, headers, body):
                raise err
            return opener

        cases = [
            (raising(urllib.error.URLError("timed out")), 0),
            (raising(TimeoutError("timed out")), 0),
            (raising(http.client.RemoteDisconnected("closed")), 0),
            (FakeOpener([(200, "<html>proxy page</html>")]), 200),
            (FakeOpener([(201, {"unexpected": True})]), 200),  # a 2xx without a postId
        ]
        for opener, status in cases:
            with self.subTest(status=status):
                client = postiz.PostizClient("https://postiz.example.com", "secret-key", opener=opener, environ={})
                with self.assertRaises(postiz.PostizError) as ctx:
                    client.create_post("fb1", "facebook", "2026-12-15T09:00:00Z", "Hi", [])
                self.assertEqual(ctx.exception.status, status)
                self.assertNotIn("secret-key", str(ctx.exception))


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


class CommandLineTest(unittest.TestCase):
    def test_dry_run_needs_no_keys(self):
        import contextlib
        import io
        import os
        from unittest import mock
        import social
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "social"
            (ws / "drafts").mkdir(parents=True)
            (ws / "channels.json").write_text(json.dumps(
                {"brand": "putlive", "channels": [{"id": "fb1", "identifier": "facebook", "name": "p"}]}))
            week_file = ws / "drafts" / "2099-W01.json"
            week_file.write_text(json.dumps({"brand": "putlive", "week": "2099-W01", "items": [
                {"id": "d1", "network": "facebook", "channel": "fb1", "date": "2099-01-01T09:00:00Z",
                 "text": "Hi", "images": [], "status": "draft", "postizId": None, "error": None}]}))
            env = {k: v for k, v in os.environ.items() if not k.startswith(("POSTIZ_", "SOCIAL_"))}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out):
                code = social.main(["--dir", str(ws), "schedule", str(week_file)])
        self.assertIn("DRY RUN", out.getvalue())
        self.assertEqual(code, 2)  # 2099 is beyond 30 days: refused, reported, no keys needed

    def test_schedule_yes_refused_headless_before_any_request(self):
        import contextlib
        import io
        import os
        from unittest import mock
        import social
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"SOCIAL_OPS_HEADLESS": "1"}), contextlib.redirect_stderr(err):
            code = social.main(["--dir", "/nonexistent/social", "schedule", "w.json", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("needs a person", err.getvalue())

    def run_cli(self, argv, environ):
        import contextlib
        import io
        import os
        from unittest import mock
        import social
        err = io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = social.main(argv)
        return code, err.getvalue()

    def test_schedule_takes_the_workspace_of_the_week_file(self):
        import os
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("POSTIZ_", "SOCIAL_"))}
        with tempfile.TemporaryDirectory() as tmp:
            for brand in ("putlive", "sumarket"):
                ws = Path(tmp) / brand / "social"
                (ws / "drafts").mkdir(parents=True)
                (ws / "channels.json").write_text(json.dumps({"brand": brand, "channels": []}))
            week_file = Path(tmp) / "putlive" / "social" / "drafts" / "2099-W01.json"
            week_file.write_text(json.dumps({"brand": "putlive", "week": "2099-W01", "items": []}))
            other = str(Path(tmp) / "sumarket" / "social")
            for argv, environ in ((["--dir", other, "schedule", str(week_file)], clean),
                                  (["schedule", str(week_file)], dict(clean, SOCIAL_DIR=other))):
                with self.subTest(argv=argv):
                    code, err = self.run_cli(argv, environ)
                    self.assertEqual(code, 1)
                    self.assertIn("another workspace", err)
            stray = Path(tmp) / "2099-W01.json"
            stray.write_text(week_file.read_text())
            code, err = self.run_cli(["schedule", str(stray)], clean)
            self.assertEqual(code, 1)
            self.assertIn("drafts/", err)
            code, _ = self.run_cli(["schedule", str(week_file)], clean)
            self.assertEqual(code, 0)

    def test_schedule_yes_needs_the_approval_code(self):
        import os
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("POSTIZ_", "SOCIAL_"))}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "social"
            (ws / "drafts").mkdir(parents=True)
            week_file = ws / "drafts" / "2099-W01.json"
            week_file.write_text(json.dumps({"brand": "putlive", "week": "2099-W01", "items": []}))
            code, err = self.run_cli(["schedule", str(week_file), "--yes"], clean)
        self.assertEqual(code, 1)
        self.assertIn("--expect", err)

    def test_abbreviated_yes_is_an_error(self):
        import social
        for argv in (["schedule", "w.json", "--ye"], ["channels", "--customer", "x", "--y"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as ctx:
                social.main(argv)
            self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
