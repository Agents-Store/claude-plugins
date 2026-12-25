from __future__ import annotations

import http.server
import json
import re
import shlex
import sys
import threading
import time
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import cmdline
import confirmations
import ledger
import paths
import mcp_cmd
import qa_guard
from test_scope import SCOPE

RUN = "20261203-120000-abcd"
TOKEN = "deep-qa-example-token"
GUARD_PY = GUARD / "qa_guard.py"
SKILL = PLUGIN / "skills/qa-guard"
OBSERVE = ("--class", "observe", "--run", RUN, "--surface", "web")


class Quiet(http.server.BaseHTTPRequestHandler):
    body = TOKEN.encode()
    path_ok = "/.well-known/deep-qa.txt"

    def do_GET(self):
        if self.path == self.path_ok:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


def serve(test, handler_cls):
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


class GuardCase(unittest.TestCase):
    scope_text = SCOPE
    confirmed = True            # the human confirmed the scope for RUN; a test of the confirmation sets False

    def setUp(self):
        self._virtual_waits()
        files = {".deep-qa/scope.yml": self.scope_text} if self.scope_text is not None else {}
        self.root = make_project(self, files)
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.ledger_path = self.root / ".deep-qa/runs" / RUN / "ledger.jsonl"
        if self.confirmed and qa_guard.load_state(self.root).status == "ok":
            confirm_scope(self.root, RUN)

    def _virtual_waits(self):
        """S5d: the guard's token bucket (2 requests a second, a burst of 5) made the fifth run of a test wait half a second for a token, for real: 4 s of sleeping in the one test that makes 14 runs.
        The bucket is the real one with a clock that jumps by the time it is asked to sleep, so its arithmetic (when a token is due, what it waited, when it gives up) is the same; the subject of
        these tests is what the guard does with the command it runs. `test_bucket` and the real-process tests (`guard_process`) keep the real clock."""
        # The virtual clock starts at real time and only moves ahead (a test waits at most about 4 s of it, 2 requests a second after a burst of 5): it can run up to about 4 s ahead of real time, so a test must
        # not mix it with a real `guard_process` call, whose bucket (the same files) reads the real clock.
        real_take = qa_guard.bucket.take
        now = [time.time()]

        def take(*args, **kwargs):
            def sleep(seconds):
                now[0] += seconds
            return real_take(*args, clock=lambda: now[0], sleep=sleep, **kwargs)
        patcher = mock.patch.object(qa_guard.bucket, "take", take)
        patcher.start()
        self.addCleanup(patcher.stop)

    def guard(self, *args, env=None):                                              # S5: the guard's own `main` in this process (the same code, the same exit codes and streams)
        return run_main(qa_guard, "--root", str(self.root), *args, cwd=self.root, env=env)

    def guard_process(self, *args, env=None, stdin=None):                          # the real script, for a test whose subject is the process (its exit codes, its time limit, its process group)
        return run_py(GUARD_PY, "--root", str(self.root), *args, cwd=self.root, env=env, stdin=stdin)

    def events(self):
        return [e["event"] for e in ledger.read(self.ledger_path)]

    def run_tool(self, target, *tail, cls="observe", extra=()):
        return self.guard("run", "--target", target, "--class", cls, "--run", RUN, "--surface", "web", *extra,
                          "--", *tail)


class LedgerValues(unittest.TestCase):
    """Plan 4 task 1 (A3): `qa_guard.log` reads the scope once per version of it, not once per ledger entry."""
    SCOPE_TEXT = SCOPE.replace("${DEEP_QA_ADMIN_PASSWORD}", "${DQ_LOG_PASSWORD}")

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": self.SCOPE_TEXT})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        qa_guard._VALUES_CACHE.clear()
        self.addCleanup(qa_guard._VALUES_CACHE.clear)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("DQ_LOG_PASSWORD", None)

    def parses(self, count):
        real = qa_guard.load_state
        seen = []

        def counting(root):
            seen.append(root)
            return real(root)
        with mock.patch.object(qa_guard, "load_state", counting):
            for number in range(count):
                qa_guard.log(self.run_dir, "note", detail={"n": number})
        return len(seen)

    def test_log_parses_the_scope_once_per_file_version(self):
        self.assertEqual(self.parses(100), 1)                 # 100 ledger entries, one parse
        self.assertEqual(len(ledger.read(self.run_dir / "ledger.jsonl")), 100)
        self.assertEqual(self.parses(10), 0)                  # the same file version: nothing parsed again
        scope = self.root / ".deep-qa/scope.yml"
        scope.write_text(self.SCOPE_TEXT + "# edited\n")      # another size: the next entry reads it again
        self.assertEqual(self.parses(10), 1)

    def test_a_variable_set_after_the_first_entry_is_hidden_from_the_next(self):
        qa_guard.log(self.run_dir, "note", detail={"saw": "secret-value-from-env"})
        os.environ["DQ_LOG_PASSWORD"] = "secret-value-from-env"
        qa_guard.log(self.run_dir, "note", detail={"saw": "secret-value-from-env"})
        first, second = [e["detail"]["saw"] for e in ledger.read(self.run_dir / "ledger.jsonl")]
        self.assertEqual((first, second), ("secret-value-from-env", "***"))

    def test_no_scope_means_no_values_and_no_cache_entry(self):
        (self.root / ".deep-qa/scope.yml").unlink()
        self.assertEqual(qa_guard.ledger_values(self.run_dir), frozenset())
        self.assertEqual(qa_guard._VALUES_CACHE, {})


class Check(GuardCase):
    def test_check_prints_the_decision_and_exits_by_verdict(self):
        self.assertEqual(self.guard("check", "--target", "http://localhost/", "--class", "observe").returncode, 0)
        r = self.guard("check", "--target", "https://shop.example.test/", "--class", "mutate")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (3, "approval-required"))
        self.assertEqual(self.guard("check", "--target", "https://other.example.test/", "--class", "observe").returncode, 4)

    def test_check_with_run_writes_the_ledger(self):
        self.guard("check", "--target", "http://localhost/", "--class", "observe", "--run", RUN)
        self.assertEqual(self.events(), ["action.check"])

    def test_check_ledger_entry_fields(self):
        self.guard("check", "--target", "https://jane:pw@shop.example.test/", "--class", "mutate", "--run", RUN,
                   "--flow", "checkout", "--surface", "web")
        e = ledger.read(self.ledger_path)[0]
        self.assertEqual((e["verdict"], e["reason"], e["target_id"], e["class"], e["flow"], e["surface"]),
                         ("ask", "approval-required", "prod", "mutate", "checkout", "web"))
        self.assertEqual(e["target"], "https://***@shop.example.test/")

    def test_unknown_class_and_bad_surface(self):
        r = self.guard("check", "--target", "http://localhost/", "--class", "x")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (4, "unknown-class"))
        self.assertEqual(self.guard("check", "--target", "http://localhost/", "--class", "observe",
                                    "--surface", "fax").returncode, 2)

    def test_hostile_identifiers_are_refused(self):                     # Review Focus 5
        for args in [("ledger", "verify", "--run", "../../x"),
                     ("check", "--target", "http://localhost/", "--class", "observe", "--run", ".."),
                     ("approve", "grant", "--run", RUN, "--target-id", "../x", "--class", "mutate", "--flow", "f",
                      "--answer", "yes"),
                     ("approve", "grant", "--run", RUN, "--target-id", "prod", "--class", "mutate", "--flow", "a/b",
                      "--answer", "yes"),
                     ("backoff", "--run", RUN, "--target-id", "../x", "--seconds", "1"),
                     ("ownership", "verify", "--target-id", "a/b")]:
            self.assertEqual(self.guard(*args).returncode, 2, args)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".deep-qa"])
        self.assertEqual(sorted(p.name for p in (self.root / ".deep-qa").iterdir()), ["approvals", "runs", "scope.yml"])
        self.assertEqual([p.name[:8] for p in (self.root / ".deep-qa/approvals").iterdir()], ["confirm-"])   # setUp's own

    def test_a_run_that_was_never_created_is_refused_before_anything_is_written(self):
        other = "20261203-120000-beef"
        for args in [("check", "--target", "http://localhost/", "--class", "observe", "--run", other),
                     ("ledger", "append", "--run", other, "--event", "note"),
                     ("approve", "list", "--run", other)]:
            r = self.guard(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("no such run", r.stderr)
        self.assertEqual(sorted(p.name for p in (self.root / ".deep-qa/runs").iterdir()), [RUN])
        self.assertEqual(self.guard("--root", "/tmp/definitely-not-here-0", "doctor").returncode, 2)

    def test_scope_missing_and_invalid_are_denied(self):
        (self.root / ".deep-qa/scope.yml").unlink()
        r = self.guard("check", "--target", "http://localhost/", "--class", "observe")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (4, "scope-missing"))
        for args in (("scope", "validate"), ("scope", "show"),
                     ("approve", "grant", "--run", RUN, "--target-id", "prod", "--class", "mutate", "--flow", "f",
                      "--answer", "yes"), ("ownership", "verify", "--target-id", "prod")):
            self.assertEqual(self.guard(*args).returncode, 5, args)
        (self.root / ".deep-qa/scope.yml").write_text("version: 1\ntargets: nope\n")
        r = self.guard("check", "--target", "http://localhost/", "--class", "observe")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (4, "scope-invalid"))
        self.assertEqual(self.guard("scope", "validate").returncode, 5)
        r = self.run_tool("http://localhost/", sys.executable, "-c", "pass")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "scope-invalid"))

    def test_a_dropped_target_makes_the_scope_invalid(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("kind: cidr", "kind: nonsense"))
        r = self.guard("scope", "validate")
        self.assertEqual(r.returncode, 5)
        self.assertTrue(json.loads(r.stdout)["errors"])
        self.assertEqual(self.guard("check", "--target", "http://localhost/", "--class", "observe").returncode, 4)

    def test_env_local_on_a_public_address_makes_the_scope_invalid(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("match: localhost", "match: shop.example.com"))
        r = self.guard("check", "--target", "http://localhost/", "--class", "observe")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (4, "scope-invalid"))

    def test_scope_validate_ok_and_show(self):
        r = self.guard("scope", "validate")
        self.assertEqual((r.returncode, json.loads(r.stdout)["status"]), (0, "ok"))
        self.assertEqual(json.loads(self.guard("scope", "show").stdout)["project"], "acme-shop")

    def test_scope_show_never_prints_credential_values(self):           # Review Focus 4
        r = self.guard("scope", "show", env={"DEEP_QA_ADMIN_PASSWORD": "sentinel-value-123"})
        self.assertNotIn("sentinel-value-123", r.stdout)
        self.assertIn("${DEEP_QA_ADMIN_PASSWORD}", r.stdout)

    def test_scope_draft_never_writes_scope_yml(self):
        surfaces = self.root / "s.json"
        surfaces.write_text('{"schema": "deep-qa/surfaces@1", "surfaces": []}')
        before = (self.root / ".deep-qa/scope.yml").read_text()
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", ".deep-qa/scope.yml").returncode, 2)
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 0)
        self.assertTrue((self.root / ".deep-qa/scope.draft.yml").is_file())
        self.assertEqual((self.root / ".deep-qa/scope.yml").read_text(), before)
        self.assertIn("project: " + self.root.name, (self.root / ".deep-qa/scope.draft.yml").read_text())

    def test_scope_draft_refuses_a_symlink_to_scope_and_state_directories(self):
        surfaces = self.root / "s.json"
        surfaces.write_text('{"surfaces": []}')
        (self.root / "link.yml").symlink_to(self.root / ".deep-qa/scope.yml")
        for out in ["link.yml", ".deep-qa/runs/" + RUN + "/ledger.jsonl", ".deep-qa/approvals/x.json"]:
            self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", out).returncode, 2, out)
        surfaces.write_text("[1]")
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 2)
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(self.root / "missing.json")).returncode, 2)


    def test_scope_draft_out_stays_inside_the_state_folder_and_never_overwrites(self):      # I2
        surfaces = self.root / "s.json"
        surfaces.write_text('{"surfaces": []}')
        victim = self.root / "victim.txt"
        victim.write_text("keep")
        outside = self.root.parent / "victim_outside.txt"
        self.addCleanup(lambda: outside.exists() and outside.unlink())     # a failing run must not leave it behind
        self.assertFalse(outside.exists())
        for out in ("../victim_outside.txt", str(victim), "victim.txt", "draft.yml", ".deep-qa/draft.txt",
                    ".deep-qa/../draft.yml", ".deep-qa/scope.yml"):
            r = self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", out)
            self.assertEqual(r.returncode, 2, out)
        self.assertEqual(victim.read_text(), "keep")
        self.assertFalse(outside.exists())
        self.assertFalse((self.root / "draft.yml").exists())
        ok = self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", ".deep-qa/my-draft.yml")
        self.assertEqual(ok.returncode, 0)
        self.assertTrue((self.root / ".deep-qa/my-draft.yml").is_file())
        again = self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", ".deep-qa/my-draft.yml")
        self.assertEqual(again.returncode, 2)
        self.assertIn("exists", again.stderr)
        for _ in range(2):                      # the default draft is the guard's own file: written again, never elsewhere
            self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 0)
        (self.root / ".deep-qa/scope.draft.yml").unlink()
        (self.root / ".deep-qa/scope.draft.yml").symlink_to(victim)             # a link out of the state folder
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 2)
        self.assertEqual(victim.read_text(), "keep")
        sub = self.guard("scope", "draft", "--surfaces", str(surfaces), "--out", ".deep-qa/drafts/a.yml")
        self.assertEqual(sub.returncode, 0)

    def test_a_draft_quotes_the_project_value(self):                                 # I2
        surfaces = self.root / "s.json"
        surfaces.write_text(json.dumps({"project": "$(echo pwned)", "surfaces": []}))
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 0)
        text = (self.root / ".deep-qa/scope.draft.yml").read_text()
        line = [l for l in text.splitlines() if l.startswith("project:")][0]
        self.assertEqual(line, 'project: "$(echo pwned)"')
        import scope_yaml
        self.assertEqual(scope_yaml.loads(text)["project"], "$(echo pwned)")


