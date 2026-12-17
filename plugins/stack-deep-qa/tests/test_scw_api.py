"""Plan 4 task 5: the Scaleway client of `lease.py`: one host, bounded JSON, the key in one header and nowhere else."""
from __future__ import annotations

import http.client
import io
import json
import urllib.request
import urllib.response
from unittest import mock

from helpers import *  # noqa: F401,F403
import scw_api
from scw_api import ApiError, Client
from scw_fake import SECRET

PATH = "/baremetal/v1/zones/fr-par-2/offers"


def answering(*replies):
    """An opener that records its calls and answers the replies in order (the last one repeats)."""
    calls = []
    queue = list(replies)

    def opener(method, url, headers, body, timeout):
        calls.append((method, url, dict(headers), body))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        status, payload = reply
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    opener.calls = calls
    return opener


class Requests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(scw_api, "SLEEP", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_key_goes_in_one_header_and_nowhere_else(self):
        opener = answering((200, {"offers": []}))
        Client(SECRET, opener=opener).get(PATH, page_size=100, subscription_period="hourly")
        method, url, headers, body = opener.calls[0]
        self.assertEqual(headers["X-Auth-Token"], SECRET)
        self.assertNotIn(SECRET, url)
        self.assertTrue(url.startswith("https://api.scaleway.com" + PATH + "?"))
        self.assertIn("page_size=100", url)
        self.assertIsNone(body)

    def test_post_and_patch_send_a_json_body_and_delete_none(self):
        opener = answering((200, {}))
        client = Client(SECRET, opener=opener)
        client.post("/baremetal/v1/zones/fr-par-2/servers", {"name": "x"})
        client.patch("/%s/zones/fr-par-3/servers/abc12345" % scw_api.APPLE, {"schedule_deletion": True})
        client.delete("/baremetal/v1/zones/fr-par-2/servers/abc12345")
        self.assertEqual([c[0] for c in opener.calls], ["POST", "PATCH", "DELETE"])
        self.assertEqual(json.loads(opener.calls[0][3]), {"name": "x"})
        self.assertEqual(json.loads(opener.calls[1][3]), {"schedule_deletion": True})
        self.assertIsNone(opener.calls[2][3])
        self.assertEqual(opener.calls[0][2]["Content-Type"], "application/json")

    def test_only_the_plugins_products_and_plain_paths_are_reachable(self):
        client = Client(SECRET, opener=answering((200, {})))
        for path in ("/account/v3/projects", "https://evil.example.test/baremetal/v1/x", "//evil.example.test/baremetal/v1/x",
                     "/baremetal/v1/../iam/v1alpha1/keys", "/baremetal/v1/zones/a b/servers", "/baremetal/v1/servers?x=1", "baremetal/v1/x"):
            with self.assertRaises(ValueError, msg=path):
                client.get(path)

    def test_a_key_that_cannot_be_one_header_is_refused(self):
        for key in ("", "short", "has space in it 1234", "line\nbreak-1234567", "k" * 300):
            with self.assertRaises(ValueError, msg=repr(key)):
                Client(key)

    def test_a_redirect_is_never_followed(self):
        self.assertIsNone(scw_api._NoRedirect().redirect_request(mock.Mock(), None, 302, "Found", {}, "http://other.example.test/"))
        with self.assertRaises(ApiError) as caught:
            Client(SECRET, opener=answering((302, b""))).get(PATH)
        self.assertEqual(caught.exception.status, 302)

    def test_the_real_opener_refuses_a_redirect_and_asks_the_next_address_for_nothing(self):
        seen = []

        class FakeHttps(urllib.request.BaseHandler):
            """Stands in for the network: answers every request with a 302 to another address and records what was asked."""

            def __init__(self, *args, **kwargs):
                pass

            def https_open(self, request):
                seen.append((request.get_method(), request.full_url, request.get_header("X-auth-token")))
                headers = http.client.HTTPMessage()                                                  # a real message: urllib looks the header up without regard to case
                headers["Location"] = "https://other.example.test/baremetal/v1/x"
                response = urllib.response.addinfourl(io.BytesIO(b"{}"), headers, request.full_url, 302)
                response.msg = "Found"
                return response
        with mock.patch.object(urllib.request, "HTTPSHandler", FakeHttps):
            with self.assertRaises(ApiError) as caught:
                Client(SECRET).get(PATH)
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(len(seen), 1)                                                               # the redirect target was never asked, so the key never went there
        self.assertEqual(seen[0][2], SECRET)
        self.assertNotIn(SECRET, caught.exception.message)

    def test_a_cut_connection_that_is_not_an_oserror_is_no_answer(self):
        for error in (http.client.IncompleteRead(b"par"), http.client.BadStatusLine(""), http.client.RemoteDisconnected("closed")):
            with self.assertRaises(ApiError) as caught:
                Client(SECRET, opener=answering(error)).post("/baremetal/v1/zones/fr-par-2/servers", {})
            self.assertEqual(caught.exception.status, 0)
            self.assertFalse(caught.exception.definite)
            self.assertNotIn(SECRET, caught.exception.message)

    def test_an_answer_over_the_limit_or_not_an_object_is_an_error(self):
        with self.assertRaises(ApiError):
            Client(SECRET, opener=answering((200, b"x" * (scw_api.MAX_BODY + 1)))).get(PATH)
        with self.assertRaises(ApiError):
            Client(SECRET, opener=answering((200, b"[1, 2]"))).get(PATH)
        with self.assertRaises(ApiError):
            Client(SECRET, opener=answering((200, b"<html>"))).get(PATH)
        with self.assertRaises(ApiError):
            Client(SECRET, opener=answering((200, b"[" * 200 + b"]" * 200))).get(PATH)
        self.assertEqual(Client(SECRET, opener=answering((204, b""))).delete(PATH + "/abc12345"), {})

    def test_error_messages_are_bounded_plain_and_never_hold_the_key(self):
        hostile = {"message": "bad key %s \x1b[31m%s" % (SECRET, "y" * 2000)}
        with self.assertRaises(ApiError) as caught:
            Client(SECRET, opener=answering((400, hostile))).get(PATH)
        text = caught.exception.message
        self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn("\x1b", text)
        self.assertLess(len(text), 400)
        self.assertTrue(caught.exception.definite)

    def test_a_network_failure_says_so_without_the_key_and_is_not_definite(self):
        with self.assertRaises(ApiError) as caught:
            Client(SECRET, opener=answering(OSError("could not reach %s" % SECRET)), timeout=1.0).post("/baremetal/v1/zones/fr-par-2/servers", {})
        self.assertEqual(caught.exception.status, 0)
        self.assertFalse(caught.exception.definite)
        self.assertNotIn(SECRET, caught.exception.message)
        with self.assertRaises(ApiError) as caught:
            Client(SECRET, opener=answering((500, {"message": "oops"}))).post("/baremetal/v1/zones/fr-par-2/servers", {})
        self.assertFalse(caught.exception.definite)

    def test_get_and_delete_are_repeated_but_post_and_patch_are_not(self):
        flaky = answering((503, {"message": "busy"}), OSError("x"), (200, {"ok": True}))
        self.assertEqual(Client(SECRET, opener=flaky).get(PATH), {"ok": True})
        self.assertEqual(len(flaky.calls), 3)
        flaky = answering((503, {}), (200, {}))
        Client(SECRET, opener=flaky).delete(PATH + "/abc12345")
        self.assertEqual(len(flaky.calls), 2)
        for verb in ("post", "patch"):
            once = answering((503, {}), (200, {}))
            with self.assertRaises(ApiError):
                getattr(Client(SECRET, opener=once), verb)("/baremetal/v1/zones/fr-par-2/servers", {})
            self.assertEqual(len(once.calls), 1, verb)

    def test_a_refusal_is_not_repeated_and_the_repeats_are_bounded(self):
        refusal = answering((404, {"message": "gone"}), (200, {}))
        with self.assertRaises(ApiError) as caught:
            Client(SECRET, opener=refusal).get(PATH)
        self.assertEqual((caught.exception.status, len(refusal.calls)), (404, 1))
        always = answering((503, {"message": "busy"}))
        with self.assertRaises(ApiError):
            Client(SECRET, opener=always).get(PATH)
        self.assertEqual(len(always.calls), scw_api.ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
