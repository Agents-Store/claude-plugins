"""`cmdkit`: the pieces every command wrapper shares."""
from __future__ import annotations

import argparse
import io
import os
import signal
import time
from unittest import mock

from helpers import *  # noqa: F401,F403
import cmdkit
import paths


class FileArg(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"spec/api.json": "{}", "big.json": "x" * 100, "bad name.json": "{}"})

    def test_a_file_inside_the_project_is_taken(self):
        for given in ("spec/api.json", "./spec/../spec/api.json", str(self.root / "spec/api.json")):
            self.assertEqual(cmdkit.file_arg(self.root, given, "--spec", 50), (self.root / "spec/api.json").resolve(), given)

    def test_a_file_outside_the_project_is_a_usage_error_that_says_why(self):
        outside = make_project(self, {"o.json": "{}"})
        (self.root / "link.json").symlink_to(outside / "o.json")
        for given in (str(outside / "o.json"), "../" + outside.name + "/o.json", "link.json"):                  # files this test made
            with self.assertRaises(cmdkit.Stop, msg=given) as raised:
                cmdkit.file_arg(self.root, given, "--spec", 50)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("outside the project", raised.exception.message)

    def test_a_missing_folder_or_big_file_is_refused(self):
        for given, text in (("nope.json", "is not a file"), ("spec", "is not a file"), ("big.json", "larger than")):
            with self.assertRaises(cmdkit.Stop, msg=given) as raised:
                cmdkit.file_arg(self.root, given, "--spec", 50)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn(text, raised.exception.message)

    def test_the_container_name(self):
        self.assertEqual(cmdkit.container_name(self.root / "spec/api.json", "--spec"), "api.json")
        with self.assertRaises(cmdkit.Stop):
            cmdkit.container_name(self.root / "bad name.json", "--spec")


class Urls(unittest.TestCase):
    def test_a_plain_url_is_split_and_the_default_port_left_out(self):
        self.assertEqual(cmdkit.split_url("http://Shop.Example.test:80/a/b", "u"), ("http", "shop.example.test", None, "/a/b"))
        self.assertEqual(cmdkit.split_url("https://shop.example.test:443", "u"), ("https", "shop.example.test", None, "/"))
        self.assertEqual(cmdkit.split_url("http://203.0.113.5:8080/x", "u"), ("http", "203.0.113.5", 8080, "/x"))
        self.assertEqual(cmdkit.show_url("http", "shop.example.test", 8080, "/a"), "http://shop.example.test:8080/a")

    def test_a_query_is_kept_only_when_asked_for(self):
        self.assertEqual(cmdkit.split_url("http://shop.example.test/s?q=a&b=%27", "u", query=True),
                         ("http", "shop.example.test", None, "/s?q=a&b=%27"))
        for refused in ("http://shop.example.test/s?q=a", "http://shop.example.test/?"):
            with self.assertRaises(ValueError, msg=refused):
                cmdkit.split_url(refused, "u")

    def test_what_a_plan_a_list_or_a_command_line_could_not_carry_is_refused(self):
        for bad in ("", "shop.example.test", "ftp://shop.example.test/", "http://u:p@shop.example.test/", "http://shop.example.test/#x",
                    "http://", "http://shop.example.test/a b", 'http://shop.example.test/"', "http://shop.example.test/\\x",
                    "http://shop.example.test/\n- x", "http://shop.example.test:99999/", "http://exa_mple.test/", None, 7,
                    "http://shop.example.test/?q=\"x", "http://shop.example.test/?q=a b", "http://shop.example.test/?q=<x>"):
            for query in (False, True):
                with self.assertRaises(ValueError, msg=(bad, query)):
                    cmdkit.split_url(bad, "u", query=query)

    def test_origin_and_same_origin(self):
        self.assertEqual(cmdkit.origin_of("http://shop.example.test/a", "u"), ("http", "shop.example.test", 80))
        self.assertEqual(cmdkit.origin_of("https://shop.example.test:8443/a?x=1", "u", query=True), ("https", "shop.example.test", 8443))
        target = "http://shop.example.test/"
        self.assertEqual(cmdkit.same_origin("http://shop.example.test:80/spec.json", target, "u"), "http://shop.example.test/spec.json")
        self.assertEqual(cmdkit.same_origin("http://shop.example.test/p?id=1", target, "u", query=True), "http://shop.example.test/p?id=1")
        for other in ("https://shop.example.test/x", "http://shop.example.test:8080/x", "http://prod.example.test/x"):
            with self.assertRaises(ValueError, msg=other):
                cmdkit.same_origin(other, target, "u")

    def test_a_proxy_is_http_host_and_port(self):
        self.assertEqual(cmdkit.proxy_parts("http://qa-x-egress:3128"), ("qa-x-egress", 3128))
        self.assertEqual(cmdkit.proxy_parts("http://qa-x-egress:3128/"), ("qa-x-egress", 3128))
        for bad in ("qa-x-egress:3128", "http://qa-x-egress", "http://u:p@qa-x-egress:3128", "http://a b:3128", "socks5://x:1080",
                    "http://x:3128/path", "http://x:3128?q=1", "http://x:3128#f"):
            with self.assertRaises(ValueError, msg=bad):
                cmdkit.proxy_parts(bad)