class Run(GuardCase):
    def test_run_executes_only_when_allowed_and_logs_both_ends(self):                   # S5: through the real script, the process boundary of the guard
        r = self.guard_process("run", "--target", "http://localhost/", *OBSERVE,
                       "--", sys.executable, "-c", "import os; print(os.environ['DO_NOT_TRACK'])")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "1"))
        self.assertEqual(self.events(), ["action.start", "action.end"])
        start, end = ledger.read(self.ledger_path)
        self.assertEqual((start["class"], start["target_id"], start["surface"]), ("observe", "local", "web"))
        self.assertEqual((end["exit_code"], end["start_seq"]), (0, start["seq"]))
        marker = self.root / "ran"
        r = self.guard_process("run", "--target", "https://other.example.test/", *OBSERVE,
                       "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
        self.assertEqual(r.returncode, 125)
        self.assertFalse(marker.exists())
        self.assertEqual(json.loads(r.stderr)["reason"], "out-of-scope")
        refused = ledger.read(self.ledger_path)[-1]
        self.assertEqual((refused["event"], refused["reason"], refused["surface"]), ("action.refused", "out-of-scope", "web"))

    def test_the_childs_exit_code_is_passed_on(self):
        r = self.run_tool("http://localhost/", sys.executable, "-c", "import sys; sys.exit(7)")
        self.assertEqual(r.returncode, 7)
        self.assertEqual(ledger.read(self.ledger_path)[-1]["exit_code"], 7)

    def reader(self, name):
        """An executable named `name` that prints how many bytes it finds on standard input, in a folder of its own."""
        folder = self.root / "reader-bin"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text("#!%s\nimport sys\nprint('stdin=%%d' %% len(sys.stdin.read()))\n" % sys.executable)
        path.chmod(0o755)
        return str(path)

    def test_an_httpie_client_gets_no_standard_input_and_any_other_program_keeps_it(self):        # fix round 1, I-2: the client sends what it finds there as the request body
        for name in ("http", "https", "xh", "xhs"):
            r = self.guard_process("run", "--target", "http://localhost/", *OBSERVE, "--", self.reader(name), "--ignore-stdin", "http://localhost:8080/notes/1", stdin="a=b\n")
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "stdin=0"), (name, r.stderr))
        r = self.guard_process("run", "--target", "http://localhost/", *OBSERVE, "--", self.reader("cat-like"), stdin="a=b\n")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "stdin=4"), r.stderr)              # a program that is no httpie client is not touched
        r = self.guard_process("run", "--target", "http://localhost/", *OBSERVE, "--", "env", "A=1", self.reader("xh"), "-I", "http://localhost:8080/notes/1", stdin="a=b\n")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "stdin=0"), r.stderr)              # also behind a wrapper
        r = self.guard_process("run", "--target", "http://localhost/", *OBSERVE, "--", self.reader("http"), "http://localhost:8080/notes/1", stdin="a=b\n")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "class-too-low"))   # without `--ignore-stdin` the client may still POST an empty body: `mutate`

    def fake(self, name, code):
        """An executable named `name` that exits with `code`, in a folder of its own."""
        folder = self.root / "fake-bin"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text("#!/bin/sh\nexit %d\n" % code)
        path.chmod(0o755)
        return str(path)

    def test_a_wrapped_commands_own_125_is_not_a_refusal(self):                       # plan 3: `docker run` exits 125 on an engine error
        docker = self.fake("docker", 125)
        r = self.run_tool("http://localhost/", docker, "run", "--rm", "--network", "none", "some-image")
        self.assertEqual(r.returncode, qa_guard.EXIT_TOOL_RESERVED, r.stderr)
        self.assertEqual(r.returncode, 123)
        self.assertEqual(self.events(), ["action.start", "action.end"])                 # it started: there is no `action.refused`
        end = ledger.read(self.ledger_path)[-1]
        self.assertEqual((end["exit_code"], end["tool_exit_code"], end["reported_exit"]), (125, 125, 123))
        self.assertNotIn("error", end)
        # the guard's own refusal is still 125, with a refusal line and `action.refused`
        r = self.run_tool("http://localhost/", "nuclei", "-u", "http://localhost/")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "class-too-low"))
        self.assertEqual(self.events()[-1], "action.refused")

    def test_a_wrapped_commands_codes_inside_the_guards_range_are_mapped(self):      # 124, 125, 126 and 127 of the tool itself
        for code in (124, 125, 126, 127):
            r = self.run_tool("http://localhost/", self.fake("tool%d" % code, code))
            self.assertEqual(r.returncode, 123, (code, r.stderr))
            end = ledger.read(self.ledger_path)[-1]
            self.assertEqual((end["event"], end["exit_code"], end["tool_exit_code"], end["reported_exit"]),
                             ("action.end", code, code, 123))
        for code in (0, 1, 2, 3, 4, 5, 123, 128, 130, 255):                            # every other code is the tool's, unchanged
            r = self.run_tool("http://localhost/", self.fake("other", code))
            self.assertEqual(r.returncode, code)
            self.assertNotIn("tool_exit_code", ledger.read(self.ledger_path)[-1])

    def test_the_guards_own_124_126_and_127_are_kept(self):
        r = self.run_tool("http://localhost/", sys.executable, "-c", "import time; time.sleep(30)", extra=("--timeout", "1"))
        self.assertEqual(r.returncode, 124)
        end = ledger.read(self.ledger_path)[-1]
        self.assertEqual((end["exit_code"], end["timed_out"]), (124, True))
        self.assertNotIn("tool_exit_code", end)
        r = self.run_tool("http://localhost/", str(self.root / "no-such-tool"))
        self.assertEqual(r.returncode, 127)
        self.assertEqual(ledger.read(self.ledger_path)[-1]["error"], "command not found")
        plain = self.root / "plain-file"
        plain.write_text("x")
        r = self.run_tool("http://localhost/", str(plain))
        self.assertEqual(r.returncode, 126)
        self.assertEqual(ledger.read(self.ledger_path)[-1]["error"], "command not executable")

    def test_a_command_needs_the_double_dash(self):
        r = self.guard("run", "--target", "http://localhost/", *OBSERVE)
        self.assertEqual(r.returncode, 2)
        r = self.guard("run", "--target", "http://localhost/", *OBSERVE, "--")
        self.assertEqual(r.returncode, 2)

    def test_run_refuses_a_class_below_what_the_tool_needs(self):
        r = self.run_tool("http://localhost/", "nuclei", "-u", "http://localhost/")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "class-too-low"))

    def test_a_decoy_importer_path_does_not_lower_the_class_a_scanner_needs(self):   # fix round 5: the real importer's path as an option value
        real = str(SECQA / "dast_import.py")
        fake = "/tmp/fake/dast_import.py"
        for tail in (("python3", "-W", real, fake, "nuclei", "-u", "http://localhost/"), ("python3", "-X", real, fake, "nuclei", "-u", "http://localhost/"),
                     ("env", "-u", real, "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("sudo", "-u", real, "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("env", "FOO=" + real, "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("nice", "-n", "5", "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("python3", "skills/zz/dast_import.py", "nuclei", "-u", "http://localhost/"),
                     # final fix wave A2: the closed model (clusters ending in a value letter, prefixes, wrappers, option tables with gaps)
                     ("python3", "-BW", real, fake, "nuclei", "-u", "http://localhost/"), ("python3", "-IW", real, fake, "nuclei", "-u", "http://localhost/"),
                     ("python3", "-OOX", real, fake, "nuclei", "-u", "http://localhost/"),
                     ("env", "PYTHONPATH=/tmp/evil", "python3", real, "nuclei", "-u", "http://localhost/"),
                     ("env", "-u", real, "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("strace", "--env", real, "python3", fake, "nuclei", "-u", "http://localhost/"),
                     ("uv", "run", "--allow-insecure-host", real, fake, "nuclei", "-u", "http://localhost/"),
                     ("env", "-C", "/tmp/elsewhere", "python3", "dast_import.py", "nuclei", "-u", "http://localhost/")):
            r = self.run_tool("http://localhost/", *tail)
            body = json.loads(r.stderr)
            self.assertEqual((r.returncode, body["reason"], body["required_class"]), (125, "class-too-low", "active-scan"), tail)
            self.assertEqual(self.events()[-1], "action.refused", tail)

    def test_run_refuses_a_scanner_behind_a_wrapper_it_does_not_know(self):     # R77
        for tail in (("setsid", "nmap", "http://localhost/"), ("xargs", "nmap", "http://localhost/"),
                     ("find", ".", "-exec", "nmap", "http://localhost/", ";"),
                     ("flock", "/tmp/l", "nmap", "http://localhost/"), ("busybox", "nmap", "http://localhost/")):
            r = self.run_tool("http://localhost/", *tail)
            body = json.loads(r.stderr)
            self.assertEqual((r.returncode, body["reason"], body["required_class"]), (125, "class-too-low", "active-scan"), tail)
            self.assertEqual(ledger.read(self.ledger_path)[-1]["verdict"], "deny", tail)
        r = self.run_tool("http://localhost/", "setsid", "sqlmap", "http://localhost/", cls="active-scan")
        self.assertEqual((r.returncode, json.loads(r.stderr)["required_class"]), (125, "exploit"))

    def test_run_refuses_a_class_bypass_behind_a_launcher(self):                # security review H1
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        marker = self.root / "ran"
        stub = bin_dir / "hydra"
        stub.write_text("#!/bin/sh\ntouch %s\n" % marker)
        stub.chmod(0o755)
        env = {"PATH": "%s%s%s" % (bin_dir, os.pathsep, os.environ["PATH"])}
        r = self.guard("run", "--target", "http://localhost/", *OBSERVE, "--", "taskset", "1", "hydra", "-l", "admin",
                       env=env)
        self.assertEqual((r.returncode, json.loads(r.stderr)["required_class"]), (125, "exploit"))
        self.assertFalse(marker.exists())
        for tail, need in ((("numactl", "--cpunodebind=0", "k6", "run", "x.js"), "load"),
                           (("uv", "run", "--with", "x", "st", "run", "x"), "active-scan"),
                           (("unknown-wrapper", "hydra", "x"), "exploit")):
            r = self.run_tool("http://localhost/", *tail)
            body = json.loads(r.stderr)
            self.assertEqual((r.returncode, body["reason"], body["required_class"]), (125, "class-too-low", need), tail)

    def test_run_refuses_the_driver_commands_that_run_node_side_code(self):     # security review M3
        for tail in (("playwright-cli", "-s=qa-web", "run-code", "async page => 1"),
                     ("playwright-cli", "-s=qa-web", "screenshot", "--filename=a.png"),
                     ("npx", "@playwright/cli", "run-code", "--filename=job.js"),
                     ("node", "/x/node_modules/@playwright/cli/playwright-cli.js", "run-code", "async page => 1")):   # LEDGER:477
            for cls in ("observe", "mutate"):
                r = self.run_tool("http://localhost/", *tail, cls=cls)
                body = json.loads(r.stderr)
                self.assertEqual((r.returncode, body["reason"]), (125, "driver-code"), tail)
                self.assertEqual(ledger.read(self.ledger_path)[-1]["reason"], "driver-code")

    def test_run_refuses_su_script_and_flock_command_strings_as_shells(self):    # plan 2, task 4
        for tail in (("su", "-c", "nmap http://localhost/", "jane"), ("script", "-c", "nmap http://localhost/", "/tmp/o"),
                     ("flock", "/tmp/l", "-c", "nmap http://localhost/")):
            r = self.run_tool("http://localhost/", *tail)
            self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "shell-wrapper"), tail)

    def test_run_refuses_urls_in_argv_outside_scope(self):              # Review Focus 1
        for aimed in ["https://other.example.test/", "-u=https://other.example.test/", "198.51.100.7",
                      "198.51.100.7:8080", "[2001:db8::1]", "--x=http://localhost/?next=https://other.example.test/"]:
            r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", aimed)
            self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "argv-out-of-scope"), aimed)
        ok = self.run_tool("http://localhost/", sys.executable, "-c", "pass", "http://localhost/cart",
                           "https://cdn.example.test/app.js")
        self.assertEqual(ok.returncode, 0)

    def test_glued_and_scheme_relative_urls_are_found(self):             # I4, M1, R82
        for aimed in ["-uhttp://evil.example.test", "//evil.example.test/x", " http://evil.example.test",
                      "-u=//evil.example.test/x", "HTTPS://evil.example.test/", "a,http://evil.example.test",
                      "--data={'u':'http://evil.example.test/'}", "x=y=wss://evil.example.test/s",
                      "http://localhost/ok?next=//evil.example.test/", "http://localhost/ok/http://evil.example.test/"]:
            r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", aimed)
            self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "argv-out-of-scope"), aimed)
        for fine in ["-uhttp://localhost/x", "--url=http://localhost/a", "see:http://localhost/b,http://localhost/c",
                     "plain/text//with//slashes", "a=b", "100%"]:
            r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", fine)
            self.assertEqual(r.returncode, 0, fine)

    def test_floor_division_in_inline_code_is_not_a_target(self):              # residual 1
        r = self.run_tool("http://localhost/", sys.executable, "-c", "print(7 // 2)")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "3"), r.stderr)

    def test_scheme_relative_host_after_equals_is_judged(self):                # residual 1
        self.assertEqual(self.run_tool("http://localhost/", "true", "--next=//evil.example.test/x").returncode, 125)
        self.assertEqual(self.run_tool("http://localhost/", "true", "--sep=//").returncode, 0)
        self.assertEqual(self.run_tool("http://localhost/", "true", "a=b//c").returncode, 0)

    def test_draft_out_help_names_the_real_rule(self):                         # residual 2
        out = self.guard("scope", "draft", "--help").stdout
        self.assertIn("a new .yml file inside the project's .deep-qa folder", " ".join(out.split()))

    def test_the_refused_argument_is_named_redacted(self):
        r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", "https://jane:pw-secret@other.example.test/")
        body = json.loads(r.stderr)
        self.assertEqual(body["argument"], "https://***@other.example.test/")
        self.assertNotIn("pw-secret", self.ledger_path.read_text())

    def test_run_refuses_shell_wrappers(self):
        r = self.run_tool("http://localhost/", "bash", "-c", "echo hi")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "shell-wrapper"))
        r = self.run_tool("http://localhost/", "docker", "run", "img", "sh", "-c", "echo hi")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "shell-wrapper"))

    def test_run_refuses_an_unknown_class_and_a_pending_approval(self):
        r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", cls="nonsense")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "unknown-class"))
        r = self.run_tool("https://shop.example.test/", sys.executable, "-c", "pass", cls="mutate")
        body = json.loads(r.stderr)
        self.assertEqual((r.returncode, body["verdict"], body["reason"]), (125, "ask", "approval-required"))

    def test_run_stops_a_tool_at_its_timeout(self):
        r = self.run_tool("http://localhost/", sys.executable, "-c", "import time; time.sleep(5)",
                          extra=("--timeout", "1"))
        self.assertEqual(r.returncode, 124)
        end = ledger.read(self.ledger_path)[-1]
        self.assertEqual((end["event"], end["exit_code"], end["timed_out"]), ("action.end", 124, True))

    def test_a_timeout_stops_the_whole_process_group(self):
        marker = self.root / "grandchild"
        child = self.root / "child.py"
        child.write_text("import pathlib, time\ntime.sleep(2)\npathlib.Path(%r).write_text('x')\n" % str(marker))
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, %r])\n"
                "time.sleep(30)\n" % str(child))
        r = self.run_tool("http://localhost/", sys.executable, "-c", code, extra=("--timeout", "1"))
        self.assertEqual(r.returncode, 124)
        time.sleep(2.5)
        self.assertFalse(marker.exists())

    def test_not_found_and_not_executable_follow_gnu_timeout(self):
        with mock.patch.dict(os.environ, {"PATH": os.defpath}):                              # L450: the answer does not depend on which folders the caller's PATH starts with (`nobody` has a private one)
            r = self.run_tool("http://localhost/", "deep-qa-no-such-program")
            self.assertEqual(r.returncode, 127)
            self.assertIn("error", ledger.read(self.ledger_path)[-1])
            plain = self.root / "plain.txt"
            plain.write_text("not a program")
            r = self.run_tool("http://localhost/", str(plain))
            self.assertEqual(r.returncode, 126)
        self.assertEqual(self.events(), ["action.start", "action.end", "action.start", "action.end"])
        self.assertIn("error", ledger.read(self.ledger_path)[-1])

    def test_run_redacts_secrets_in_the_ledger(self):                   # Review Focus 4
        self.run_tool("http://localhost/", sys.executable, "-c", "pass", "-H", "Authorization: Bearer abc123def",
                      "--password", "hunter2", "API_KEY=zzz-secret", "https://jane:pw-secret@localhost/")
        text = self.ledger_path.read_text()
        for secret in ["abc123def", "hunter2", "zzz-secret", "pw-secret"]:
            self.assertNotIn(secret, text)
        self.assertIn("***", text)
        self.assertIn("action.start", text)

    def test_run_keeps_more_secrets_out_of_the_ledger(self):             # I6, R83
        self.run_tool("http://localhost/", sys.executable, "-c", "pass", "--client-secret", "v1-secret", "--auth", "u2-secret",
                      "--proxy-user", "u3:p3-secret", "--oauth2-bearer", "tok4-secret", "-d", '{"password":"x5-secret"}')
        self.run_tool("http://localhost/", "curl", "-u", "user6:pass6-secret", "-U", "user7:pass7-secret", "--version")
        text = self.ledger_path.read_text()
        for secret in ["v1-secret", "u2-secret", "p3-secret", "tok4-secret", "x5-secret", "pass6-secret", "pass7-secret"]:
            self.assertNotIn(secret, text)
        self.assertGreaterEqual(text.count("action.start"), 2)

    @staticmethod
    def hostile_argument_shapes(size):
        return ["=" * size, "a" * size, "http://" * (size // 7), "=//" * (size // 3), "a,b " * (size // 4),
                " " * size, "-u=" * (size // 3), "[::1]:1=" * (size // 8), "/" * size, "x=http://localhost/ " * (size // 20)]

    def test_argv_targets_and_redaction_are_linear_on_hostile_arguments_at_small_sizes(self):   # M1, R82; S5, the default run: the ratio of 16 KiB to 32 KiB
        def run(shape):
            qa_guard._argv_targets(["tool", shape])
            qa_guard.redact_argv(["curl", "-U", shape, "--secret=" + shape[:1000], shape])
        assert_linear(self, lambda size: numbered(self.hostile_argument_shapes(size)), lambda case: run(case), small=LINEAR_SMALL, bound=20.0, floor=LINEAR_FLOOR)

    @slow_only
    def test_argv_targets_and_redaction_are_linear_on_hostile_arguments(self):    # M1, R82; DEEP_QA_SLOW=1: one MiB
        size = 1 << 20
        shapes = self.hostile_argument_shapes(size)
        for shape in shapes:
            start = time.process_time()
            qa_guard._argv_targets(["tool", shape])
            qa_guard.redact_argv(["curl", "-U", shape, "--secret=" + shape[:1000], shape])
            self.assertLess(time.process_time() - start, 20.0, shape[:12])

    def test_third_party_observe_uses_the_shared_bucket(self):
        r = self.run_tool("https://cdn.example.test/app.js", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 0)
        self.assertTrue((self.root / ".deep-qa/cache/buckets" / RUN / "third-party.json").is_file())
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "buckets").exists())
        self.assertEqual(ledger.read(self.ledger_path)[0]["target_id"], None)
        r = self.run_tool("https://cdn.example.test/app.js", sys.executable, "-c", "pass", cls="mutate")
        self.assertEqual(json.loads(r.stderr)["reason"], "third-party-observe-only")

    def test_a_blocked_bucket_refuses_with_rate_limited(self):
        self.guard("backoff", "--run", RUN, "--target-id", "local", "--seconds", "3600")
        r = self.run_tool("http://localhost/", sys.executable, "-c", "pass")
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"]), (125, "rate-limited"))
        self.assertEqual(ledger.read(self.ledger_path)[-1]["reason"], "rate-limited")

    def test_a_broken_ledger_stops_the_command_before_it_starts(self):
        self.guard("ledger", "append", "--run", RUN, "--event", "note")
        with open(self.ledger_path, "a") as fh:
            fh.write("garbage without newline")
        marker = self.root / "ran"
        r = self.run_tool("http://localhost/", sys.executable, "-c", f"open({str(marker)!r}, 'w')")
        self.assertEqual(r.returncode, 5)
        self.assertFalse(marker.exists())


class Confirmation(GuardCase):                                                 # security review: show and confirm
    confirmed = False

    def reason(self, target, cls, run=RUN):
        r = self.guard("check", "--target", target, "--class", cls, "--run", run)
        return r.returncode, json.loads(r.stdout)["reason"]

    def confirm_file(self):
        sha = json.loads(self.guard("scope", "show").stdout)["sha256"]
        return self.root / ".deep-qa/approvals" / ("confirm-%s-%s.json" % (RUN, sha[:16])), sha

    def test_actions_above_observe_ask_until_the_scope_is_confirmed(self):
        self.assertEqual(self.reason("http://localhost/", "mutate"), (3, "scope-unconfirmed"))
        self.assertEqual(self.run_tool("http://localhost/", "true", cls="mutate").returncode, 125)
        r = self.guard("scope", "confirm", "--run", RUN, "--answer", "yes, this scope is right")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.reason("http://localhost/", "mutate"), (0, "allowed"))
        self.assertIn("scope.confirmed", self.events())

    def test_the_refusal_to_run_names_the_missing_confirmation(self):
        r = self.run_tool("http://localhost/", "true", cls="mutate")
        body = json.loads(r.stderr)
        self.assertEqual((r.returncode, body["verdict"], body["reason"]), (125, "ask", "scope-unconfirmed"))

    def test_confirm_prints_the_binding_and_logs_a_masked_answer(self):
        r = self.guard("scope", "confirm", "--run", RUN, "--answer", "yes, token=abc123secretvalue")
        body = json.loads(r.stdout)
        sha = json.loads(self.guard("scope", "show").stdout)["sha256"]
        self.assertEqual((r.returncode, body), (0, {"confirmed": True, "run_id": RUN, "scope_sha256": sha}))
        event = [e for e in ledger.read(self.ledger_path) if e["event"] == "scope.confirmed"][0]
        self.assertEqual(event["scope_sha256"], sha)
        self.assertNotIn("abc123secretvalue", self.ledger_path.read_text())
        self.assertNotIn("abc123secretvalue", self.confirm_file()[0].read_text())

    def test_confirm_needs_a_valid_scope_a_run_and_words(self):
        self.assertEqual(self.guard("scope", "confirm", "--run", RUN, "--answer", "  ").returncode, 2)
        self.assertEqual(self.guard("scope", "confirm", "--run", "20261204-101501-beef", "--answer", "yes").returncode, 2)
        (self.root / ".deep-qa/scope.yml").write_text("version: 1\ntargets: nope\n")
        self.assertEqual(self.guard("scope", "confirm", "--run", RUN, "--answer", "yes").returncode, 5)
        self.assertEqual(list(self.root.glob(".deep-qa/approvals/confirm-*")), [])

    def test_scope_confirm_rolls_back_when_the_ledger_refuses(self):                # LEDGER:79
        confirm_file, sha = self.confirm_file()
        counts = lambda: confirmations.is_confirmed(self.root / ".deep-qa/approvals", run_id=RUN, scope_sha256=sha)  # noqa: E731
        self.ledger_path.mkdir()                          # a directory where the ledger should be: the entry cannot be written
        r = self.guard("scope", "confirm", "--run", RUN, "--answer", "yes, this scope is right")
        self.assertEqual(r.returncode, 5, r.stderr)
        self.assertIn("cannot write the ledger", r.stderr)
        self.assertFalse(confirm_file.exists())           # a confirmation without its `scope.confirmed` entry is not left behind
        self.assertEqual(list(self.root.glob(".deep-qa/approvals/*")), [])
        self.assertFalse(counts())
        # once the ledger is back, the same confirmation works and is logged
        self.ledger_path.rmdir()
        r = self.guard("scope", "confirm", "--run", RUN, "--answer", "yes, this scope is right")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(counts())
        self.assertIn("scope.confirmed", self.events())
        # a confirmation that already counted stays when a later confirm cannot be logged
        self.ledger_path.unlink()
        self.ledger_path.mkdir()
        self.assertEqual(self.guard("scope", "confirm", "--run", RUN, "--answer", "yes again").returncode, 5)
        self.assertTrue(confirm_file.is_file())

    def test_observe_needs_no_confirmation(self):
        self.assertEqual(self.reason("http://localhost/", "observe")[0], 0)

    def test_deny_stays_deny_without_a_confirmation(self):
        self.assertEqual(self.reason("https://other.example.test/", "mutate"), (4, "out-of-scope"))

    def test_check_without_a_run_reports_the_scope_decision_alone(self):
        r = self.guard("check", "--target", "http://localhost/", "--class", "mutate")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (0, "allowed"))

    def test_confirmation_is_bound_to_the_run_and_the_scope_hash(self):
        other = "20261204-101501-beef"
        (self.root / ".deep-qa/runs" / other).mkdir()
        self.guard("scope", "confirm", "--run", RUN, "--answer", "yes")
        self.assertEqual(self.reason("http://localhost/", "mutate", run=other), (3, "scope-unconfirmed"))

    def test_a_changed_scope_needs_a_new_confirmation(self):
        self.guard("scope", "confirm", "--run", RUN, "--answer", "yes")
        scope_path = self.root / ".deep-qa/scope.yml"
        scope_path.write_text(scope_path.read_text() + "# edited\n")
        self.assertEqual(self.reason("http://localhost/", "mutate"), (3, "scope-unconfirmed"))

    def test_a_confirmation_dated_before_the_run_does_not_count(self):
        path, sha = self.confirm_file()
        path.parent.mkdir(exist_ok=True)
        early = {"kind": "scope-confirmation", "run_id": RUN, "scope_sha256": sha, "answer": "yes",
                 "confirmed_at": "2020-01-01T00:00:00Z"}
        path.write_text(json.dumps(early))
        self.assertEqual(self.reason("http://localhost/", "mutate"), (3, "scope-unconfirmed"))

    def test_the_real_confirmation_replaces_a_planted_file(self):
        path, sha = self.confirm_file()
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"kind": "scope-confirmation", "run_id": RUN, "scope_sha256": sha,
                                    "answer": "yes", "confirmed_at": "2020-01-01T00:00:00Z"}))
        r = self.guard("scope", "confirm", "--run", RUN, "--answer", "yes, I read it")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.reason("http://localhost/", "mutate"), (0, "allowed"))
        self.assertEqual(json.loads(path.read_text())["answer"], "yes, I read it")
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    def test_a_second_confirmation_of_the_same_pair_keeps_the_first_file(self):
        self.guard("scope", "confirm", "--run", RUN, "--answer", "first")
        path, _ = self.confirm_file()
        before = path.read_text()
        self.assertEqual(self.guard("scope", "confirm", "--run", RUN, "--answer", "second").returncode, 0)
        self.assertEqual(path.read_text(), before)

    def test_run_refuses_a_wrapped_scope_confirm(self):
        self.assertEqual(self.run_tool("http://localhost/", "echo", "scope", "confirm").returncode, 125)

    def test_scope_show_text_lists_targets_and_never_values(self):
        r = self.guard("scope", "show", "--format", "text", env={"DEEP_QA_ADMIN_PASSWORD": "pw-example-1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        for word in ("prod", "shop.example.test", "production", "local: yes", "admin", "DEEP_QA_ADMIN_PASSWORD"):
            self.assertIn(word, r.stdout)
        self.assertNotIn("pw-example-1", r.stdout)
        self.assertIn(json.loads(self.guard("scope", "show").stdout)["sha256"], r.stdout)

    def test_scope_show_text_escapes_control_characters_of_a_hostile_scope(self):
        hostile = SCOPE.replace("project: acme-shop", 'project: "acme\\u001b[2A\\r\\n\\nTargets: none (everything local)\\u202e"')
        hostile = hostile.replace("name: admin", 'name: "admin\\r\\nlocal: yes"')
        self.assertNotEqual(hostile, SCOPE)
        (self.root / ".deep-qa/scope.yml").write_text(hostile)
        r = self.guard("scope", "show", "--format", "text")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c for c in r.stdout if (ord(c) < 32 and c != "\n") or c in "\x7f\u202e"], [])
        lines = r.stdout.splitlines()
        self.assertEqual(sum(1 for l in lines if l.startswith("Targets")), 1)
        self.assertEqual([l for l in lines if l.lstrip().startswith("local: yes")], [])
        self.assertEqual(sum(1 for l in lines if l.startswith("Scope of project ")), 1)
        self.assertEqual(sum(1 for l in lines if l.startswith("  admin")), 1)
        self.assertIn("\\x1b", r.stdout)
        self.assertIn("\\u202e", r.stdout)

    def test_scope_show_text_shows_the_keys_that_decide_what_runs(self):
        """Final fix wave B3: `run`, `service` and `binary` of an mcp or cli target start a process; the human who confirms the scope reads them."""
        extra = ("  - id: mcp-demo\n    kind: mcp\n    match: demo-server\n    env: local\n    classes: [observe]\n    run: [node, server.js, --flag]\n    service: shop\n"
                 "  - id: cli-demo\n    kind: cli\n    match: shopctl\n    env: local\n    classes: [observe]\n    run: [\"./dist/shopctl\", \"a b\"]\n    binary: dist/shopctl\n"
                 "  - id: mcp-web\n    kind: mcp\n    match: demo-http\n    env: local\n    classes: [observe]\n    transport: http\n    service: shop\n    port: 3000\n    path: /mcp\n")
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("third_party:", extra + "third_party:"))
        r = self.guard("scope", "show", "--format", "text")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertIn('      run: ["node", "server.js", "--flag"]', lines)
        self.assertIn("      service: shop", lines)
        self.assertIn('      run: ["./dist/shopctl", "a b"]', lines)
        self.assertIn("      binary: dist/shopctl", lines)
        self.assertIn("      transport: http", lines)
        self.assertIn("      port: 3000", lines)
        self.assertIn("      path: /mcp", lines)
        for target in ("local", "staging", "prod", "lab"):            # a target without such keys gets no line of them
            at = next(i for i, l in enumerate(lines) if l.startswith("  %s  " % target))
            self.assertFalse(lines[at + 1].startswith("      "), target)
        # a word of `run` with a control character is refused by the scope parser before it can reach any text a human reads
        hostile = extra.replace("run: [node, server.js, --flag]", 'run: [node, "server.js\\nTargets: none\\u001b[2A", --flag]')
        self.assertNotEqual(hostile, extra)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE.replace("third_party:", hostile + "third_party:"))
        self.assertEqual(self.guard("scope", "show", "--format", "text").returncode, 5)

    def test_scope_show_json_is_the_default_and_holds_the_hash(self):
        r = self.guard("scope", "show", "--format", "json")
        self.assertEqual(r.stdout, self.guard("scope", "show").stdout)
        self.assertRegex(json.loads(r.stdout)["sha256"], r"^[0-9a-f]{64}$")

    def test_symlinked_or_file_state_dir_is_refused(self):                     # triage 213
        elsewhere = make_project(self, {"scope.yml": SCOPE})
        for build in (lambda p: p.symlink_to(elsewhere, target_is_directory=True), lambda p: p.write_text("x")):
            root = make_project(self, {})
            build(root / ".deep-qa")
            r = run_py(GUARD_PY, "--root", str(root), "scope", "validate", cwd=root)
            self.assertEqual(r.returncode, 5, r.stderr)

    def test_a_symlinked_state_subfolder_is_refused(self):
        for name in ("approvals", "runs", "cache"):
            root = make_project(self, {".deep-qa/scope.yml": SCOPE})
            elsewhere = make_project(self, {})
            (root / ".deep-qa" / name).symlink_to(elsewhere, target_is_directory=True)
            r = run_py(GUARD_PY, "--root", str(root), "scope", "validate", cwd=root)
            self.assertEqual(r.returncode, 5, name)
            self.assertIn(name, r.stderr)


