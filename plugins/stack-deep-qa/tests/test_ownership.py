from __future__ import annotations

import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from unittest import mock
from dataclasses import replace

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import ownership
from ownership import (OwnershipUnavailable, Proof, check, fetch_url, load_proofs, origin_of, proof_valid,
                       save_proof)
from scope import DEFAULT_RATE, Ownership, Target

TOKEN = "deep-qa-example-token"
staging = Target("staging", "url", "https://staging.example.test/api", "staging", ("observe", "active-scan"),
                 DEFAULT_RATE, Ownership("well-known", TOKEN))
prod_dns = Target("prod", "host", "shop.example.test", "production", ("observe",), DEFAULT_RATE,
                  Ownership("dns", TOKEN))
wildcard_target = replace(prod_dns, match="*.example.test")
cidr_target = Target("lab", "cidr", "192.0.2.0/24", "staging", ("observe",), DEFAULT_RATE, Ownership("dns", TOKEN))


def target(kind, match, method="well-known", tid="t"):
    return Target(tid, kind, match, "staging", ("observe",), DEFAULT_RATE, Ownership(method, TOKEN))


class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve(test, handler_cls):
    """Start a threaded local server on a free port; shut down at cleanup. Returns the port."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    def stop():
        srv.shutdown()
        srv.server_close()
        thread.join(5)
    test.addCleanup(stop)
    return srv.server_address[1]


class OwnershipProof(unittest.TestCase):
    def test_well_known_token_proves_ownership(self):
        seen = []
        p = check(staging, fetch=lambda u: seen.append(u) or b"deep-qa-example-token\n")
        self.assertEqual((p.ok, p.method, seen), (True, "well-known", ["https://staging.example.test/.well-known/deep-qa.txt"]))
        self.assertEqual((p.target_id, p.match), ("staging", "https://staging.example.test/api"))
        self.assertEqual(p.token_sha256, hashlib.sha256(TOKEN.encode()).hexdigest())
        self.assertNotIn(TOKEN, json.dumps(p.to_json()))

    def test_token_may_sit_on_any_stripped_line_but_not_inside_one(self):
        self.assertTrue(check(staging, fetch=lambda u: b"# note\r\n  deep-qa-example-token  \r\nmore").ok)
        self.assertFalse(check(staging, fetch=lambda u: b"prefix deep-qa-example-token").ok)
        self.assertFalse(check(staging, fetch=lambda u: b"deep-qa-example-token-and-more").ok)

    def test_wrong_or_missing_token_fails(self):
        self.assertFalse(check(staging, fetch=lambda u: b"other").ok)
        def boom(u): raise OSError("refused")
        self.assertIn("refused", check(staging, fetch=boom).detail)

    def test_nothing_that_cannot_be_proven_raises(self):
        def unavailable(n): raise OwnershipUnavailable("no dig or nslookup on PATH")
        p = check(prod_dns, resolve_txt=unavailable)
        self.assertFalse(p.ok)
        self.assertIn("no dig", p.detail)
        p = check(staging, fetch=lambda u: b"\xff\xfe\xfa")
        self.assertFalse(p.ok)
        def late(u): raise TimeoutError("timed out")
        self.assertIn("timed out", check(staging, fetch=late).detail)

    def test_dns_txt_proves_ownership(self):
        p = check(prod_dns, resolve_txt=lambda n: ["deep-qa-example-token"] if n == "_deep-qa.shop.example.test" else [])
        self.assertTrue(p.ok)
        self.assertFalse(check(prod_dns, resolve_txt=lambda n: ["other", "v=spf1"]).ok)
        self.assertTrue(check(prod_dns, resolve_txt=lambda n: ["other", " deep-qa-example-token "]).ok)

    def test_dns_for_a_url_target_uses_its_host(self):
        names = []
        check(replace(staging, ownership=Ownership("dns", TOKEN)), resolve_txt=lambda n: names.append(n) or [])
        self.assertEqual(names, ["_deep-qa.staging.example.test"])

    def test_dns_needs_a_host_name(self):
        names = []
        p = check(target("host", "192.0.2.10", "dns"), resolve_txt=lambda n: names.append(n) or [TOKEN])
        self.assertFalse(p.ok)
        self.assertEqual(names, [])
        p = check(target("url", "https://[2001:db8::1]/", "dns"), resolve_txt=lambda n: names.append(n) or [TOKEN])
        self.assertFalse(p.ok)
        self.assertEqual(names, [])

    def test_wildcard_and_cidr_targets_cannot_be_proven(self):
        for t in (wildcard_target, cidr_target):
            p = check(t)
            self.assertFalse(p.ok)
            self.assertEqual(p.detail, "cannot prove ownership of a wildcard or network range")
        for kind, match in [("app", "com.example.demo"), ("bot", "@demo_bot"), ("mcp", "demo"), ("cli", "demo")]:
            self.assertFalse(check(target(kind, match)).ok, kind)

    def test_a_target_without_an_ownership_method_is_not_proven(self):
        p = check(replace(staging, ownership=None))
        self.assertEqual((p.ok, p.method), (False, "none"))
        self.assertIn("ownership", p.detail)

    def test_origin_of(self):
        cases = [
            (staging, "https://staging.example.test"),
            (prod_dns, "https://shop.example.test"),
            (wildcard_target, None),
            (cidr_target, None),
            (target("url", "wss://Staging.Example.Test:443/ws"), "https://staging.example.test"),
            (target("url", "ws://staging.example.test:80/ws"), "http://staging.example.test"),
            (target("url", "ws://staging.example.test:8080/ws"), "http://staging.example.test:8080"),
            (target("url", "https://staging.example.test:443/x"), "https://staging.example.test"),
            (target("url", "http://staging.example.test:443/x"), "http://staging.example.test:443"),
            (target("url", "https://[2001:db8::1]:8443/x"), "https://[2001:db8::1]:8443"),
            (target("url", "https://[2001:db8::1]/x"), "https://[2001:db8::1]"),
            (target("host", "192.0.2.10"), "https://192.0.2.10"),
            (target("host", "Shop.Example.Test."), "https://shop.example.test"),
            (target("app", "com.example.demo"), None),
            (target("url", "not a url"), None),
        ]
        for t, expected in cases:
            self.assertEqual(origin_of(t), expected, t.match)

    def test_proof_is_invalid_after_a_scope_change_or_a_day(self):
        p = check(staging, fetch=lambda u: b"deep-qa-example-token", clock=lambda: 1000)
        self.assertTrue(proof_valid(p, staging, now=1000))
        self.assertFalse(proof_valid(p, replace(staging, ownership=Ownership("well-known", "another-token-1")), now=1000))
        self.assertFalse(proof_valid(p, staging, now=1000 + 86401))

    def test_proof_is_bound_to_target_match_method_and_state(self):
        p = check(staging, fetch=lambda u: b"deep-qa-example-token", clock=lambda: 1000)
        self.assertTrue(proof_valid(p, staging, now=1000 + 86400))
        self.assertFalse(proof_valid(p, staging, now=1000 + 86400, max_age_s=60))
        self.assertFalse(proof_valid(p, staging, now=999))                       # from the future
        self.assertFalse(proof_valid(p, replace(staging, id="other"), now=1000))
        self.assertFalse(proof_valid(p, replace(staging, match="https://staging.example.test/v2"), now=1000))
        self.assertFalse(proof_valid(p, replace(staging, ownership=Ownership("dns", TOKEN)), now=1000))
        self.assertFalse(proof_valid(p, replace(staging, ownership=None), now=1000))
        self.assertFalse(proof_valid(None, staging, now=1000))
        failed = check(staging, fetch=lambda u: b"nope", clock=lambda: 1000)
        self.assertFalse(proof_valid(failed, staging, now=1000))

    def test_proof_round_trips_through_json(self):
        p = check(staging, fetch=lambda u: b"deep-qa-example-token", clock=lambda: 1000)
        self.assertEqual(Proof.from_json(json.loads(json.dumps(p.to_json()))), p)
        for bad in [None, [], {}, dict(p.to_json(), ok="yes"), dict(p.to_json(), checked_at=True),
                    dict(p.to_json(), checked_at=float("nan")), dict(p.to_json(), match=3),
                    dict(p.to_json(), checked_at=10 ** 400)]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                Proof.from_json(bad)

    def test_redirects_to_another_origin_are_not_followed(self):
        class Token(Quiet):
            def do_GET(self):
                body = TOKEN.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        far = serve(self, Token)

        class Redirect(Quiet):
            def do_GET(self):
                if self.path == "/.well-known/deep-qa.txt":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/.well-known/deep-qa.txt" % far)
                elif self.path == "/moved":
                    self.send_response(302)
                    self.send_header("Location", "/final")
                else:
                    body = TOKEN.encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_header("Content-Length", "0")
                self.end_headers()
        near = serve(self, Redirect)
        self.assertEqual(fetch_url("http://127.0.0.1:%d/.well-known/deep-qa.txt" % far), TOKEN.encode())
        with self.assertRaises(OSError):
            fetch_url("http://127.0.0.1:%d/.well-known/deep-qa.txt" % near)
        self.assertEqual(fetch_url("http://127.0.0.1:%d/moved" % near), TOKEN.encode())   # same origin is fine

    def test_fetch_url_ignores_the_proxies_of_the_environment(self):        # fw-remote: sec-remote-machines-I2 (a proxy that a Compose default smuggled into the environment must not see the check)
        class Token(Quiet):
            def do_GET(self):
                body = TOKEN.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        port = serve(self, Token)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        self.addCleanup(dead.close)
        refused = "http://127.0.0.1:%d" % dead.getsockname()[1]            # bound and never listening: a connection through it fails
        with mock.patch.dict(os.environ, {"http_proxy": refused, "HTTP_PROXY": refused, "https_proxy": refused, "all_proxy": refused, "no_proxy": "", "NO_PROXY": ""}):
            self.assertEqual(fetch_url("http://127.0.0.1:%d/.well-known/deep-qa.txt" % port, timeout=3), TOKEN.encode())

    def test_fetch_url_refuses_other_schemes(self):
        for url in ["file:///tmp/outside.txt", "ftp://ftp.example.test/x", "data:text/plain,hi", "gopher://x.example.test/"]:
            with self.assertRaises(OSError, msg=url):
                fetch_url(url)

    def test_fetch_url_turns_malformed_urls_and_garbled_replies_into_oserror(self):
        class Garbage(Quiet):
            def do_GET(self):
                self.wfile.write(b"this is not http\r\n\r\n")
        port = serve(self, Garbage)
        with self.assertRaises(OSError):
            fetch_url("http://127.0.0.1:%d/" % port, timeout=2)
        for url in ["http://[::1/x", "https://" + "a" * 70 + ".example.test/"]:
            with self.assertRaises(OSError, msg=url):
                fetch_url(url, timeout=1)

    def test_fetch_url_reads_at_most_the_limit_and_raises_on_http_errors(self):
        class Big(Quiet):
            def do_GET(self):
                if self.path == "/missing":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", "5000")
                self.end_headers()
                self.wfile.write(b"x" * 5000)
        port = serve(self, Big)
        self.assertEqual(len(fetch_url("http://127.0.0.1:%d/" % port, limit=10)), 10)
        self.assertEqual(len(fetch_url("http://127.0.0.1:%d/" % port)), 5000)
        with self.assertRaises(OSError):
            fetch_url("http://127.0.0.1:%d/missing" % port)

    def test_fetch_url_times_out(self):
        release = threading.Event()

        class Hang(Quiet):
            def do_GET(self):
                release.wait(10)
        self.addCleanup(release.set)
        port = serve(self, Hang)
        self.addCleanup(release.set)                     # runs before the server stops
        with self.assertRaises(OSError):
            fetch_url("http://127.0.0.1:%d/" % port, timeout=0.3)

    def test_resolve_txt_without_dig_or_nslookup_is_unavailable(self):
        saved = ownership.shutil.which
        ownership.shutil.which = lambda name: None
        try:
            with self.assertRaises(OwnershipUnavailable):
                ownership.resolve_txt("_deep-qa.shop.example.test")
        finally:
            ownership.shutil.which = saved


class ProofCache(unittest.TestCase):
    def path(self):
        return make_project(self, {}) / ".deep-qa" / "cache" / "ownership.json"

    def proof(self, tid="staging", ok=True):
        return Proof(tid, "well-known", ok, 1000.0, "https://staging.example.test/api", "0" * 64, "found")

    def test_save_then_load(self):
        p = self.path()
        self.assertEqual(load_proofs(p), {})
        save_proof(p, self.proof("staging"))
        save_proof(p, self.proof("prod", ok=False))
        save_proof(p, replace(self.proof("staging"), detail="again"))
        loaded = load_proofs(p)
        self.assertEqual(sorted(loaded), ["prod", "staging"])
        self.assertEqual((loaded["staging"].detail, loaded["prod"].ok), ("again", False))
        self.assertEqual([f.name for f in p.parent.iterdir() if f.name.endswith(".tmp")], [])

    def test_an_unusable_cache_is_empty_and_gets_overwritten(self):
        p = self.path()
        p.parent.mkdir(parents=True)
        for raw in [b"not json", b"[]", b'"x"', b"\xff\xfe", b"[" * 100000, b" " * 2000000 + b"{}"]:
            p.write_bytes(raw)
            self.assertEqual(load_proofs(p), {}, raw[:20])
        save_proof(p, self.proof())
        self.assertEqual(list(load_proofs(p)), ["staging"])

    def test_bad_entries_are_skipped_good_ones_kept(self):
        p = self.path()
        save_proof(p, self.proof("good"))
        data = json.loads(p.read_text())
        data["wrong-shape"] = [1]
        data["Bad Key"] = data["good"]
        data["other"] = data["good"]                          # key differs from its target_id
        data["broken"] = dict(data["good"], ok="yes", target_id="broken")
        p.write_text(json.dumps(data))
        self.assertEqual(list(load_proofs(p)), ["good"])

    def test_an_integer_too_large_for_a_float_is_a_bad_entry_not_a_crash(self):
        p = self.path()
        save_proof(p, self.proof("good"))
        data = json.loads(p.read_text())
        data["huge"] = dict(data["good"], target_id="huge", checked_at=10 ** 400)
        p.write_text(json.dumps(data))
        self.assertEqual(list(load_proofs(p)), ["good"])
        save_proof(p, self.proof("later"))                    # read-modify-write survives it
        self.assertEqual(sorted(load_proofs(p)), ["good", "later"])

    def test_hostile_target_id_is_refused(self):
        p = self.path()
        with self.assertRaises(ValueError):
            save_proof(p, self.proof("../x"))
        self.assertFalse(p.exists())

    def test_parallel_saves_lose_nothing(self):
        p = self.path()
        code = ("import ownership,sys; from pathlib import Path; "
                "ownership.save_proof(Path(sys.argv[1]), ownership.Proof('t' + sys.argv[2], 'dns', True, 1.0, 'm', 's', 'd'))")
        env = dict(os.environ, PYTHONPATH=str(GUARD))
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(p), str(n)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(6)]
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode())
        self.assertEqual(sorted(load_proofs(p)), ["t%d" % n for n in range(6)])


if __name__ == "__main__":
    unittest.main()