class Skeleton(unittest.TestCase):
    def parser(self, func):
        def build():
            p = argparse.ArgumentParser()
            p.add_argument("--root")
            p.set_defaults(func=func)
            return p
        return build

    def run_main(self, func, *args, extra=None):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            code = cmdkit.run_main(self.parser(func), list(args), extra)
        return code, err.getvalue()

    def test_every_failure_has_its_exit_code(self):
        root = make_project(self, {})
        (root / ".deep-qa").mkdir()

        class Mine(Exception):
            pass

        def boom(exc):
            def func(args, root, environ):
                raise exc
            return func
        self.assertEqual(self.run_main(lambda a, r, e: 0, "--root", str(root))[0], 0)
        self.assertEqual(self.run_main(boom(cmdkit.Stop(4, "no")), "--root", str(root)), (4, "no\n"))
        self.assertEqual(self.run_main(boom(ValueError("v")), "--root", str(root))[0], 2)
        self.assertEqual(self.run_main(boom(OSError()), "--root", str(root))[0], 5)
        self.assertEqual(self.run_main(boom(Mine("m")), "--root", str(root), extra={Mine: 4})[0], 4)
        with self.assertRaises(Mine):
            self.run_main(boom(Mine("m")), "--root", str(root))
        self.assertEqual(self.run_main(lambda a, r, e: 0, "--root", str(root / "missing"))[0], 2)
        self.assertEqual(cmdkit.run_main(self.parser(lambda a, r, e: 0), ["--bogus"]), 2)

    def test_the_scrub_is_active_inside_the_command(self):
        import secrets_scrub
        root = make_project(self, {})
        seen = []

        def func(args, root, environ):
            seen.append(secrets_scrub.scrub("password=abcdef123456"))
            return 0
        self.assertEqual(self.run_main(func, "--root", str(root))[0], 0)
        self.assertEqual(seen, ["password=***"])


class Signals(unittest.TestCase):
    """A command that is told to stop (SIGTERM, SIGHUP) unwinds like one that raised, so its private files go (fix round 1, item 5)."""

    def parser(self, func):
        def build():
            p = argparse.ArgumentParser()
            p.add_argument("--root")
            p.set_defaults(func=func)
            return p
        return build

    def test_sigterm_and_sighup_remove_the_private_file_and_exit_with_the_signals_code(self):
        import secret_file
        root = make_project(self, {})
        for number in (signal.SIGTERM, signal.SIGHUP):
            seen = {}

            def func(args, root, environ, number=number):
                with secret_file.private_file(b"NAME=value\n", suffix=".env") as path:
                    seen["path"] = path
                    os.kill(os.getpid(), number)
                    time.sleep(5)                                  # not reached: the handler raised in the main thread
                    seen["after"] = True
                return 0
            with mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    cmdkit.run_main(self.parser(func), ["--root", str(root)])
            self.assertEqual(raised.exception.code, 128 + int(number), number)
            self.assertNotIn("after", seen)
            self.assertFalse(seen["path"].exists(), number)                     # the 0600 file is gone
            self.assertFalse(seen["path"].parent.exists(), number)

    def test_the_handlers_are_the_callers_again_when_the_command_ends(self):
        root = make_project(self, {})
        before = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP)}
        self.assertEqual(cmdkit.run_main(self.parser(lambda a, r, e: 0), ["--root", str(root)]), 0)
        for number, handler in before.items():
            self.assertEqual(signal.getsignal(number), handler)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cmdkit.run_main(self.parser(lambda a, r, e: 0), ["--root", str(root / "missing")]), 2)
        for number, handler in before.items():
            self.assertEqual(signal.getsignal(number), handler)

    def test_a_thread_that_is_not_the_main_one_runs_the_command_without_handlers(self):
        import threading
        root = make_project(self, {})
        result = []
        thread = threading.Thread(target=lambda: result.append(cmdkit.run_main(self.parser(lambda a, r, e: 0), ["--root", str(root)])))
        thread.start()
        thread.join()
        self.assertEqual(result, [0])                 # `signal.signal` is refused outside the main thread: no handler, no failure