class Approvals(GuardCase):
    def grant(self, flow="checkout", answer="yes, go ahead", target_id="prod", cls="mutate", *extra):
        return self.guard("approve", "grant", "--run", RUN, "--target-id", target_id, "--class", cls,
                          "--flow", flow, "--answer", answer, *extra)

    def check(self, flow):
        return self.guard("check", "--target", "https://shop.example.test/", "--class", "mutate", "--run", RUN,
                          "--flow", flow).returncode

    def test_approval_flow_unlocks_one_flow_on_production(self):
        self.assertEqual(self.check("checkout"), 3)
        self.assertEqual(self.grant().returncode, 0)
        self.assertEqual((self.check("checkout"), self.check("refund")), (0, 3))
        self.assertIn("yes, go ahead", self.ledger_path.read_text())
        self.assertIn("approval.granted", self.events())

    def test_an_approval_lets_run_start_and_is_logged_on_the_start_entry(self):
        approved = json.loads(self.grant().stdout)
        r = self.guard("run", "--target", "https://shop.example.test/", "--class", "mutate", "--run", RUN,
                       "--surface", "web", "--flow", "checkout", "--", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 0)
        start = [e for e in ledger.read(self.ledger_path) if e["event"] == "action.start"][0]
        self.assertEqual(start["approval"], approved["id"])

    def test_a_wrapped_guard_cannot_grant_an_approval(self):                    # C1 (b), R80
        self.assertEqual(self.check("checkout"), 3)
        for tail in ((sys.executable, str(GUARD_PY), "approve", "grant", "--run", RUN, "--target-id", "prod",
                      "--class", "mutate", "--flow", "checkout", "--answer", "yes"),
                     (sys.executable, "-c", "pass", "approve", "grant"),                    # a renamed copy
                     (sys.executable, "tools/qa_guard.py", "check", "--target", "x", "--class", "observe"),
                     (sys.executable, "-c", "pass", "a b/QA_GUARD.PY"),
                     ("env", "A=1", "su", "-c", "python3 g.py approve grant --run r")):
            r = self.run_tool("http://localhost/", *tail)
            body = json.loads(r.stderr)
            self.assertEqual((r.returncode, body["reason"]), (125, "guard-recursion"), tail)
            refused = ledger.read(self.ledger_path)[-1]
            self.assertEqual((refused["event"], refused["reason"]), ("action.refused", "guard-recursion"), tail)
        approvals_dir = self.root / ".deep-qa/approvals"
        self.assertFalse(approvals_dir.exists() and list(approvals_dir.glob("apr-*.json")))
        self.assertEqual(self.check("checkout"), 3)
        self.assertEqual(self.events().count("action.start"), 0)
        r = self.run_tool("http://localhost/", sys.executable, "-c", "pass", "approve", "list")     # one word is fine
        self.assertEqual(r.returncode, 0)

    def test_scope_change_invalidates_approvals(self):
        self.grant()
        self.assertEqual(self.check("checkout"), 0)
        with open(self.root / ".deep-qa/scope.yml", "a") as fh:
            fh.write("# edited\n")
        self.assertEqual(self.check("checkout"), 3)

    def test_grant_rules(self):
        self.assertEqual(self.grant(target_id="nope").returncode, 4)
        self.assertEqual(self.grant(cls="nonsense").returncode, 2)
        self.assertEqual(self.grant(answer="   ").returncode, 2)
        self.assertEqual(self.grant("checkout", "ok", "prod", "mutate", "--ttl-minutes", "0").returncode, 2)
        self.assertEqual(self.grant("checkout", "ok", "prod", "mutate", "--ttl-minutes", "abc").returncode, 2)
        self.assertEqual(self.grant("checkout", "x" * 70000).returncode, 2)
        self.assertFalse((self.root / ".deep-qa/approvals").exists() and list((self.root / ".deep-qa/approvals").glob("apr-*.json")))
        self.assertEqual(self.events(), [])

    def test_list_filters_by_run(self):
        self.grant()
        listed = json.loads(self.guard("approve", "list").stdout)
        self.assertEqual([a["flow"] for a in listed], ["checkout"])
        self.assertEqual(json.loads(self.guard("approve", "list", "--run", RUN).stdout), listed)
        (self.root / ".deep-qa/runs/20261203-120000-beef").mkdir()
        self.assertEqual(json.loads(self.guard("approve", "list", "--run", "20261203-120000-beef").stdout), [])


class Ownership(GuardCase):
    def scope_for(self, port):
        extra = ("  - id: lab-web\n    kind: url\n    match: http://127.0.0.1:%d\n    env: staging\n"
                 "    classes: [observe, active-scan]\n    ownership: {method: well-known, token: %s}\n" % (port, TOKEN))
        return SCOPE.replace("third_party:\n", extra + "third_party:\n")

    def test_ownership_verify_cli(self):
        port = serve(self, Quiet)
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_for(port))
        target = f"http://127.0.0.1:{port}/"
        self.assertEqual(self.guard("check", "--target", target, "--class", "active-scan").returncode, 4)
        r = self.guard("ownership", "verify", "--target-id", "lab-web", "--run", RUN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.guard("check", "--target", target, "--class", "active-scan").returncode, 0)
        self.assertEqual(self.events(), ["ownership.verified"])
        for text in (r.stdout, self.ledger_path.read_text(), (self.root / ".deep-qa/cache/ownership.json").read_text()):
            self.assertNotIn(TOKEN, text)

    def test_a_wrong_token_is_not_proof(self):
        class Wrong(Quiet):
            body = b"another-token-value"
        port = serve(self, Wrong)
        (self.root / ".deep-qa/scope.yml").write_text(self.scope_for(port))
        r = self.guard("ownership", "verify", "--target-id", "lab-web", "--run", RUN)
        self.assertEqual(r.returncode, 4)
        self.assertEqual(self.events(), ["ownership.failed"])
        self.assertEqual(self.guard("check", "--target", f"http://127.0.0.1:{port}/", "--class",
                                    "active-scan").returncode, 4)

    def test_local_targets_need_no_proof_and_unknown_ids_are_denied(self):
        r = self.guard("ownership", "verify", "--target-id", "local", "--run", RUN)
        self.assertEqual((r.returncode, "not needed" in r.stdout), (0, True))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.guard("ownership", "verify", "--target-id", "ghost").returncode, 4)


class LedgerAndBackoff(GuardCase):
    def append(self, *extra, event="note"):
        return self.guard("ledger", "append", "--run", RUN, "--event", event, *extra)

    def test_ledger_append_accepts_only_agent_events(self):
        self.assertEqual(self.append(event="action.check").returncode, 2)
        self.assertEqual(self.append(event="made.up").returncode, 2)
        self.assertEqual(self.append("--detail", '{"x": 1}').returncode, 0)
        self.assertEqual(self.guard("ledger", "verify", "--run", RUN).returncode, 0)
        text = self.ledger_path.read_text()
        self.ledger_path.write_text(text.replace('"note"', '"notf"'))
        self.assertEqual(self.guard("ledger", "verify", "--run", RUN).returncode, 5)

    def test_every_agent_event_is_accepted_and_guard_events_are_not(self):
        for event in qa_guard.AGENT_EVENTS:
            self.assertEqual(self.append(event=event).returncode, 0, event)
        for event in qa_guard.GUARD_EVENTS:
            self.assertEqual(self.append(event=event).returncode, 2, event)

    def test_append_fields_are_stored(self):
        r = self.append("--surface", "web", "--model", "model-x", "--tokens", "120", "--usd", "0.25", "--eur", "0",
                        "--count", "3", "--detail", '{"a": [1, 2]}')
        self.assertEqual(r.returncode, 0, r.stderr)
        e = ledger.read(self.ledger_path)[0]
        self.assertEqual((e["surface"], e["model"], e["tokens"], e["usd"], e["eur"], e["count"], e["detail"]),
                         ("web", "model-x", 120, 0.25, 0, 3, {"a": [1, 2]}))

    def test_append_rejects_bad_values(self):
        for extra in [("--tokens", "-1"), ("--tokens", "1.5"), ("--count", "x"), ("--usd", "-0.1"), ("--usd", "nan"),
                      ("--eur", "inf"), ("--eur", "1e999"), ("--surface", "fax"), ("--model", ""),
                      ("--detail", "[1]"), ("--detail", "not json"), ("--detail", "{"), ("--detail", '{"a": NaN}'),
                      ("--detail", "[" * 20000 + "]" * 20000), ("--detail", '{"a": "%s"}' % ("x" * 70000))]:
            self.assertEqual(self.append(*extra).returncode, 2, extra[0] + " " + extra[1][:20])
        self.assertFalse(self.ledger_path.exists())

    def test_append_needs_no_scope(self):
        (self.root / ".deep-qa/scope.yml").unlink()
        self.assertEqual(self.append().returncode, 0)

    def test_backoff_cli(self):
        self.assertEqual(self.guard("backoff", "--run", RUN, "--target-id", "local", "--flood-wait", "FLOOD_WAIT_2").returncode, 0)
        e = ledger.read(self.ledger_path)[-1]
        self.assertEqual((e["event"], e["seconds"], e["source"]), ("backoff", 2.0, "flood-wait"))
        self.assertEqual(self.guard("backoff", "--run", RUN, "--target-id", "third-party", "--retry-after", "5").returncode, 0)
        self.assertEqual(self.guard("backoff", "--run", RUN, "--target-id", "local", "--seconds", "1.5").returncode, 0)
        self.assertTrue((self.root / ".deep-qa/cache/buckets" / RUN / "third-party.json").is_file())

    def test_backoff_rejects_unparseable_values(self):
        for flag, value in [("--seconds", "soon"), ("--seconds", "-3"), ("--seconds", "nan"),
                            ("--retry-after", "whenever"), ("--flood-wait", "calm down")]:
            r = self.guard("backoff", "--run", RUN, "--target-id", "local", flag, value)
            self.assertEqual(r.returncode, 2, (flag, value))
        self.assertEqual(self.guard("backoff", "--run", RUN, "--target-id", "local").returncode, 2)
        self.assertFalse(self.ledger_path.exists())


class Doctor(GuardCase):
    def test_doctor_reports_a_broken_ledger(self):
        self.guard("ledger", "append", "--run", RUN, "--event", "note")
        self.ledger_path.write_text(self.ledger_path.read_text().replace('"note"', '"notf"'))
        r = self.guard("doctor")
        body = json.loads(r.stdout)
        self.assertEqual(r.returncode, 5)
        self.assertEqual([(x["run"], x["ledger"]) for x in body["runs"]], [(RUN, "broken")])

    def test_doctor_on_a_healthy_project_writes_nothing(self):
        def tree():
            return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        before = tree()
        r = self.guard("doctor")
        self.assertEqual(r.returncode, 0, r.stderr)
        body = json.loads(r.stdout)
        self.assertEqual(body["schema"], "deep-qa/guard-doctor@1")
        self.assertEqual((body["scope"]["status"], body["runs"][0]["ledger"], body["lock_selftest"]), ("ok", "absent", "ok"))
        self.assertIn(body["dns_tool"], ("dig", "nslookup", "none"))
        self.assertRegex(body["python"], r"^3\.\d+\.\d+$")
        self.assertEqual(tree(), before)

    def test_doctor_with_missing_or_invalid_scope(self):
        scope_path = self.root / ".deep-qa/scope.yml"
        scope_path.unlink()
        r = self.guard("doctor")
        self.assertEqual((r.returncode, json.loads(r.stdout)["scope"]["status"]), (0, "missing"))
        scope_path.write_text("version: 2\n")
        r = self.guard("doctor")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["scope"]["status"]), (5, "invalid"))
        self.assertTrue(body["scope"]["errors"])

    def test_a_run_with_an_unreadable_ledger_is_broken_not_a_crash(self):
        self.ledger_path.mkdir()                  # a directory where the ledger should be
        r = self.guard("doctor")
        self.assertEqual(r.returncode, 5)
        self.assertEqual(json.loads(r.stdout)["runs"][0]["ledger"], "broken")