class UnwindEdges(unittest.TestCase):
    """Plan 4 task 1 (A3): two edges of the handler swap."""

    def test_unwind_restores_default_when_the_saved_handler_is_none(self):
        calls = []

        def fake(number, handler):
            calls.append((number, handler))
            return None                                     # what `signal.signal` returns for a handler that was installed from C

        with mock.patch.object(cmdkit.signal, "signal", fake):
            with cmdkit.unwind_on_signals():
                installed = len(calls)
        self.assertEqual(installed, 2)
        self.assertEqual(calls[installed:], [(signal.SIGTERM, signal.SIG_DFL), (signal.SIGHUP, signal.SIG_DFL)])

    def test_a_second_signal_during_unwinding_is_deferred(self):
        done = []
        before = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP)}
        with self.assertRaises(SystemExit) as raised:
            with cmdkit.unwind_on_signals():
                try:
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(5)                           # not reached: the handler raised in the main thread
                finally:
                    os.kill(os.getpid(), signal.SIGHUP)     # a second signal while the first one unwinds
                    time.sleep(0.05)                        # the handler answered it, and the cleanup goes on
                    done.append("cleanup")
        self.assertEqual(raised.exception.code, 128 + int(signal.SIGTERM))      # the first signal decides the exit code
        self.assertEqual(done, ["cleanup"])
        for number, handler in before.items():
            self.assertEqual(signal.getsignal(number), handler)


class Folders(unittest.TestCase):
    def test_need_run_and_numbered_folders(self):
        root = make_project(self, {})
        run = "20261209-101500-abcd"
        (root / ".deep-qa/runs" / run).mkdir(parents=True)
        self.assertEqual(cmdkit.need_run(root, run), root / ".deep-qa/runs" / run)
        for bad in ("../x", "nope", "20261209-101500-ffff"):
            with self.assertRaises(cmdkit.Stop, msg=bad) as raised:
                cmdkit.need_run(root, bad)
            self.assertEqual(raised.exception.code, 2)
        base = root / "base"
        self.assertEqual(cmdkit.out_dir(base, False)[0], 1)
        self.assertFalse(base.exists())
        self.assertEqual(cmdkit.out_dir(base, True), (1, base / "1"))
        self.assertEqual(cmdkit.out_dir(base, True)[0], 2)
        (base / "x").mkdir()
        self.assertEqual(cmdkit.out_dir(base, True)[0], 3)


class DropWrapperFolder(unittest.TestCase):
    ALLOWED = ("invocation.json", "schemathesis.toml", "in")

    def setUp(self):
        self.root = make_project(self, {"keep/other.txt": "x"})
        self.folder = self.root / "base" / "1"
        self.folder.mkdir(parents=True)

    def test_a_folder_of_only_the_wrappers_own_entries_goes(self):
        (self.folder / "invocation.json").write_text("{}")
        (self.folder / "schemathesis.toml").write_text("")
        (self.folder / "in").mkdir()
        (self.folder / "in" / "a.hurl").write_text("GET http://x")
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)
        self.assertFalse(self.folder.exists())
        self.assertTrue((self.root / "base").is_dir())                       # only the one folder
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)                # gone already: nothing to say

    def test_any_other_entry_keeps_the_whole_folder_as_it_is(self):
        (self.folder / "invocation.json").write_text("{}")
        (self.folder / "report.json").write_text("{}")
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["invocation.json", "report.json"])

    def test_a_link_or_a_nested_folder_in_an_allowed_name_is_left_alone(self):
        (self.folder / "in").symlink_to(self.root / "keep", target_is_directory=True)
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)
        self.assertTrue((self.folder / "in").is_symlink())
        self.assertTrue((self.root / "keep/other.txt").is_file())
        (self.folder / "in").unlink()
        (self.folder / "in").mkdir()
        (self.folder / "in" / "deeper").mkdir()
        (self.folder / "invocation.json").write_text("{}")
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)
        self.assertTrue((self.folder / "invocation.json").is_file())          # nothing is removed unless all of it can go
        (self.folder / "invocation.json").unlink()
        (self.folder / "invocation.json").symlink_to(self.root / "keep/other.txt")
        (self.folder / "in" / "deeper").rmdir()
        cmdkit.drop_wrapper_folder(self.folder, self.ALLOWED)
        self.assertTrue((self.folder / "invocation.json").is_symlink())
        self.assertEqual((self.root / "keep/other.txt").read_text(), "x")


if __name__ == "__main__":
    unittest.main()