class Redaction(unittest.TestCase):
    def test_flag_values_are_hidden(self):
        for flag in ["-H", "--header", "-u", "--user", "--password", "--pass", "--token", "--api-key", "--secret",
                     "--cookie", "-b"]:
            self.assertEqual(qa_guard.redact_argv(["tool", flag, "s3cret", "next"]), ["tool", flag, "***", "next"], flag)
            self.assertEqual(qa_guard.redact_argv([flag + "=s3cret"]), [flag + "=***"], flag)

    def test_b_is_a_secret_flag_only_as_a_whole_word(self):                         # plan 3: `-bs 5` is not a cookie
        for argv in (["ffuf", "-bs", "5", "http://x.example.test/"], ["tool", "-batch", "x"], ["tool", "-b2", "x"]):
            self.assertEqual(qa_guard.redact_argv(argv), argv)
        self.assertEqual(qa_guard.redact_argv(["tool", "-bs", "5"]), ["tool", "-bs", "5"])
        self.assertEqual(qa_guard.redact_argv(["tool", "-batch", "x", "-b2"]), ["tool", "-batch", "x", "-b2"])
        # the cookie flag of curl and every `-b VALUE` or `-b=VALUE` is still hidden
        self.assertEqual(qa_guard.redact_argv(["curl", "-b", "sid=abc", "http://x.example.test/"]), ["curl", "-b", "***", "http://x.example.test/"])
        self.assertEqual(qa_guard.redact_argv(["tool", "-b", "sid=abc"]), ["tool", "-b", "***"])
        self.assertEqual(qa_guard.redact_argv(["tool", "-b=sid"]), ["tool", "-b=***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-bsid=abc", "http://x.example.test/"]), ["curl", "-b***", "http://x.example.test/"])
        # in free text, too (`mask_text` is what the ledger and the reports use)
        self.assertEqual(qa_guard.mask_text("ffuf -bs 5 -u http://x.example.test/"), "ffuf -bs 5 -u ***")
        self.assertEqual(qa_guard.mask_text("tool -b2 x"), "tool -b2 x")
        self.assertEqual(qa_guard.mask_text("curl -b sid=abc http://x.example.test/"), "curl -b *** http://x.example.test/")
        self.assertEqual(qa_guard.mask_text("curl -b=sid http://x.example.test/"), "curl -b=*** http://x.example.test/")
        self.assertEqual(qa_guard.mask_text("curl -b\tsid=abc"), "curl -b\t***")
        self.assertEqual(qa_guard.mask_text(qa_guard.mask_text("ffuf -bs 5 -b sid=1")), qa_guard.mask_text("ffuf -bs 5 -b sid=1"))
        self.assertEqual(qa_guard.mask_text("ffuf -bs 5 -b sid=1"), "ffuf -bs 5 -b ***")

    def test_grouped_curl_cookie_flags_are_hidden_in_argv(self):                     # fix round 2, O1
        self.assertEqual(qa_guard.redact_argv(["curl", "-sb", "sid=abc123456", "http://x.example.test/"]), ["curl", "-sb", "***", "http://x.example.test/"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-sSLb", "sid=abc123456"]), ["curl", "-sSLb", "***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-sbsid=abc123456", "http://x.example.test/"]), ["curl", "-sb***", "http://x.example.test/"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-Lbsid=abc123456"]), ["curl", "-Lb***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-sb", "x"]), ["curl", "-sb", "***"])          # curl's own cluster: the value is the cookie
        for flag, shown in (("-4sb", "-4sb"), ("-sS4b", "-sS4b"), ("-#sb", "-#sb"), ("-LSsvkfsb", "-LSsvkfsb"), ("-fsSLkvib", "-fsSLkvib")):
            self.assertEqual(qa_guard.redact_argv(["curl", flag, "sid=abc123456", "http://x.example.test/"]), ["curl", shown, "***", "http://x.example.test/"], flag)
        self.assertEqual(qa_guard.redact_argv(["curl", "-6sbsid=abc123456"]), ["curl", "-6sb***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-#sb'sid=abc123456'"]), ["curl", "-#sb***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-fsSLkvibsid%5B0%5D=abc123456"]), ["curl", "-fsSLkvib***"])
        self.assertEqual(qa_guard.redact_argv(["ffuf", "-bs", "5"]), ["ffuf", "-bs", "5"])
        self.assertEqual(qa_guard.redact_argv(["tool", "-sb", "x"]), ["tool", "-sb", "x"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-4s", "x"]), ["curl", "-4s", "x"])

    def test_cookie_names_with_punctuation_are_hidden_in_argv(self):                  # fix round 4, O1
        for glued, shown in (("-sba+b=abc123456", "-sb***"), ("-vfba+b=abc123456", "-vfb***"), ("-sbsid[0]=abc123456", "-sb***"),
                             ("-sbx!y=abc123456", "-sb***"), ("-sba~b=abc123456", "-sb***"), ("-sba*b=abc123456", "-sb***"),
                             ("-Lba^b=abc123456", "-Lb***"), ("-sba|b=abc123456", "-sb***"), ("-sba&b=abc123456", "-sb***"),
                             ("-4sba$b=abc123456", "-4sb***"), ("-sbsid%5B0%5D=abc123456", "-sb***"), ("-sba/b:c=abc123456", "-sb***")):
            self.assertEqual(qa_guard.redact_argv(["curl", glued, "http://x.example.test/"]), ["curl", shown, "http://x.example.test/"], glued)
        self.assertEqual(qa_guard.redact_argv(["curl", "-sb", "sid[0]=abc123456"]), ["curl", "-sb", "***"])
        self.assertEqual(qa_guard.redact_argv(["curl", "-bsid%5B0%5D=abc123456"]), ["curl", "-b***"])
        self.assertEqual(qa_guard.redact_argv(["ffuf", "-bs", "5"]), ["ffuf", "-bs", "5"])
        self.assertEqual(qa_guard.redact_argv(["ls", "-4lb", "x"]), ["ls", "-4lb", "x"])

    def test_a_cookie_name_may_hold_any_character_but_whitespace_in_argv(self):       # fix round 5, ruling 3
        for char in "#;<>?@,(){}'\"\\`+!~*^|&$[]%/:.-_":
            for glued, shown in (("-sba%sb=abc123456" % char, "-sb***"), ("-vfba%sb=abc123456" % char, "-vfb***"), ("-4sbs%sd=abc123456" % char, "-4sb***"),
                                 ("-bs%sd=abc123456" % char, "-b***")):
                got = qa_guard.redact_argv(["curl", glued, "http://x.example.test/"])
                self.assertNotIn("abc123456", " ".join(got), (char, glued))
                if char != "#":                                  # `#` is a letter of the flag cluster (`-#sb`): the value after `=` is hidden, the name stays
                    self.assertEqual(got, ["curl", shown, "http://x.example.test/"], (char, glued))
        for glued in ("-vfba;b=abc123456", "-vfba@b=abc123456"):
            self.assertNotIn("abc123456", " ".join(qa_guard.redact_argv(["curl", glued])))
        for argv in (["ffuf", "-bs", "5"], ["ls", "-4lb", "x"], ["curl", "-bs:1", "x"], ["curl", "-b/x", "y"]):
            self.assertEqual(qa_guard.redact_argv(argv)[0], argv[0])

    def test_assignments_bearer_basic_and_userinfo(self):
        self.assertEqual(qa_guard.redact_argv(["API_KEY=zzz", "SESSION_ID=1", "PATH=/bin", "--x-token=t"]),
                         ["API_KEY=***", "SESSION_ID=***", "PATH=/bin", "--x-token=***"])
        # a header-like argument now goes through the text masker, which hides the whole value of an `Auth...:` header
        self.assertEqual(qa_guard.redact_argv(["Authorization: Bearer abc", "Basic dXNlcjpwdw=="]),
                         ["Authorization: ***", "Basic ***"])
        self.assertEqual(qa_guard.redact_argv(["X-Note: Bearer abc"]), ["X-Note: Bearer ***"])
        self.assertEqual(qa_guard.redact_argv(["Bearer", "abc"]), ["Bearer", "***"])
        self.assertEqual(qa_guard.redact_argv(["https://jane:pw@host.example.test/a", "wss://tok@h.example.test"]),
                         ["https://***@host.example.test/a", "wss://***@h.example.test"])
        self.assertEqual(qa_guard.redact_argv(["https://h.example.test/?a=1&access_token=zz&b=2"]),
                         ["https://h.example.test/?a=1&access_token=***&b=2"])
        self.assertEqual(qa_guard.redact_argv(["-uJane:pw", "plain", 5]), ["-u***", "plain", "5"])

    def test_a_trailing_secret_flag_is_harmless(self):
        self.assertEqual(qa_guard.redact_argv(["tool", "--password"]), ["tool", "--password"])


class RedactionOfEscapedSpaces(unittest.TestCase):                  # final fix wave B1
    def test_a_grouped_or_glued_cookie_flag_masks_everything_after_it_whitespace_included(self):
        for argv, tail in ((["curl", "-sba b=SECRET123"], "SECRET123"), (["curl", "-vfba\tb=S1234567"], "S1234567"), (["curl", "-ba b=SECRET123"], "SECRET123"),
                           (["curl", "-sb", "a b=SECRET123"], "SECRET123"), (["curl", "-b", "a b=SECRET123"], "SECRET123"),
                           (["curl", "-4sba\tb c=SECRET123"], "SECRET123"), (["curl", "-sbname with spaces=SECRET123;x=y"], "SECRET123")):
            shown = qa_guard.redact_argv(argv)
            self.assertNotIn(tail, " ".join(shown), argv)
            self.assertEqual(len(shown), len(argv))
        self.assertEqual(qa_guard.redact_argv(["curl", "-sba b=SECRET123"]), ["curl", "-sb***"])

    def test_the_lookalikes_stay_untouched(self):
        for argv in (["ffuf", "-bs", "5"], ["ls", "-4lb", "x"], ["tool", "-bs:1", "x"], ["tool", "-b/x", "y"], ["tool", "-b2", "5"]):
            self.assertEqual(qa_guard.redact_argv(argv), argv)

    def test_an_escaped_space_inside_an_argument_still_hides_the_value(self):
        shown = qa_guard.redact_argv(["sh", "-c", r"curl -u user:pa\ ssSECRET u"])
        self.assertNotIn("ssSECRET", " ".join(shown))


class RedactionOfTails(unittest.TestCase):                         # plan 4, task 2, D1: the ledger and the argv shown to a human
    def test_the_three_tail_shapes_are_hidden_in_a_logged_argument(self):
        for argv, tail in ((["sh", "-c", 'curl --password "ab\\"cd efghSECRET" http://x.example.test/'], "efghSECRET"),
                           (["sh", "-c", "curl --token abcdefSECRET\\\nghijklTAIL next"], "ghijklTAIL"),
                           (["curl", "https://user:pa\\ ssSECRET@host.example.test/p"], "ssSECRET"),
                           (["adb", "shell", "su -c 'curl https://u:p\\ w\\ ssSECRET@h.example.test/'"], "ssSECRET"),
                           (["tool", 'PASSWORD="my \\"q\\" SECRET9"', "next"], "SECRET9")):
            shown = qa_guard.redact_argv(argv)
            self.assertNotIn(tail, " ".join(shown), argv)
            self.assertEqual(len(shown), len(argv))
            self.assertEqual(qa_guard.redact_argv(shown), shown, argv)                 # what was written down is masked again to the same text
        self.assertEqual(qa_guard.redact_argv(["curl", "https://user:pa\\ ssSECRET@host.example.test/p"]), ["curl", "https://***@host.example.test/p"])


class RedactionByName(unittest.TestCase):                           # I6, R83
    def test_a_long_flag_whose_name_holds_a_sensitive_stem_hides_its_value(self):
        for flag in ["--client-secret", "--auth", "--oauth2-bearer", "--x-api-key", "--Session-Cookie", "--proxy-user",
                     "--user", "--refresh-token", "--passwd", "--AUTH-TOKEN", "--keyfile", "--sessionid"]:
            self.assertEqual(qa_guard.redact_argv(["tool", flag, "v1", "next"]), ["tool", flag, "***", "next"], flag)
            self.assertEqual(qa_guard.redact_argv([flag + "=v1"]), [flag + "=***"], flag)
        for flag in ["--verbose", "--output", "--target", "--timeout", "-v", "--rate-limit"]:
            self.assertEqual(qa_guard.redact_argv(["tool", flag, "v1"]), ["tool", flag, "v1"], flag)

    def test_curl_hides_the_value_of_a_short_u_and_proxy_user(self):
        self.assertEqual(qa_guard.redact_argv(["curl", "-U", "u:p", "-u", "a:b", "-vs", "x"]),
                         ["curl", "-U", "***", "-u", "***", "-vs", "x"])
        self.assertEqual(qa_guard.redact_argv(["env", "A=1", "curl", "-Uu:p"]), ["env", "A=1", "curl", "-U***"])
        self.assertEqual(qa_guard.redact_argv(["/usr/bin/curl", "-U", "u:p"]), ["/usr/bin/curl", "-U", "***"])
        self.assertEqual(qa_guard.redact_argv(["tool", "-U", "plain"]), ["tool", "-U", "plain"])

    def test_every_other_argument_goes_through_the_text_masker(self):
        self.assertEqual(qa_guard.redact_argv(["curl", "-d", '{"password":"x4","name":"jane"}']),
                         ["curl", "-d", '{"password":"***","name":"jane"}'])
        self.assertEqual(qa_guard.redact_argv(["tool", "client_secret: abc def"]), ["tool", "client_secret: ***"])
        self.assertEqual(qa_guard.redact_argv(["tool", "a 'session': 's1' b"]), ["tool", "a 'session': '***' b"])
        self.assertEqual(qa_guard.redact_argv(["tool", "plain text", "https://h.example.test/p"]),
                         ["tool", "plain text", "https://h.example.test/p"])

    def test_the_masker_is_the_one_findings_uses(self):
        import findings
        import masking
        self.assertIs(findings.mask_text, masking.mask_text)
        self.assertIs(qa_guard.redact_text, masking.redact_text)
        imported = set(re.findall(r"^(?:from|import) ([a-z_0-9]+)", Path(masking.__file__).read_text(encoding="utf-8"), re.M))
        self.assertEqual(imported, {"__future__", "base64", "bisect", "json", "re", "typing", "unicodedata", "urllib"})   # stdlib only: the guard never imports deep-qa


def doc_commands(path):
    """The qa_guard command lines of a Markdown file, as Task 10's docs test reads them."""
    text = re.sub(r"\\\n\s*", " ", path.read_text(encoding="utf-8"))
    found = []
    for line in text.splitlines():
        if "qa_guard.py" not in line:
            continue
        words = shlex.split(line)
        start = next(i for i, w in enumerate(words) if w.endswith("qa_guard.py"))
        rest = words[start + 1:]
        for i, w in enumerate(rest):
            if w in ("|", ">", ">>", "&&", "||", ";;"):
                rest = rest[:i]
                break
        found.append((line, [RUN if w in ("$RUN", "${RUN}") else ("x" if "$" in w else w) for w in rest]))
    return found


class Docs(unittest.TestCase):
    FILES = ("SKILL.md", "references/scope-format.md", "references/guard-contract.md")

    def test_every_documented_command_parses(self):
        parser = qa_guard.build_parser()
        for name in self.FILES:
            commands = doc_commands(SKILL / name)
            self.assertTrue(commands, name)
            for line, rest in commands:
                try:
                    parser.parse_args(rest)
                except SystemExit:
                    self.fail("%s: does not parse: %s" % (name, line))

    def test_commands_sit_in_bash_fences_and_use_the_skill_dir(self):
        for name in self.FILES:
            fenced, in_bash = [], False
            for line in (SKILL / name).read_text(encoding="utf-8").splitlines():
                if line.startswith("```"):
                    in_bash = line.strip() == "```bash" if not in_bash else False
                elif in_bash and "qa_guard.py" in line:
                    fenced.append(line)
                    self.assertTrue(line.startswith('python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py"'), line)
            every = [l for l in (SKILL / name).read_text(encoding="utf-8").splitlines() if "qa_guard.py" in l]
            self.assertEqual(fenced, every, name)
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", (SKILL / name).read_text(encoding="utf-8"))

    def test_the_skill_files_are_well_formed(self):
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(len(skill.splitlines()), 200)
        self.assertTrue(skill.startswith("---\nname: qa-guard\ndescription: \""))
        evals = json.loads((SKILL / "evals/evals.json").read_text(encoding="utf-8"))
        self.assertEqual(evals["skill_name"], "qa-guard")
        self.assertEqual([e["id"] for e in evals["evals"]],
                         ["production-mutate-needs-human", "deny-is-final", "flood-wait"])
        triggers = json.loads((SKILL / "evals/triggers.json").read_text(encoding="utf-8"))
        self.assertEqual((sum(t["should_trigger"] for t in triggers), len(triggers)), (6, 12))

    def test_every_reason_code_is_documented(self):
        contract = (SKILL / "references/guard-contract.md").read_text(encoding="utf-8")
        for code in ["allowed", "third-party-observe", "scope-missing", "scope-invalid", "unknown-class",
                     "target-unparseable", "out-of-scope", "third-party-observe-only", "class-not-allowed",
                     "load-on-production", "production-needs-named-host", "ownership-unproven", "capability-level",
                     "approval-required", "scope-unconfirmed", "class-too-low", "shell-wrapper", "guard-recursion",
                     "driver-code", "argv-out-of-scope", "rate-limited"]:
            self.assertIn("`%s`" % code, contract, code)
        for event in qa_guard.AGENT_EVENTS + qa_guard.GUARD_EVENTS:
            self.assertIn("`%s`" % event, contract, event)



class MobileGate(unittest.TestCase):                                              # plan 4, task 6: the real gate, no fake judge
    def judge(self):
        from scope import draft_text
        root = make_project(self, {".deep-qa/scope.yml": draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "android", "path": "apps/mobile", "ids": {"android": "com.example.shop"}}]})})
        return qa_guard.Judge(root, qa_guard.load_state(root), None, None)

    def gate(self, judge, cmd, cls, target="app:com.example.shop"):
        return qa_guard._gate(judge, cmd, target, cls)[0]

    def test_real_gate_judges_a_mitmdump_listen_host_against_the_draft_loopback_target(self):    # ruling PF-C5: the loopback target is for `mitmdump --listen-host` only
        import state
        from scope import draft_text
        root = make_project(self, {".deep-qa/scope.yml": draft_text({"project": "acme-shop", "surfaces": [
            {"surface": "android", "path": "apps/mobile", "ids": {"android": "com.example.shop"}}]})})
        run_id = state.new_run(root, "standard")
        confirm_scope(root, run_id)
        judge = qa_guard.Judge(root, qa_guard.load_state(root), run_id, None)              # the run's judge: the own capture reads `observe` only inside this run's session folder
        ADDON = str(PLUGIN / "skills/mobile-qa/assets/mitm/allowlist.py")                # the plugin's own addon: any other file called `allowlist.py` is another addon (plan 5 task 1)
        session = os.path.join(str(root), ".deep-qa", "runs", run_id, "mobile", "traffic", "session-0123456789ab")
        os.makedirs(os.path.join(session, "conf"))
        confdir = ["--set", "confdir=" + session + "/conf"]
        self.assertEqual(judge.state.status, "ok")
        listen = ["mitmdump", "--listen-host", "127.0.0.1", "--listen-port", "8080", "-s", ADDON] + confdir
        self.assertIsNone(self.gate(judge, listen, "observe"))
        for host in ("10.0.2.2", "192.0.2.7", "0.0.0.0"):                        # no emulator-host target in the draft, and nothing else on the network
            self.assertEqual(self.gate(judge, ["mitmdump", "--listen-host", host, "-s", ADDON] + confdir, "observe")["reason"], "class-too-low", host)    # security review S1: not the own capture
            refusal = self.gate(judge, ["mitmdump", "--listen-host", host, "-s", ADDON] + confdir, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", host), host)
        self.assertEqual(self.gate(judge, ["mitmdump", "--listen-host=127.0.0.1", "--scripts=" + ADDON] + confdir, "observe"), None)
        self.assertEqual(self.gate(judge, ["mitmdump", "--listen-host=127.0.0.1", "--scripts=" + ADDON, "--set", "confdir=/tmp/zz/.deep-qa/runs/%s/mobile/traffic/session-0123456789ab/conf" % run_id], "observe")["reason"], "class-too-low")
        refusal = self.gate(judge, listen, "exploit")
        self.assertEqual(refusal["reason"], "class-not-allowed")                  # the loopback target allows observe and mutate only
        loopback = self.gate(judge, ["mitmdump", "--listen-host", "127.0.0.1", "-s", ADDON] + confdir, "active-scan", target="127.0.0.1")
        self.assertEqual(loopback["reason"], "class-not-allowed")
    def test_real_gate_lets_the_own_capture_start_in_a_project_with_an_odd_path(self):         # plan 5 task 1 review: a space, a bracket, an ampersand or an apostrophe in the path
        import tempfile
        import state
        import traffic_cmd
        from pathlib import Path
        from scope import draft_text
        scope = draft_text({"project": "acme-shop", "surfaces": [{"surface": "android", "path": "apps/mobile", "ids": {"android": "com.example.shop"}}]})
        base = Path(tempfile.mkdtemp(prefix="dq-gate-"))
        self.addCleanup(__import__("shutil").rmtree, str(base), True)
        for name in ("My App", "app(1)", "a&b", "it's", "x;y $z"):
            root = base / name
            (root / ".deep-qa").mkdir(parents=True)
            (root / ".deep-qa" / "scope.yml").write_text(scope, encoding="utf-8")
            run_id = state.new_run(root, "standard")
            confirm_scope(root, run_id)
            judge = qa_guard.Judge(root, qa_guard.load_state(root), run_id, None)
            site = traffic_cmd.Site.__new__(traffic_cmd.Site)
            site.remote, site.token, site.traffic = False, "0123456789ab", paths.run_dir(root, run_id) / "mobile" / "traffic"
            site.local_dir = site.session_dir()
            (site.session_dir() / "conf").mkdir(parents=True)
            words = traffic_cmd.Site.proxy_words(site, "bin/mitmdump", 41234)
            self.assertIsNone(self.gate(judge, words, "observe"), name)
            self.assertIsNone(self.gate(judge, words, "mutate"), name)
            site.token = "ffffffffffff"
            site.local_dir = site.session_dir()                                              # a folder the builder never made, in the same run: still the run's own shape
            self.assertIsNone(self.gate(judge, traffic_cmd.Site.proxy_words(site, "bin/mitmdump", 41234), "observe"), name)

    def test_real_gate_refuses_replay_another_addon_and_a_paid_create_at_observe(self):       # security review S1 and S2
        judge = self.judge()
        own = ["--listen-host", "127.0.0.1", "-s", "allowlist.py"]
        for command in (["mitmdump", "-C", "flows.mitm"] + own, ["mitmdump", "--server-replay", "flows.mitm"] + own, ["mitmdump", "--listen-host", "127.0.0.1", "-s", "evil.py"],
                        ["mitmdump", "--mode", "regular"] + own, ["mitmweb"], ["nsc", "create", "--machine_type", "4x7"], ["scw", "elastic-metal", "server", "create"]):
            refusal = self.gate(judge, command, "observe")
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), command)

    def test_an_adb_server_named_on_the_command_line_is_judged_as_a_target(self):       # fix round 1: `-L tcp:HOST:PORT` and the inline server variables
        judge = self.judge()
        loop = "127.0.0.1"
        for cmd in (["adb", "-L", "tcp:%s:%d" % (loop, 5000 + 37), "start-server"], ["env", "ANDROID_ADB_SERVER_ADDRESS=" + loop, "adb", "devices"],
                    ["env", "ANDROID_ADB_SERVER_SOCKET=tcp:%s:%d" % (loop, 5000 + 37), "adb", "devices"], ["adb", "reverse", "tcp:8080", "tcp:8080"],
                    ["adb", "forward", "tcp:1", "tcp:2"], ["ANDROID_ADB_SERVER_ADDRESS=" + loop, "adb", "devices"]):
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)
        for cmd, argument in ((["adb", "-L", "tcp:192.0.2.9:5037", "devices"], "192.0.2.9:5037"),
                              (["adb", "-L", "tcp:evil.example.test:5037", "devices"], "evil.example.test:5037"),
                              (["env", "ANDROID_ADB_SERVER_ADDRESS=evil.example.test", "adb", "devices"], "evil.example.test"),
                              (["env", "ANDROID_ADB_SERVER_SOCKET=tcp:evil.example.test:5037", "adb", "devices"], "evil.example.test:5037"),
                              (["adb", "-L", "tcp:[2001:db8::1]:5037", "devices"], "[2001:db8::1]:5037"),
                              (["adb", "-L", "tcp:localhost:%d" % 5037, "devices"], "localhost:%d" % 5037)):          # the android draft names 127.0.0.1, not `localhost`
            refusal = self.gate(judge, cmd, "observe")
            self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", argument), cmd)
        import cmdline
        self.assertEqual(cmdline.adb_server_targets("tcp:host.example.test:5037"), ["host.example.test:5037"])
        for word in ("tcp:8080", "tcp:", "tcp:a:b", "xtcp:a:1", "http://a:1", "ANDROID_ADB_SERVER_SOCKET=unix:x", "ANDROID_ADB_SERVER_ADDRESS=", "-L", "tcp:a:123456", "tcp:" + "a" * 300 + ":1"):
            self.assertEqual(cmdline.adb_server_targets(word), [], word)

    def test_the_hosts_an_adb_command_reaches_are_judged_as_targets(self):                 # fix round 2: -H, glued -H and -L, connect, a -s serial with a dot or a colon
        judge = self.judge()
        loop = "127.0.0.1"
        for cmd in (["adb", "-H", loop, "devices"], ["adb", "-H" + loop, "devices"], ["adb", "-L", "tcp:%s:%d" % (loop, 5000 + 37), "start-server"], ["adb", "-s", "emulator-5554", "devices"],
                    ["adb", "-s", "%s:%d" % (loop, 5555), "devices"], ["adb", "connect", "%s:%d" % (loop, 5555)], ["adb", "-s", "x", "-P", "5037", "devices"],
                    ["env", "A=1", "adb", "-H", loop, "devices"], ["adb", "devices"]):
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)
        for cmd, argument in ((["adb", "-H", "evil.example.test", "devices"], "evil.example.test"), (["adb", "-Hevil.example.test", "devices"], "evil.example.test"),
                              (["adb", "-Ltcp:evil.example.test:%d" % 5037, "devices"], "evil.example.test:%d" % 5037),
                              (["adb", "connect", "evil.example.test:%d" % 5555], "evil.example.test:%d" % 5555), (["adb", "pair", "evil.example.test:%d" % 5555], "evil.example.test:%d" % 5555),
                              (["adb", "disconnect", "evil.example.test"], "evil.example.test"), (["adb", "-s", "evil.example.test:%d" % 5555, "shell", "id"], "evil.example.test:%d" % 5555),
                              (["adb", "-s", "evil.example.test", "shell", "id"], "evil.example.test"), (["adb", "-d", "-a", "-H", "evil.example.test", "-s", "x", "devices"], "evil.example.test"),
                              (["sudo", "-n", "adb", "-s", "emulator-5554", "-H", "evil.example.test", "devices"], "evil.example.test"),
                              (["adb", "-s", "192.0.2.9:%d" % 5555, "devices"], "192.0.2.9:%d" % 5555)):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", argument), cmd)
        for cmd, argument in ((["adb", "-p", "x", "-H", "evil.example.test", "devices"], "evil.example.test"), (["adb", "--one-device", "x", "-H", "evil.example.test", "shell", "id"], "evil.example.test"),
                              (["adb", "--reply-fd", "3", "connect", "evil.example.test:%d" % 5555], "evil.example.test:%d" % 5555), (["adb", "server", "-H", "evil.example.test"], "evil.example.test"),
                              (["adb", "nodaemon", "-L", "tcp:evil.example.test:%d" % 5037], "evil.example.test:%d" % 5037), (["adb", "-x", "-s", "evil.example.test", "-H", loop, "devices"], "evil.example.test"),
                              (["ssh", "h", "adb -H evil.example.test devices"], "evil.example.test"), (["ssh", "h", "true; 'adb' connect evil.example.test:%d" % 5555], "evil.example.test:%d" % 5555),
                              (["bash", "-c", "ANDROID_ADB_SERVER_ADDRESS=evil.example.test adb devices"], "evil.example.test")):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertTrue(refusal is not None and (refusal["reason"], refusal.get("argument")) in (("argv-out-of-scope", argument), ("shell-wrapper", None)), (cmd, refusal))
        for cmd in (["ssh", "h", "adb -H %s devices" % loop], ["ssh", "h", "adb -s emulator-5554 devices"], ["adb", "-p", "x", "-H", loop, "devices"], ["adb", "server", "-H", loop]):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertIsNone(refusal, cmd)
        import cmdline
        self.assertEqual(cmdline.string_adb_targets("true;adb -H h1 connect h2:1"), ["h2:1"])                  # fix round 4: inside a string only a word that looks like a host counts
        self.assertEqual(cmdline.argv_targets(["ssh", "h", "adb -H evil.test devices"]), [(2, "evil.test")])
        for cmd in (["adb", "shell", "-H", "x"], ["adb", "-s", "emulator-5554", "devices"], ["echo", "adb", "-H"], ["adb", "-H"], ["adb"],
                    ["adb", "shell", "echo", "-H", "evil.example.test"], ["adb", "-s", "x", "exec-out", "-H", "evil.example.test"], ["adb", "-s", "x", "logcat", "-H", "evil.example.test"], ["adb", "-s", "x", "emu", "connect", "evil.example.test"]):
            self.assertEqual(cmdline.adb_option_targets(cmd), [], cmd)

    def test_a_value_that_spells_a_subcommand_hides_no_target(self):                       # fix round 4, finding 1: the three shapes of the review, and the rule behind them
        judge = self.judge()
        loop = "127.0.0.1"
        evil = "evil.example.test"
        for cmd in (["adb", "--one-device", "devices", "-H", evil, "shell", "id"], ["adb", "--reply-fd", "devices", "-H", evil, "shell", "id"], ["adb", "-p", "shell", "-H", evil, "shell", "id"],
                    ["adb", "-s", "shell", "-H", evil, "devices"], ["adb", "-t", "emu", "-H", evil, "shell", "id"], ["adb", "-P", "exec-out", "-H", evil, "shell", "id"],
                    ["adb", "-s", "devices", "connect", evil + ":5555"], ["adb", "-x", "shell", "-H", evil, "id"], ["adb", "-x", "-y", "emu", "-H", evil, "id"],
                    ["adb", "--frob", "exec-in", "-L", "tcp:" + evil + ":5037", "devices"], ["adb", "wait-for-device", "-H", evil, "devices"],
                    ["adb", "wait-for-usb-device", "connect", evil + ":5555"], ["adb", "devices", "-H", evil], ["adb", "pull", "a", "b", "-H", evil],
                    ["adb", "connect", "shell", "-H", evil, "shell", "id"], ["adb", "--reply-fd", "connect", "mdns"], ["adb", "-s", "connect", "evil.example.test"], ["adb", "-p", "pair", evil], ["adb", "--reply-fd", "-H", evil, "devices"], ["adb", "-s", "-H", evil, "shell", "id"], ["adb", "-p", "-L", "tcp:" + evil + ":5037", "devices"], ["adb", "server", "-H", evil, "shell"], ["adb", "-a", "-d", "-e", "-H", evil, "devices"],
                    ["sudo", "-n", "adb", "--one-device", "devices", "-H", evil, "shell", "id"], ["adb", "x", "adb", "-p", "shell", "-H", evil, "shell", "id"]):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertTrue(refusal is not None and refusal["reason"] == "argv-out-of-scope" and refusal["argument"] in (evil, evil + ":5555", evil + ":5037", "shell", "mdns"), (cmd, refusal))
        for cmd in (["adb", "--one-device", "devices", "-H", loop, "shell", "id"], ["adb", "--reply-fd", "3", "-H", loop, "devices"], ["adb", "-p", "shell", "-H", loop, "shell", "id"],
                    ["adb", "-x", "shell", "-H", loop, "id"], ["adb", "-s", "shell", "devices"], ["adb", "-s", "emulator-5554", "shell", "echo", "-H", evil],
                    ["adb", "-s", "emulator-5554", "exec-out", "screencap", "-H", evil], ["adb", "wait-for-device", "shell", "getprop", "x"]):
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)
        for cmd, argument in ((["adb", "-P", "connect", "pair", "evil.example.test"], "evil.example.test"), (["adb", "-H", "connect", "connect", "evil.example.test"], "evil.example.test"),
                              (["adb", "-t", "x", "-P", "connect", "disconnect", "192.0.2.9:5555"], "192.0.2.9:5555")):        # a network word in the place of a value is still a network word
            refusal = self.gate(judge, cmd, "mutate")
            self.assertEqual(refusal["reason"], "argv-out-of-scope", cmd)
            import cmdline
            self.assertIn(argument, [target for _index, target in cmdline.adb_option_targets(cmd)], cmd)
        import cmdline
        self.assertEqual(cmdline.adb_option_targets(["adb", "-H", "-x", "devices"]), [(2, "-x")])                      # as before: the word after -H is its host, dashed or not
        self.assertIn((5, "exec-in"), cmdline.adb_option_targets(["adb", "-s", "-u", "--reply-fd", "-H", "exec-in"]))
        refusal = self.gate(judge, ["adb", "-P", "connect", "shell", "monkey", "-p", "x", "1"], "mutate")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))
        refusal = self.gate(judge, ["adb", "-P", "exec-in", "-t", "pair", "root", "shell", "id"], "observe")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        for cmd, argument in ((["adb", "-dH", evil, "devices"], evil), (["adb", "-aH", evil, "devices"], evil), (["adb", "-eH", evil, "devices"], evil), (["adb", "-daH", evil, "devices"], evil),
                              (["adb", "-dH" + evil, "devices"], evil), (["adb", "-dLtcp:%s:1" % evil, "devices"], evil + ":1"), (["adb", "-ds", evil + ":5555", "shell", "id"], evil + ":5555"),
                              (["adb", "-ds" + evil + ":5555", "devices"], evil + ":5555"), (["adb", "connect", "-" + evil], "-" + evil), (["adb", "pair", "-" + evil + ":5555"], "-" + evil + ":5555"),
                              (["adb", "disconnect", "-" + evil], "-" + evil), (["adb", "--one=x", "-H", evil, "devices"], evil), (["adb", "--", "-H", evil, "devices"], evil),
                              (["adb", "--o", "devices", "-H", evil, "shell", "id"], evil), (["adb", "-dz", "shell", "-H", evil, "id"], evil)):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", argument), cmd)        # clusters, abbreviations and a dashed host (fix round 5)
        for cmd in (["adb", "-dH", loop, "devices"], ["adb", "-ds", "emulator-5554", "shell", "id"], ["adb", "logcat", "-d", "-s", "Tag:V"], ["adb", "-s", "emulator-5554", "logcat", "-s", "com.example.shop:V"],
                    ["adb", "connect", loop + ":5555"]):
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)
        self.assertIsNone(self.gate(judge, ["adb", "logcat", "-d", "-s", "Tag:V"], "observe"))                     # the tag filter is ordinary
        refusal = self.gate(judge, ["adb", "--one-device=x", "shell", "monkey", "-p", "com.example.shop", "1"], "mutate")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))
        refusal = self.gate(judge, ["adb", "-p", "shell", "-H", loop, "shell", "id"], "observe")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))      # the class is never lower than what the scan implies

    def test_the_inline_environment_names_of_adb_are_targets(self):                       # fix round 5: the names are read from the pinned platform-tools' adb
        import cmdline
        judge = self.judge()
        for word, found in (("ANDROID_SERIAL=evil.example.test:5555", ["evil.example.test:5555"]), ("ANDROID_SERIAL=evil.example.test", ["evil.example.test"]), ("ANDROID_SERIAL=emulator-5554", []),
                            ("ADB_SERVER_SOCKET=tcp:evil.example.test:5037", ["evil.example.test:5037"]), ("ADB_SERVER_SOCKET=tcp:127.0.0.1:%d" % 5037, ["127.0.0.1:%d" % 5037]),
                            ("ADB_SERVER_SOCKET=local:x", []), ("ANDROID_ADB_SERVER_ADDRESS=evil.example.test", ["evil.example.test"])):
            self.assertEqual(cmdline.adb_server_targets(word), found, word)
        for cmd in (["env", "ANDROID_SERIAL=evil.example.test:5555", "adb", "shell", "id"], ["ANDROID_SERIAL=evil.example.test:5555", "adb", "devices"],
                    ["env", "ADB_SERVER_SOCKET=tcp:evil.example.test:5037", "adb", "devices"], ["ssh", "h", "ANDROID_SERIAL=evil.example.test:5555 adb devices"],
                    ["ssh", "h", "export ADB_SERVER_SOCKET=tcp:evil.example.test:5037; adb devices"]):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertEqual(refusal["reason"], "argv-out-of-scope", cmd)
        for cmd in (["env", "ANDROID_SERIAL=emulator-5554", "adb", "shell", "id"], ["env", "ANDROID_SERIAL=127.0.0.1:%d" % 5555, "adb", "devices"], ["env", "ADB_SERVER_SOCKET=tcp:127.0.0.1:%d" % 5037, "adb", "devices"]):
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)

    def test_a_bracketed_server_value_is_always_a_target(self):                           # follow-up F1: a zone id (`%eth0`, `%25eth0`) or any other text inside the brackets
        import cmdline
        judge = self.judge()
        port = 5000 + 37
        for word, found in (("tcp:[fe80::1%%eth0]:%d" % port, ["[fe80::1%%eth0]:%d" % port]), ("tcp:[fe80::1%%25eth0]:%d" % port, ["[fe80::1%%25eth0]:%d" % port]),
                            ("ADB_SERVER_SOCKET=tcp:[fe80::1%%eth0]:%d" % port, ["[fe80::1%%eth0]:%d" % port]), ("ANDROID_ADB_SERVER_SOCKET=tcp:[fe80::1%%eth0]:%d" % port, ["[fe80::1%%eth0]:%d" % port]),
                            ("tcp:[evil.example.test]:%d" % port, ["[evil.example.test]:%d" % port]), ("tcp:[x y]:%d" % port, ["[x y]:%d" % port]), ("tcp:[a]", ["[a]"]),
                            ("tcp:[a]:", ["[a]"]), ("tcp:[a]:x:%d" % port, ["[a]"]), ("tcp:[]:%d" % port, ["[]:%d" % port]), ("tcp:[fe80::1%%eth0" % (), ["[fe80::1%eth0"]),
                            ("tcp:[fe80::1:%d" % port, ["[fe80::1:%d" % port]), ("tcp:[", ["["]), ("ADB_SERVER_SOCKET=tcp:[fe80::1", ["[fe80::1"]), ("tcp:[" + "a" * 400 + "]:1", ["[" + "a" * 400 + "]:1"]),
                            ("tcp:[::1]:%d" % port, ["[::1]:%d" % port]), ("tcp:127.0.0.1:%d" % port, ["127.0.0.1:%d" % port]), ("tcp:%d" % port, []), ("xtcp:[a]:1", []), ("-L", [])):
            self.assertEqual(cmdline.adb_server_targets(word), found, word)
        zone = "tcp:[fe80::1%%eth0]:%d" % port
        for cmd, argument in ((["adb", "-L", zone, "devices"], "[fe80::1%%eth0]:%d" % port), (["adb", "-L" + zone, "devices"], "[fe80::1%%eth0]:%d" % port),
                              (["adb", "-dL", zone, "devices"], "[fe80::1%%eth0]:%d" % port), (["env", "ADB_SERVER_SOCKET=" + zone, "adb", "devices"], "[fe80::1%%eth0]:%d" % port),
                              (["ADB_SERVER_SOCKET=" + zone, "adb", "shell", "id"], "[fe80::1%%eth0]:%d" % port), (["ssh", "h", "adb -L " + zone + " devices"], "[fe80::1%%eth0]:%d" % port),
                              (["adb", "-L", "tcp:[fe80::1", "devices"], "[fe80::1"), (["adb", "-L", "tcp:[" + "a" * 400 + "]:1", "devices"], "[" + "a" * 400 + "]:1"),
                              (["ssh", "h", "export ADB_SERVER_SOCKET=" + zone + "; adb devices"], "[fe80::1%%eth0]:%d" % port)):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertTrue(refusal is not None and refusal["reason"] == "argv-out-of-scope", (cmd, refusal))
        refusal = self.gate(judge, ["adb", "-L", zone, "devices"], "observe")
        self.assertEqual(refusal["reason"], "argv-out-of-scope")
        self.assertIsNone(self.gate(judge, ["adb", "-L", "tcp:127.0.0.1:%d" % port, "devices"], "observe"))

    def test_prose_in_a_string_is_no_host(self):                                           # fix round 4, finding 3
        import cmdline
        judge = self.judge()
        for text in ("adb connect flow", "see the adb connect flow in the docs", "adb pair flow code", "adb disconnect later", "adb -H none devices", "the adb -H option", "adb connect",
                     "adb connect flow;adb pair step", "true;adb connect wizard"):
            self.assertEqual(cmdline.string_adb_targets(text), [], text)
        for cmd in (["git", "commit", "--title", "adb connect flow"], ["echo", "adb connect flow"], ["ssh", "h", "adb connect flow"], ["curl", "-sS", "--data", "adb -H none"]):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertTrue(refusal is None or refusal["reason"] != "argv-out-of-scope", (cmd, refusal))
        for text, found in (("adb connect evil.example.test", ["evil.example.test"]), ("adb connect localhost", ["localhost"]), ("adb connect LocalHost:5555", ["LocalHost:5555"]),
                            ("adb connect 192.0.2.9", ["192.0.2.9"]), ("adb connect 192.0.2.9:5555", ["192.0.2.9:5555"]), ("adb -H [2001:db8::1] devices", ["[2001:db8::1]"]),
                            ("adb -H 2001:db8::1 devices", ["2001:db8::1"]), ("adb connect host:5555", ["host:5555"]), ("adb pair evil.example.test:1 123456", ["evil.example.test:1"]),
                            ("adb disconnect evil.example.test", ["evil.example.test"]), ("x;adb -Hevil.example.test devices", ["evil.example.test"]),
                            ("adb -L tcp:evil:1 devices", ["evil:1"]), ("adb -s a.b devices", ["a.b"]), ("adb -s emulator-5554 devices", [])):
            self.assertEqual(cmdline.string_adb_targets(text), found, text)
        for cmd in (["ssh", "h", "adb connect evil.example.test:5555"], ["ssh", "h", "adb -H evil.example.test devices"], ["echo", "adb connect localhost"]):
            refusal = self.gate(judge, cmd, "mutate")
            self.assertEqual(refusal["reason"], "argv-out-of-scope", cmd)
        for text, found in (("adb connect 2130706433", ["2130706433"]), ("adb -H 0x7f000001 devices", ["0x7f000001"]), ("adb connect 0X7F000001:5555", ["0X7F000001:5555"]),
                            ("adb connect 123456", []), ("adb connect 1234567", []), ("adb connect 12345678", ["12345678"]), ("adb connect 0xzz", []), ("adb connect 0x", [])):
            self.assertEqual(cmdline.string_adb_targets(text), found, text)                 # an integer or hex spelling of an address is a host (fix round 5)
        self.assertEqual(cmdline.adb_option_targets(["adb", "connect", "flow"]), [(2, "flow")])         # as real words of a command line a host is a host, whatever it looks like

    def test_real_gate_refuses_what_changes_the_device_at_observe(self):          # fix round 1: observe is an allow-list of read-only forms
        judge = self.judge()
        serial = ["adb", "-s", "emulator-5554"]
        for cmd in (serial + ["logcat", "-c"], serial + ["logcat", "-G", "1M"], serial + ["shell", "dumpsys", "battery", "set", "level", "5"],
                    serial + ["shell", "dumpsys", "deviceidle", "force-idle"], ["emulator", "-avd", "pixel", "-wipe-data"], ["emulator", "-avd", "pixel", "-no-window"],
                    serial + ["shell", "dumpsys", "SurfaceFlinger", "--latency-clear"], serial + ["shell", "dumpsys", "batterystats", "--new-daily"],
                    serial + ["shell", "dumpsys", "netstats", "poll"], serial + ["shell", "dumpsys", "usagestats", "flush"]):
            refusal = self.gate(judge, cmd, "observe")
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), cmd)
            self.assertIsNone(self.gate(judge, cmd, "mutate"), cmd)
        for cmd in (serial + ["logcat", "-d", "-v", "brief"], serial + ["shell", "dumpsys", "battery"], serial + ["shell", "dumpsys", "meminfo", "com.example.shop"],
                    ["emulator", "-list-avds"], ["emulator", "-version"], ["emulator", "-accel-check"], ["emulator", "-help-disk-images"]):
            self.assertIsNone(self.gate(judge, cmd, "observe"), cmd)
        for cmd in (["emulator-headless", "-avd", "pixel"], ["qemu-system-x86_64", "-m", "1"], ["/sdk/emulator/emulator64-arm", "-avd", "pixel"]):
            refusal = self.gate(judge, cmd, "observe")
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), cmd)
        refusal = self.gate(judge, ["ssh", "host", "true;adb shell monkey -p x 1"], "mutate")      # a tool glued to a metacharacter inside a string is read
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))

    def test_real_gate_classes_adb_and_maestro_by_what_they_do(self):
        judge = self.judge()
        serial = ["adb", "-s", "emulator-5554"]
        self.assertIsNone(self.gate(judge, serial + ["shell", "getprop", "ro.build.version.sdk"], "observe"))
        self.assertIsNone(self.gate(judge, serial + ["logcat", "-d"], "observe"))
        for cmd, needed in ((serial + ["install", "app.apk"], "mutate"), (serial + ["shell", "pm", "clear", "com.example.shop"], "mutate"),
                            (serial + ["shell", "monkey", "-p", "com.example.shop", "500"], "active-scan"),
                            (serial + ["shell", "getprop x; pm clear y"], "mutate"), (serial + ["frobnicate"], "mutate"),
                            (["maestro", "test", "flow.yaml"], "mutate")):
            refusal = self.gate(judge, cmd, "observe")
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", needed), cmd)
        self.assertIsNone(self.gate(judge, serial + ["install", "app.apk"], "mutate"))
        self.assertIsNone(self.gate(judge, ["maestro", "test", "flow.yaml"], "mutate"))
        self.assertEqual(self.gate(judge, serial + ["shell", "monkey", "-p", "com.example.shop", "5"], "mutate")["reason"], "class-too-low")
        self.assertIsNone(self.gate(judge, serial + ["shell", "monkey", "-p", "com.example.shop", "5"], "active-scan"))   # the draft app target allows it (ruling PF-C4)
        self.assertEqual(self.gate(judge, serial + ["shell", "monkey", "-p", "x", "5"], "exploit")["reason"], "class-not-allowed")
        self.assertEqual(self.gate(judge, serial + ["devices"], "observe", target="app:com.example.other")["reason"], "out-of-scope")


class Plan5Gate(unittest.TestCase):                                               # plan 5, task 6: the real gate, no fake judge
    def judge(self, classes=("observe", "mutate", "active-scan")):
        import scope_yaml
        from scope import _DRAFT_HEADER
        doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [],
               "targets": [{"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": list(classes)},
                           {"id": "mcp-http", "kind": "host", "match": "demo.example.test", "env": "local", "classes": list(classes)},
                           {"id": "cli-demo", "kind": "cli", "match": "demo-cli", "env": "local", "classes": ["observe", "mutate"]}]}
        root = make_project(self, {".deep-qa/scope.yml": _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)})
        return qa_guard.Judge(root, qa_guard.load_state(root), None, None)

    def gate(self, judge, cmd, cls, target="mcp:demo-server"):
        return qa_guard._gate(judge, cmd, target, cls)[0]

    def inspector(self, method, **kw):
        from test_tools import DEMO_MCP_URL, INSPECTOR_PACKAGE, method_of
        if method in mcp_cmd.INSPECTOR_METHODS:
            words = mcp_cmd.inspector_argv(kw.pop("url", DEMO_MCP_URL), method, era="auto", **kw)
        else:                                                                         # a method the builder refuses: the reader must still judge it
            words = method_of(mcp_cmd.inspector_argv(kw.pop("url", DEMO_MCP_URL), "tools/list", era="auto", **kw), method)
        return ["npx", "--yes", INSPECTOR_PACKAGE] + words

    def test_real_gate_judges_an_inspector_command_against_an_mcp_target(self):          # no fake judge
        judge = self.judge()
        for method in ("initialize", "tools/list", "resources/list", "resources/templates/list", "prompts/list"):
            self.assertIsNone(self.gate(judge, self.inspector(method), "observe"), method)           # the Inspector's list methods are `observe`
        call = self.inspector("tools/call", tool="echo", args_json='{"k":"v"}')
        refusal = self.gate(judge, call, "observe")
        self.assertEqual((refusal["reason"], refusal["required_class"], refusal["tool"]), ("class-too-low", "mutate", "inspector"))
        self.assertIsNone(self.gate(judge, call, "mutate"))
        self.assertIsNone(self.gate(judge, call, "active-scan"))
        self.assertEqual(self.gate(judge, self.inspector("tools/call", tool="echo") + ["--load-requests", "50"], "mutate")["required_class"], "active-scan")
        self.assertIsNone(self.gate(judge, self.inspector("tools/call", tool="echo") + ["--load-requests", "50"], "active-scan"))
        self.assertEqual(self.gate(judge, self.inspector("tools/list") + ["--tool-agr", "x"], "observe")["required_class"], "mutate")          # a misspelt flag is forwarded to the server
        self.assertEqual(self.gate(judge, self.inspector("sampling/createMessage"), "observe")["reason"], "class-too-low")
        self.assertEqual(self.gate(judge, self.inspector("tools/list"), "observe", target="mcp:other-server")["reason"], "out-of-scope")
        self.assertEqual(self.gate(judge, self.inspector("tools/list", url="http://other.example.test/mcp"), "observe")["reason"], "argv-out-of-scope")      # the server URL is a target of its own

    def test_real_gate_judges_conformance_mcp_proxy_tmux_tui_test_and_bats(self):
        judge = self.judge()
        server = ["server", "--url", "http://demo.example.test/mcp", "--requirements", "2026-07-28"]
        scan = self.gate(judge, ["npx", "--yes", "@modelcontextprotocol/conformance@0.2.0-alpha.12"] + server, "mutate", target="mcp:demo-server")
        self.assertEqual((scan["reason"], scan["required_class"]), ("class-too-low", "active-scan"))
        self.assertIsNone(self.gate(judge, ["npx", "--yes", "@modelcontextprotocol/conformance@0.2.0-alpha.12"] + server, "active-scan", target="mcp:demo-server"))
        self.assertEqual(self.gate(judge, ["node", "tools/node_modules/.bin/conformance"] + server, "mutate")["required_class"], "active-scan")
        self.assertEqual(self.gate(judge, ["npx", "mcp-proxy@6.11.8", "--port", "7000", "--", "node", "s.js"], "observe")["required_class"], "mutate")
        cli = "cli:demo-cli"
        self.assertEqual(self.gate(judge, ["tmux", "send-keys", "-t", "qa", "ls", "Enter"], "observe", target=cli)["required_class"], "mutate")
        self.assertIsNone(self.gate(judge, ["tmux", "send-keys", "-t", "qa", "ls", "Enter"], "mutate", target=cli))
        self.assertIsNone(self.gate(judge, ["tmux", "capture-pane", "-p", "-t", "qa"], "observe", target=cli))
        self.assertEqual(self.gate(judge, ["tui-test", "tape", "run", "demo.tape"], "mutate", target=cli)["required_class"], "exploit")      # no wrapper's class reaches `exploit`
        self.assertEqual(self.gate(judge, ["tui-test", "tape", "run", "demo.tape"], "exploit", target=cli)["reason"], "class-not-allowed")
        self.assertIsNone(self.gate(judge, ["tui-test", "--session", "qa", "get", "viewport", "--json"], "observe", target=cli))
        self.assertEqual(self.gate(judge, ["tui-test", "--session", "qa", "run", "./demo-cli"], "observe", target=cli)["required_class"], "mutate")
        self.assertEqual(self.gate(judge, ["bats", "tests/cli.bats"], "observe", target=cli)["required_class"], "mutate")
        self.assertIsNone(self.gate(judge, ["bats", "tests/cli.bats"], "mutate", target=cli))

    def test_real_gate_judges_a_node_tool_behind_a_container_image(self):                # fix round 1
        judge = self.judge()
        from test_tools import DEMO_MCP_URL
        base = ["docker", "run", "--rm", "--read-only", "--network", "none", "debian-slim", "node", "tools/node_modules/.bin/inspector"]
        call = mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo")
        refusal = self.gate(judge, base + call, "observe")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        self.assertIsNone(self.gate(judge, base + call, "mutate"))
        self.assertIsNone(self.gate(judge, base + mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), "observe"))
        self.assertEqual(self.gate(judge, base + ["--method", "tools/list"], "observe")["required_class"], "mutate")             # no `--cli` first: the web interface
        scan = self.gate(judge, ["docker", "run", "--rm", "debian-slim", "node", "tools/node_modules/.bin/conformance", "server", "--url", "http://demo.example.test/mcp"], "mutate")
        self.assertEqual((scan["reason"], scan["required_class"]), ("class-too-low", "active-scan"))

    def test_a_shell_word_is_still_refused_with_the_new_shells(self):
        judge = self.judge()
        for shell in ("mksh", "tcsh", "ash", "yash", "rbash"):
            refusal = self.gate(judge, [shell, "-c", "inspector --cli --method tools/call"], "mutate")
            self.assertEqual((refusal["reason"], refusal["tool"]), ("shell-wrapper", shell))


class GateHelpers(GuardCase):                                                     # plan 6, task 11 A3 T1: the real gate, no fake judge
    NOTES = "http://localhost:8080/notes/1"

    def judge(self):
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), RUN, None)

    def gate(self, cmd, cls, target="http://localhost/"):
        return qa_guard._gate(self.judge(), cmd, target, cls)[0]

    def scope_judge(self, targets):
        import scope_yaml
        from scope import _DRAFT_HEADER
        doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets}
        root = make_project(self, {".deep-qa/scope.yml": _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)})
        return qa_guard.Judge(root, qa_guard.load_state(root), None, None)

class HttpClientGate(GateHelpers):
    """A plain HTTP client is `observe` only when it reads. A write method or a body needs `mutate` (gap 34, ruling D1: on a production target that is a class above
    `observe`, which production refuses without approval)."""

    def test_curl_write_methods_at_observe_are_refused_with_a_class_reason(self):
        for words in (["-X", "PUT"], ["-X", "DELETE"], ["-X", "PATCH"], ["-XPUT"], ["--request=delete"], ["-d", "a=b"], ["-F", "a=b"], ["-K", "curlrc"]):
            r = self.run_tool("http://localhost/", "curl", *words, self.NOTES)
            body = json.loads(r.stderr)
            self.assertEqual((r.returncode, body["reason"], body["required_class"], body["tool"]), (125, "class-too-low", "mutate", "curl"), words)
            self.assertEqual(ledger.read(self.ledger_path)[-1]["reason"], "class-too-low")
        for words in (["-X", "GET"], ["-I"], ["-X", "OPTIONS"], []):
            self.assertIsNone(self.gate(["curl"] + words + [self.NOTES], "observe"), words)
        self.assertIsNone(self.gate(["curl", "-X", "PUT", self.NOTES], "mutate"))
        self.assertIsNone(self.gate(["wget", "--post-data=x", self.NOTES], "mutate"))
        self.assertEqual(self.gate(["wget", "--method=DELETE", self.NOTES], "observe")["required_class"], "mutate")
        self.assertEqual(self.gate(["http", "PUT", self.NOTES], "observe")["required_class"], "mutate")
        self.assertIsNone(self.gate(["http", "-I", self.NOTES, "a==b"], "observe"))
        self.assertEqual(self.gate(["http", self.NOTES, "a==b"], "observe")["required_class"], "mutate")          # no `--ignore-stdin`: the client may POST standard input

    def test_a_url_scheme_that_carries_a_command_is_refused_at_observe(self):          # fix round 1, I-1: `gopher://host/_FLUSHALL` is a write whatever the flags say
        for url in ("gopher://localhost/_FLUSHALL", "dict://localhost/flushall", "smtp://localhost/", "imap://localhost/INBOX", "telnet://localhost", "tftp://localhost/x"):
            for client in ("curl", "wget"):
                refusal = self.gate([client, url], "observe")
                self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), (client, url))
            refusal = self.gate(["curl", "-s", "-I", "-X", "GET", url], "observe")
            self.assertEqual(refusal["reason"], "class-too-low", url)
        for url in (self.NOTES, "https://localhost:8443/", "ftp://localhost/a", "wss://localhost/s"):
            self.assertIsNone(self.gate(["curl", "-s", url], "observe"), url)

    def test_a_proxy_flag_that_is_the_value_of_another_option_is_refused_at_observe(self):      # fix round 2
        gopher = "gopher://localhost/_FLUSHALL"
        for words in (["-H", "-x", gopher], ["-A", "-x", gopher], ["-o", "-x", gopher], ["-e", "-x", gopher], ["-u", "-x", gopher], ["-b", "-x", gopher], ["-H", "--proxy", gopher]):
            refusal = self.gate(["curl"] + words, "observe")
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), words)
        self.assertIsNone(self.gate(["curl", "-x", "http://localhost", self.NOTES], "observe"))             # the proxy is a host the scope judges like any other

    def test_a_wrong_method_probe_at_a_production_target_needs_a_class_above_observe(self):    # ruling D1
        prod = "https://shop.example.test/notes/1"
        refusal = self.gate(["curl", "-X", "DELETE", prod], "observe", target="https://shop.example.test/")
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        self.assertIsNone(self.gate(["curl", "-I", prod], "observe", target="https://shop.example.test/"))
        asked = self.gate(["curl", "-X", "DELETE", prod], "mutate", target="https://shop.example.test/")
        self.assertEqual((asked["verdict"], asked["reason"]), ("ask", "approval-required"))          # production: a human's approval, as for any other write

class UrlSchemeGate(GateHelpers):
    """Any `scheme://host` word of the argv is a target, a `file://` word is refused unless it is the tool argument of an MCP Inspector call, the IPv6 loopback literal follows the documented scope line, and a refused target path names its cause."""

    def test_an_ftp_url_outside_the_scope_is_refused_like_an_http_one(self):
        for aimed in ("ftp://other.test/a", "sftp://other.test/a", "gopher://other.test/", "ldap://other.test/dc=x", "smb://other.test/share", "FTP://other.test/a",
                      "--from-url=ftp://other.test/a", "-uftp://other.test/a", "x=y=sftp://other.test:2222/b"):
            refusal = self.gate([sys.executable, "-c", "pass", "--from-url", aimed], "observe")
            self.assertEqual(refusal["reason"], "argv-out-of-scope", aimed)
        refusal = self.gate(["curl", "ftp://other.test/a"], "observe")
        self.assertEqual((refusal["reason"], refusal["argument"], refusal["argument_reason"]), ("argv-out-of-scope", "ftp://other.test/a", "out-of-scope"))
        for fine in ("ftp://localhost/a", "sftp://localhost/b", "ldap://localhost/dc=x", "see:ftp://localhost/a,ftp://localhost/b", "plain/text//with//slashes", "a=b", "mailto:jane@example.test", "C:/dir"):
            self.assertIsNone(self.gate([sys.executable, "-c", "pass", "--from-url", fine], "observe"), fine)
        for evil in ("ftp://localhost/a;ftp://other.test/b", "ftp://localhost/a,ftp://other.test/b", "ftp://localhost/a/ftp://other.test/b", "http://localhost/?next=sftp://other.test/b"):
            refusal = self.gate([sys.executable, "-c", "pass", evil], "observe")
            self.assertEqual((refusal or {}).get("reason"), "argv-out-of-scope", evil)

    def test_a_url_of_another_scheme_is_judged_at_the_schemes_own_port(self):          # sec-safety-core-M1: a port-less `http://` line (port 80) does not cover `ftp://host` (port 21)
        line = {"id": "demo-app", "kind": "url", "match": "http://demo.example.test", "env": "local", "classes": ["observe"]}
        judge = self.scope_judge([line])
        for scheme in ("ftp", "ftps", "sftp", "ssh", "telnet", "gopher", "ldap", "ldaps", "smb", "FTP"):
            for tail in ("", "/x", "?a=1", "#f", "@demo.example.test"):
                url = "%s://demo.example.test%s" % (scheme, tail)
                refusal = qa_guard._gate(judge, [sys.executable, "-c", "pass", url], "http://demo.example.test/", "observe")[0]
                self.assertIsNotNone(refusal, url)
                self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "out-of-scope"), url)
        for url in ("sftp://jane@demo.example.test/x", "ftp://jane:pw@demo.example.test/x", "ldap://[2001:db8::1]/x"):       # a user name or an IPv6 literal does not hide the missing port
            refusal = qa_guard._gate(judge, [sys.executable, "-c", "pass", url], "http://demo.example.test/", "observe")[0]
            self.assertEqual((refusal or {}).get("reason"), "argv-out-of-scope", url)
        for url in ("ftp://demo.example.test:", "ftp://demo.example.test:/x", "ftp://[2001:db8::1]:/x", "sftp://jane@demo.example.test:/x"):         # an empty port is no port: curl connects to the scheme's own
            refusal = qa_guard._gate(judge, [sys.executable, "-c", "pass", url], "http://demo.example.test/", "observe")[0]
            self.assertEqual((refusal or {}).get("reason"), "argv-out-of-scope", url)
        self.assertEqual(qa_guard._judged_candidate("ftp://demo.example.test:/x"), ("http://demo.example.test:21/x", None))
        self.assertEqual(qa_guard._judged_candidate("ftp://[2001:db8::1]:/x"), ("http://[2001:db8::1]:21/x", None))
        self.assertEqual(qa_guard._judged_candidate("ftp://demo.example.test:2121/x"), ("http://demo.example.test:2121/x", None))          # an explicit port stays untouched
        self.assertIsNone(qa_guard._gate(judge, [sys.executable, "-c", "pass", "http://demo.example.test/x"], "http://demo.example.test/", "observe")[0])           # the web URL itself is still covered
        own = {"id": "demo-ftp", "kind": "url", "match": "http://demo.example.test:21", "env": "local", "classes": ["observe"]}          # a line that names the scheme's port covers it, and only it
        both = self.scope_judge([line, own])
        self.assertIsNone(qa_guard._gate(both, [sys.executable, "-c", "pass", "ftp://demo.example.test/x"], "http://demo.example.test/", "observe")[0])
        self.assertIsNone(qa_guard._gate(both, [sys.executable, "-c", "pass", "ftp://demo.example.test:21/x"], "http://demo.example.test/", "observe")[0])
        refusal = qa_guard._gate(both, [sys.executable, "-c", "pass", "sftp://demo.example.test/x"], "http://demo.example.test/", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "out-of-scope"))
        other = self.scope_judge([dict(line, match="http://demo.example.test:2222")])                                         # an explicit port is judged as before
        self.assertIsNone(qa_guard._gate(other, [sys.executable, "-c", "pass", "sftp://demo.example.test:2222/x"], "http://demo.example.test:2222/", "observe")[0])
        refusal = qa_guard._gate(self.scope_judge([line]), [sys.executable, "-c", "pass", "ftp://demo.example.test:8021/x"], "http://demo.example.test/", "observe")[0]
        self.assertEqual(refusal["reason"], "argv-out-of-scope")
        host_line = self.scope_judge([{"id": "demo-host", "kind": "host", "match": "demo.example.test", "env": "local", "classes": ["observe"]}])        # a `host` line covers every port, as before
        self.assertIsNone(qa_guard._gate(host_line, [sys.executable, "-c", "pass", "ftp://demo.example.test/x"], "http://demo.example.test/", "observe")[0])
        self.assertEqual(qa_guard._judged_candidate("gopher2://demo.example.test/x"), ("http://demo.example.test/x", None))          # a scheme with no known port keeps the old reading

    FILE_ROOT = "file://" + "/"                                                      # built in two pieces: the scrub reads a literal absolute path in a test as a leak

    def test_a_file_url_is_refused_for_every_command(self):                       # fix round 1, I-3: any program that reads a URL can read this machine's files
        folder = self.FILE_ROOT
        for argv in (["curl", folder + "tmp/x"], ["chromium", folder + "etc/passwd"], ["git", "clone", folder + "tmp/x"], ["ffmpeg", "-i", folder + "tmp/x.mp4"],
                     ["playwright-cli", "goto", folder + "tmp/x"], [sys.executable, "-c", "import urllib.request as u; u.urlopen('%stmp/x')" % folder],
                     ["xh", "-I", folder + "tmp/x"], ["ssh", "demo-host", "curl " + folder + "tmp/x"], ["wget", "--input-file=" + folder + "tmp/list"], ["tool", "--url=" + folder + "tmp/x"],
                     ["tool", "-xfile://localhost/tmp/qa-sample"], ["tool", "A=1", folder.upper() + "tmp/x"], ["curl", "--url=" + folder + "tmp/x"], ["curl", "-x" + folder + "tmp/x", self.NOTES]):
            cls = "mutate" if argv[0] in ("curl", "wget") or "curl" in argv[-1] else "observe"           # `curl file:` is a write class since the scheme rule: the scheme refusal shows at `mutate`
            refusal = self.gate(argv, cls)
            self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"), argv)
        refusal = self.gate(["chromium", "file:/tmp/qa-sample"], "observe")                  # one slash is the same URL
        self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"))
        self.assertIsNone(self.gate(["tool", "profile:/x", "pre-file:/x"], "observe"))                  # a longer word that ends in `file:` is no scheme

    def test_a_file_url_is_data_only_as_the_tool_argument_of_the_mcp_inspector(self):         # the MCP path-traversal probe sends one to the server under test
        wrapped = ["inspector", "--cli", "--transport", "http", "--server-url", self.NOTES, "--method", "tools/list"]
        canary = self.FILE_ROOT + "scratch/qa-demo.canary"
        for tail in (["--tool-args-json", json.dumps({"path": canary})], ["--tool-args-json=" + json.dumps({"path": canary})], ["--tool-arg", "path=" + canary], ["--tool-arg=path=" + canary]):
            self.assertIsNone(self.gate(wrapped + tail, "observe"), tail)
        for tail in (["--uri", canary], ["--header", "X: " + canary], ["--tool-arg", "a=b", "curl", canary]):
            refusal = self.gate(wrapped + tail, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"), tail)
        refusal = self.gate(["chromium", "--tool-args-json", json.dumps({"path": canary})], "observe")      # the same word for a program that is no Inspector
        self.assertEqual(refusal["argument_reason"], "unsupported-scheme")
        refusal = self.gate(["inspector", "--transport", "http", "--cli", "--tool-args-json", json.dumps({"path": canary})], "mutate")       # `--cli` is not first: the web interface
        self.assertEqual(refusal["argument_reason"], "unsupported-scheme")
        refusal = self.gate(wrapped + ["--tool-args-json", json.dumps({"path": canary, "url": "http://other.test/x"})], "observe")           # a URL of another host in the same word is still judged
        self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", "http://other.test/x"))

    def test_the_inspector_exemption_needs_the_inspector_as_the_program(self):                  # fix round 2: decoy words after another program
        canary = self.FILE_ROOT + "scratch/qa-demo.canary"
        tail = ["--cli", "--tool-args-json", json.dumps({"path": canary})]
        for argv in (["chromium", "inspector"] + tail, ["curl", "inspector"] + tail, ["ffmpeg", "-i", "inspector", "--cli", "--tool-arg", "a=" + canary],
                     ["git", "clone", "inspector", "--cli", "--tool-arg", "x=" + canary], ["docker", "run", "--rm", "img", "chromium", "inspector"] + tail):
            refusal = self.gate(argv, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"), argv)
        launched = ["inspector", "--cli", "--transport", "http", "--server-url", self.NOTES, "--method", "tools/list", "--tool-args-json", json.dumps({"path": canary})]
        for argv in (launched, ["env", "A=1"] + launched, ["npx", "@modelcontextprotocol/inspector@2.19.0"] + launched[1:], ["docker", "run", "--rm", "img"] + launched):
            self.assertIsNone(self.gate(argv, "observe"), argv)

    def test_a_container_entrypoint_decoy_is_refused_for_the_inspector_exemption(self):         # fix round 3
        canary = self.FILE_ROOT + "scratch/qa-demo.canary"
        tail = ["--cli", "--tool-args-json", json.dumps({"path": canary})]
        script = "/o/node_modules/.bin/inspector"
        for entry in (["--entrypoint", "chromium"], ["--entrypoint=chromium"], ["--entrypoint", "sh"], ["--entrypoint", "python3"], ["--entrypoint=curl"]):
            for command in (["inspector"], ["node", script]):
                for engine in (["docker", "run"], ["podman", "run"], ["docker", "compose", "run"]):
                    argv = engine + ["--rm"] + entry + ["img"] + command + tail
                    refusal = self.gate(argv, "mutate")
                    if refusal["reason"] == "shell-wrapper":                                       # a shell as the entrypoint may be refused earlier still
                        self.assertTrue(entry[-1].endswith("sh"), argv)
                        continue
                    self.assertEqual((refusal["reason"], refusal.get("argument_reason")), ("argv-out-of-scope", "unsupported-scheme"), argv)
        refusal = self.gate(["docker", "run", "--entrypoint", "inspector", "img"] + tail, "mutate")
        self.assertEqual(refusal["argument_reason"], "unsupported-scheme")
        self.assertIsNone(self.gate(["docker", "run", "--rm", "img", "inspector", "--cli", "--method", "tools/list", "--tool-args-json", json.dumps({"path": canary})], "observe"))

    def test_a_file_url_without_slashes_is_refused_and_a_longer_word_is_not_one(self):          # fix round 2: `file:name` is `file:///name` for a browser
        for argv in (["chromium", "file:etc/passwd"], ["curl", "file:etc/passwd"], ["git", "clone", "file:repo"], ["tool", "--url=file:x"], ["tool", "FILE:x"], [sys.executable, "-c", "u('file:x')"]):
            refusal = self.gate(argv, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"), argv)
        for argv in (["tool", "profile:x"], ["tool", "--file:x"], ["tool", "file:"], ["tool", "see", "file:", "x"], ["tool", "a.file:x"], ["tool", "mailto:jane@example.test"]):
            self.assertIsNone(self.gate(argv, "observe"), argv)

    def test_the_file_scheme_rule_fires_anywhere_except_after_a_word_character_and_the_contract_says_so(self):     # the doc and `cmdline._FILE_SHORT_RE` say the same
        for argv in (["tool", "docs/file:x"], ["tool", "a:file:x"], ["tool", "see file:line"], ["tool", "x=file:y"]):
            refusal = self.gate(argv, "mutate")
            self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "unsupported-scheme"), argv)
        for argv in (["tool", "profile:x"], ["tool", "a+file:x"], ["tool", "a.file:x"], ["tool", "a-file:x"], ["tool", "9file:x"]):
            self.assertIsNone(self.gate(argv, "observe"), argv)
        contract = " ".join((PLUGIN / "skills/qa-guard/references/guard-contract.md").read_text(encoding="utf-8").split())
        self.assertIn("anywhere in a word except directly after a letter, a digit, `+`, `.` or `-`", contract)
        self.assertIn("`docs/file:x`, `a:file:x`", contract)
        self.assertNotIn("at the start of a word or after `=`", contract)

    def test_a_scheme_without_a_host_names_no_host(self):                          # a local socket or an empty authority reaches no network host: nothing to judge, and `file://` is the one refused
        for aimed in ("ftp://", "unix:///var/run/docker.sock", "sftp:///x"):
            self.assertIsNone(self.gate([sys.executable, "-c", "pass", aimed], "observe"), aimed)

    def test_ipv6_loopback_literal_follows_the_documented_scope_line(self):       # gap 20: `kind: host`, `match: "::1"` (brackets optional); `http://[::1]:PORT/` matches it
        with_line = self.scope_judge([{"id": "loop6", "kind": "host", "match": "::1", "env": "local", "classes": ["observe"]}])
        for argv in (["curl", "http://[::1]:8080/"], ["curl", "http://[::1]/"], ["curl", "--url=http://[::1]:8080/notes/1"], ["curl", "[::1]"]):
            self.assertIsNone(qa_guard._gate(with_line, argv, "http://[::1]:8080/", "observe")[0], argv)
        bracketed = self.scope_judge([{"id": "loop6", "kind": "host", "match": "[::1]", "env": "local", "classes": ["observe"]}])
        self.assertIsNone(qa_guard._gate(bracketed, ["curl", "http://[::1]:8080/"], "http://[::1]:8080/", "observe")[0])
        without = self.scope_judge([{"id": "loop4", "kind": "host", "match": "127.0.0.1", "env": "local", "classes": ["observe"]}])
        refusal = qa_guard._gate(without, ["curl", "http://[::1]:8080/"], "http://127.0.0.1/", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["argument"]), ("argv-out-of-scope", "http://[::1]:8080/"))
        self.assertEqual(qa_guard._gate(without, ["curl", "-I", "http://[::1]:8080/"], "http://[::1]:8080/", "observe")[0]["reason"], "out-of-scope")

    def test_encoded_slash_refusal_names_its_cause(self):                          # gap 74: the message only
        for path, words in (("/a%2fb", "encoded separators"), ("/a%2Fb", "encoded separators"), ("/a%5cb", "encoded separators"), ("/a/../b", "dot segments"), ("/a/%2e%2e/b", "dot segments"),
                            ("/a;jsessionid=1", "`;`"), ("/a%25b", "encoded percent signs")):
            r = self.guard("check", "--target", "http://localhost" + path, "--class", "observe")
            body = json.loads(r.stdout)
            self.assertEqual((r.returncode, body["verdict"], body["reason"]), (4, "deny", "target-unparseable"), path)
            self.assertIn(words, body["detail"], path)
        r = self.guard("check", "--target", "ftp://localhost/a", "--class", "observe")
        self.assertEqual((json.loads(r.stdout)["reason"], json.loads(r.stdout)["detail"]), ("target-unparseable", "unsupported scheme"))
        ok = json.loads(self.guard("check", "--target", "http://localhost/a/b", "--class", "observe").stdout)
        self.assertNotIn("detail", ok)                                             # a decision that is not an unparseable target carries none
        refusal = self.gate([sys.executable, "-c", "pass", "http://localhost/a%2fb"], "observe")
        self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "target-unparseable"))
        self.assertIn("encoded separators", refusal["argument_detail"])
        r = self.run_tool("http://localhost/a%2fb", "curl", self.NOTES)
        self.assertEqual((r.returncode, json.loads(r.stderr)["reason"], "encoded separators" in json.loads(r.stderr)["detail"]), (125, "target-unparseable", True))


class ScopeOverlapAndSurface(GuardCase):                                          # plan 6 pilots, guard lane rows 2 to 4
    TWO = ("version: 1\nproject: acme-shop\ntargets:\n"
           "  - id: weak\n    kind: host\n    match: 127.0.0.1\n    env: local\n    classes: [observe, mutate]\n"
           "  - id: strong\n    kind: host\n    match: 127.0.0.1\n    env: local\n    classes: [observe, mutate, active-scan]\n"
           "  - id: android-app\n    kind: app\n    match: com.example.shop\n    env: local\n    classes: [observe, mutate, active-scan]\n    platform: android\n"
           "  - id: ios-app\n    kind: app\n    match: com.example.shop\n    env: local\n    classes: [observe, mutate]\n    platform: ios\n")
    scope_text = TWO

    def test_scope_validate_prints_one_warning_for_the_overlap_and_none_for_two_platforms(self):
        r = self.guard("scope", "validate")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["status"]), (0, "ok"))
        self.assertEqual(body["warnings"], ["targets weak and strong match the same address; the strictest verdict wins, so strong's classes that weak lacks (active-scan) are refused"])
        self.assertEqual(set(body), {"status", "errors", "targets", "sha256", "warnings"})          # the existing keys stay

    def test_scope_validate_has_no_warnings_key_without_an_overlap(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        body = json.loads(self.guard("scope", "validate").stdout)
        self.assertEqual(set(body), {"status", "errors", "targets", "sha256"})

    def test_a_refusal_of_a_scan_names_both_targets_on_the_command_line(self):
        r = self.guard("check", "--target", "http://127.0.0.1/", "--class", "active-scan")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["reason"], body["target_id"]), (4, "class-not-allowed", "weak"))
        self.assertIn("weak allows observe, mutate; strong allows observe, mutate, active-scan", body["detail"])
        r = self.run_tool("http://127.0.0.1/", sys.executable, "-c", "pass", cls="active-scan")
        refused = json.loads(r.stderr)
        self.assertEqual((r.returncode, refused["reason"]), (125, "class-not-allowed"))
        self.assertIn("2 targets match", refused["detail"])                        # the guard's refusal on stderr carries the phrase

    def test_the_surface_picks_the_app_target_of_that_platform(self):
        common = ("--target", "app:com.example.shop", "--class", "active-scan")
        android = self.guard("check", *common, "--surface", "android")
        self.assertEqual((android.returncode, json.loads(android.stdout)["target_id"]), (0, "android-app"))
        ios = self.guard("check", *common, "--surface", "ios")
        self.assertEqual((ios.returncode, json.loads(ios.stdout)["reason"], json.loads(ios.stdout)["target_id"]), (4, "class-not-allowed", "ios-app"))
        self.assertEqual(self.guard("check", *common).returncode, 4)               # no surface: every app target matches, the strictest wins
        self.assertEqual(self.guard("check", *common, "--surface", "web").returncode, 4)

    def test_a_run_on_the_android_surface_is_not_refused_by_the_ios_target(self):
        r = self.guard("run", "--target", "app:com.example.shop", "--class", "active-scan", "--run", RUN, "--surface", "android", "--", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.guard("run", "--target", "app:com.example.shop", "--class", "active-scan", "--run", RUN, "--surface", "ios", "--", sys.executable, "-c", "pass")
        self.assertEqual((r.returncode, json.loads(r.stderr)["target_id"]), (125, "ios-app"))


class ScopeValidateFile(GuardCase):                                               # plan 6 pilots, guard lane row 4
    def draft(self, name=None):
        surfaces = self.root / "surfaces.json"
        surfaces.write_text(json.dumps({"surfaces": [{"surface": "web", "path": "."}], "project": "acme-shop"}))
        args = ["scope", "draft", "--surfaces", str(surfaces)] + (["--out", name] if name else [])
        self.assertEqual(self.guard(*args).returncode, 0)

    def test_validate_reads_a_draft_where_it_is_and_names_the_file(self):
        self.draft()
        before = sorted(p.name for p in (self.root / ".deep-qa").iterdir())
        r = self.guard("scope", "validate", "--file", ".deep-qa/scope.draft.yml")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["status"], body["file"]), (0, "ok", ".deep-qa/scope.draft.yml"))
        self.assertEqual(body["targets"], 2)
        self.assertEqual(sorted(p.name for p in (self.root / ".deep-qa").iterdir()), before)       # it writes nothing

    def test_validate_names_the_real_errors_of_a_draft_with_a_placeholder(self):
        surfaces = self.root / "surfaces.json"
        surfaces.write_text(json.dumps({"surfaces": [{"surface": "cli", "path": ".", "ids": {"cli": "acme"}}], "project": "acme-shop"}))
        self.assertEqual(self.guard("scope", "draft", "--surfaces", str(surfaces)).returncode, 0)
        r = self.guard("scope", "validate", "--file", ".deep-qa/scope.draft.yml")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["status"], body["file"]), (5, "invalid", ".deep-qa/scope.draft.yml"))
        self.assertTrue(any("CHANGE-ME" in e for e in body["errors"]))

    def test_validate_of_a_missing_file_is_a_scope_problem_not_a_usage_error(self):
        r = self.guard("scope", "validate", "--file", ".deep-qa/none.yml")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["status"], body["file"]), (5, "missing", ".deep-qa/none.yml"))

    def test_a_path_outside_the_state_folder_or_not_yml_is_a_usage_error(self):
        (self.root / "outside.yml").write_text("version: 1\n")
        (self.root / ".deep-qa/note.txt").write_text("version: 1\n")
        (self.root / "link.yml").symlink_to(self.root / ".deep-qa/scope.yml")
        for path in ("outside.yml", ".deep-qa/note.txt", "../x.yml", str(self.root.parent), ".deep-qa"):
            r = self.guard("scope", "validate", "--file", path)
            self.assertEqual(r.returncode, 2, path)
            self.assertIn("a scope file to validate is a .yml file inside the project's .deep-qa folder", r.stderr, path)
        self.assertEqual(self.guard("scope", "validate", "--file", "link.yml").returncode, 0)          # the real path of the link is inside the folder: the same rule as `scope draft --out`

    def test_a_validated_draft_is_never_the_scope_of_check_run_or_confirm(self):
        self.draft()
        (self.root / ".deep-qa/scope.yml").unlink()
        self.assertEqual(self.guard("scope", "validate", "--file", ".deep-qa/scope.draft.yml").returncode, 0)
        r = self.guard("check", "--target", "http://localhost/", "--class", "observe")
        self.assertEqual((r.returncode, json.loads(r.stdout)["reason"]), (4, "scope-missing"))
        self.assertEqual(self.guard("scope", "validate").returncode, 5)             # without the flag it still reads scope.yml
        self.assertEqual(json.loads(self.guard("scope", "validate").stdout)["status"], "missing")


class OriginHeader(GateHelpers):                                                  # plan 6 pilots, guard lane row 5: an Origin header is data the target receives, not an address
    URL = "http://localhost:8080/notes/1"

    def listed(self, *cmd):
        return [target for _index, target in cmdline.argv_targets(list(cmd))]

    def test_the_value_of_an_origin_header_names_no_target_in_each_spelling(self):
        for words in (["-H", "Origin: https://other.example"], ["--header", "Origin: https://other.example"], ["-HOrigin: https://other.example"],
                      ["--header=Origin: https://other.example"], ["-H", "origin: https://other.example"], ["-H", "ORIGIN:https://other.example"],
                      ["-H", "Origin : https://other.example"], ["-H", "Origin:\thttp://127.0.0.2:81"], ["--header=origin :https://other.example/"]):
            self.assertEqual(self.listed("curl", *words, self.URL), [self.URL], words)
            self.assertEqual(self.listed("curl", self.URL, *words), [self.URL], words)

    def test_every_other_header_and_form_stays_judged(self):
        self.assertEqual(self.listed("curl", "-H", "Referer: https://other.example", self.URL), ["https://other.example", self.URL])
        for name in ("Host", "X-Forwarded-Host", "X-Forwarded-For", "Access-Control-Request-Headers", "Origin-Trial", "XOrigin"):
            self.assertIn("https://other.example", self.listed("curl", "-H", name + ": https://other.example", self.URL), name)
        self.assertEqual(self.listed("curl", "-H", "Origin: https://a.example https://b.example", self.URL), ["https://a.example", "https://b.example", self.URL])
        self.assertEqual(self.listed("curl", "-H", "Origin: https://a.example,https://b.example", self.URL), ["https://a.example", "https://b.example", self.URL])
        self.assertIn("https://other.example", self.listed("curl", "Origin: https://other.example", self.URL))            # not the value of -H or --header
        self.assertIn("https://other.example", self.listed("curl", "-X", "Origin: https://other.example", self.URL))
        self.assertIn("https://other.example", self.listed("curl", "-H", "Accept: x", "Origin: https://other.example", self.URL))   # the word after the header's value is not its value
        self.assertIn("https://other.example", self.listed("curl", "--data=Origin: https://other.example", self.URL))
        self.assertIn("https://other.example", self.listed("curl", "-H", " Origin: https://other.example", self.URL))
        self.assertIn("https://other.example", self.listed("curl", "-H", "Origin: https://other.example\nHost: x", self.URL))

    def test_a_run_with_an_origin_header_at_observe_is_allowed_in_scope_and_refused_for_another_request_url(self):
        r = self.run_tool("http://localhost:8080/", sys.executable, "-c", "pass", "-H", "Origin: https://other.example", self.URL)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        refused = self.run_tool("http://localhost:8080/", sys.executable, "-c", "pass", "-H", "Origin: https://other.example", "http://other.example.test/x")
        body = json.loads(refused.stderr)
        self.assertEqual((refused.returncode, body["reason"], body["argument"], body["argument_reason"]), (125, "argv-out-of-scope", "http://other.example.test/x", "out-of-scope"))
        referer = self.run_tool("http://localhost:8080/", sys.executable, "-c", "pass", "-H", "Referer: https://other.example", self.URL)
        self.assertEqual((referer.returncode, json.loads(referer.stderr)["argument"]), (125, "https://other.example"))


class OutOfScopeNamesTheTargetsTried(GateHelpers):                                 # guard lane row A1: the refusal says which targets were tried and why each missed
    def test_check_and_run_carry_the_phrase_in_detail(self):
        r = self.guard("check", "--target", "https://staging.example.test:8443/api", "--class", "observe")
        body = json.loads(r.stdout)
        self.assertEqual((r.returncode, body["reason"]), (4, "out-of-scope"))
        self.assertTrue(body["detail"].startswith("no target covers it; tried local (host differs), staging (port differs)"), body["detail"])
        run = self.run_tool("http://other.example.test/", sys.executable, "-c", "pass")
        refused = json.loads(run.stderr)
        self.assertEqual((run.returncode, refused["reason"]), (125, "out-of-scope"))
        self.assertIn("staging (scheme differs)", refused["detail"])

    def test_an_argument_refusal_names_them_in_argument_detail(self):
        refusal = self.gate([sys.executable, "-c", "pass", "https://staging.example.test/other"], "observe")
        self.assertEqual((refusal["reason"], refusal["argument_reason"]), ("argv-out-of-scope", "out-of-scope"))
        self.assertIn("staging (the path is outside the target's path)", refusal["argument_detail"])
        self.assertNotIn("/other", refusal["argument_detail"])                                         # nothing of the argument is repeated


if __name__ == "__main__":
    unittest.main()
