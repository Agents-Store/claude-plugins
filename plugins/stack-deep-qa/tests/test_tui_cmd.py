"""Plan 5, task 11: `tui_cmd.py`, the terminal driver (tui-test, with tmux as the fallback).

No test starts Docker, a terminal or a driver: the `RUNNER` seam answers what the guard command would have run, with the recorded shapes of `tests/fixtures/tui/` (the tui-test answers are written to the
documented `{"ok": true, "data": ...}` form; the real shape of `data` is Task 19's to record). The commands are built by the real `target_run.argv`, read by the real guard readers
(`tools.tui_test_class`, `tools.tmux_class`) and judged by the real gate (`qa_guard._gate`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_discover
import cli_results
import cmdkit
import importkit
import provision
import qa_guard
import secrets_scrub
import target_run
import termtext
import tools
import tui_cmd
from test_cli_discover import scope_text
from test_target_run import fixture_lock

RUN = "20261204-101500-abcd"
FIX = FIXTURES / "tui"
CLI_FIX = FIXTURES / "cli"
ESC = chr(27)
BEL = chr(7)
CONTAINER = "qa-%s-tui" % RUN
TUI = "/" "opt/tui-test/tui-test"


def answer(data, ok=True):
    return (0, json.dumps({"ok": ok, "data": data}).encode(), b"")


def fixture_answer(name):
    return (0, (FIX / name).read_bytes(), b"")


def live_answer(name):
    """What the pinned tui-test printed in the live run (task 19, `tests/fixtures/tui/live/driver-*.json`) and the exit code it had."""
    code = int((FIX / "live" / name.replace(".json", ".exit")).read_text())
    return (code, (FIX / "live" / name).read_bytes(), b"")


def live_driver(words):
    """The live answer for the words of one `docker exec` of tui-test: the table names the commands, the recordings are what the real binary said."""
    kind = words[3:] if words[:1] == (TUI,) else words
    names = [w for w in kind if not w.startswith("-") and w != RUN]
    if names[:1] == ["text"]:
        return live_answer("driver-running-text-answer.json")
    if names[:1] == ["state"]:
        return live_answer("driver-exited-state-answer.json")
    if names[:2] == ["get", "clipboard"]:
        return live_answer("driver-running-get-clipboard.json")
    if names[:2] == ["get", "title"]:
        return live_answer("driver-running-get-title.json")
    if names[:2] == ["expect", "text"] and "NoSuchText" in words:
        return live_answer("driver-running-expect-text.json")
    return live_answer("driver-running-type-answer.json")                                    # `{"ok":true}`: what `run`, `type`, `key press`, `expect text`, `wait exit` and `close` answer


class Seam:
    """The runner seam. `handle(kind, inner)` answers a guard command: kind is `run` (a `docker run`), `exec` (a `docker exec`) or `probe` (a `docker run --rm`, the `tmux -V` probe)."""

    def __init__(self, judge=None):
        self.judge = judge
        self.calls = []
        self.rm = []
        self.running = ["true"]
        self.version = "tmux 3.2a\n"
        self.exec = lambda words: (0, b"", b"")
        self.events = []
        self.rm_code = 0

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        if argv[:3] == ["docker", "rm", "-f"]:
            self.rm.append(argv[3])
            self.events.append("rm")
            return self.rm_code, "", "" if self.rm_code == 0 else "error"
        if argv[:2] == ["docker", "ps"]:
            return 0, "", ""
        if argv[:2] == ["docker", "inspect"]:
            return 0, (self.running.pop(0) if len(self.running) > 1 else self.running[0]) + "\n", ""
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            inner = argv[argv.index("--") + 1:]
            cls = argv[argv.index("--class") + 1]
            record = {"argv": argv, "inner": inner, "cls": cls, "kw": kw}
            self.calls.append(record)
            if self.judge is not None:
                refusal = qa_guard._gate(self.judge, inner, "cli:shopctl", cls)[0]
                if refusal is not None:
                    return 125, b"", json.dumps(refusal).encode() + b"\n"
            if inner[:2] == ["docker", "exec"]:
                self.events.append("exec")
                return self.exec(tuple(inner[3:]))
            if "-d" in inner:
                self.events.append("start")
                return 0, "0123456789ab\n", ""
            self.events.append("probe")
            return (0, self.version.encode(), b"") if self.version is not None else (127, b"", b"")
        return 0, "", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "dist/shopctl": "#!/bin/sh\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.seam = Seam()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.seam).start()
        mock.patch.object(tui_cmd, "SLEEP", lambda s: None).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        self.tools_env = self.install_tui()
        mock.patch.dict(os.environ, self.tools_env).start()

    def install_tui(self):
        env = {"DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}
        entry = self.lock["tools"]["tui-test"]
        asset = provision._asset("tui-test", entry)
        base = provision.install_dir("tui-test", self.lock, env)
        base.mkdir(parents=True)
        (base / asset["path"]).write_text("#!/bin/sh\n")
        os.chmod(base / asset["path"], 0o755)
        provision._write_marker(base, "tui-test", entry, sha256=asset["sha256"])
        return env

    def main(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return tui_cmd.main(["--root", str(self.root), *args])

    def judge(self):
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)

    def session(self):
        return json.loads((self.run_dir / "cli/tui/session.json").read_text())

    def up(self, driver="tui-test"):
        self.assertEqual(self.main("up", "--run", RUN, "--target", "cli:shopctl", "--driver", driver, "--", "ui"), 0, self.err.getvalue())

    def candidates(self):
        return cli_results.candidates(self.run_dir / "cli", run_dir=self.run_dir)


class Table(unittest.TestCase):
    def test_tui_driver_commands_come_from_one_table(self):
        for action, words in tui_cmd.TUI_COMMANDS.items():
            built = tui_cmd.tui_words(action, session=RUN)
            self.assertEqual(built[:2], ["--session", RUN])
            self.assertEqual(built[2:2 + len(words)], list(words), action)
        changed = dict(tui_cmd.TUI_COMMANDS, type=("zz-type",), press=("zz-press",), viewport=("zz", "view"), run=("zz-run",))
        with mock.patch.object(tui_cmd, "TUI_COMMANDS", changed):                                                           # nothing else holds a copy of the words: the builders follow the table
            self.assertEqual(tui_cmd.tui_words("type", "hi", session=RUN), ["--session", RUN, "zz-type", "--json", "--", "hi"])
            self.assertEqual(tui_cmd.tui_words("press", "Enter", session=RUN)[2], "zz-press")
            self.assertEqual(tui_cmd.tui_words("viewport", session=RUN)[2:4], ["zz", "view"])
            self.assertEqual(tui_cmd.tui_run_words(RUN, ["shopctl"])[:3], ["--session", RUN, "zz-run"])                      # the spawn too
        # the words of the pinned tui-test 0.1.1 as `agent-context` and the live session named them (recorded in tests/fixtures/tui/live): flags before the guard, values after it
        self.assertEqual(tui_cmd.tui_words("expect_text", "Orders", session=RUN, timeout_ms=5000), ["--session", RUN, "expect", "text", "--timeout", "5000", "--json", "--", "Orders"])
        self.assertEqual(tui_cmd.tui_words("viewport", session=RUN), ["--session", RUN, "text", "--json"])                   # the screen is `text`: `get viewport` is only the scroll position
        self.assertEqual(tui_cmd.tui_words("press", "Enter", session=RUN), ["--session", RUN, "key", "press", "--json", "--", "Enter"])
        self.assertEqual(tui_cmd.tui_words("state", session=RUN), ["--session", RUN, "state", "--json"])
        self.assertEqual(tui_cmd.tui_words("type", "-x", session=RUN), ["--session", RUN, "type", "--json", "--", "-x"])      # a value that starts with `-` is data after the guard (`type -x --json` is a usage error)
        self.assertEqual(tui_cmd.tui_run_words(RUN, ["shopctl", "ui", "-v"]), ["--session", RUN, "run", "--cols", "120", "--rows", "40", "--", "shopctl", "ui", "-v"])
        self.assertEqual(tui_cmd.tui_start_words(), ["sleep", "86400"])                                                      # `run` returns: something else holds the container up
        with self.assertRaises(ValueError):
            tui_cmd.tui_words("nope", session=RUN)

    def test_every_tui_test_command_of_the_table_is_one_the_real_binary_lists(self):
        context = json.loads((FIX / "live/agent-context-commands.json").read_text())["commands"]          # `tui-test agent-context` of 0.1.1, reduced to the names (recorded live, task 19)
        for action, words in tui_cmd.TUI_COMMANDS.items():
            self.assertIn(words[0], context, action)
            if len(words) == 2:
                listed = context[words[0]].get("subcommands") or context[words[0]]["args"][0]["values"]                   # `get` takes a field, `key`, `expect` and `wait` a subcommand
                self.assertIn(words[1], listed, action)
        self.assertNotIn("exit-code", {w for words in tui_cmd.TUI_COMMANDS.values() for w in words})          # `expect exit-code` fails for a `run` session: "no command exit code tracked yet"
        self.assertNotIn("viewport", {w for words in tui_cmd.TUI_COMMANDS.values() for w in words})           # `get viewport` is only the scroll position

    def test_the_module_says_what_the_driver_does_and_the_classes_it_says_are_the_readers(self):
        text = tui_cmd.__doc__
        for stale in ("get viewport", "UNVERIFIED", "run <program>`; the screen"):
            self.assertNotIn(stale, text)
        for word in ("`sleep`", "`text`", "`state`", "`mutate`", "KEEP_ALIVE"):
            self.assertIn(word, text)
        for action, wanted in (("viewport", "mutate"), ("state", "mutate"), ("type", "mutate"), ("press", "mutate"), ("clipboard", "observe"), ("title", "observe")):
            values = ("x",) if action in ("type", "press") else ()
            self.assertEqual(tools.tui_test_class(tui_cmd.tui_words(action, *values, session=RUN)), wanted, action)

    def test_the_tape_subcommand_is_never_built(self):
        self.assertNotIn("tape", {w for words in tui_cmd.TUI_COMMANDS.values() for w in words})
        with self.assertRaises(ValueError):
            tui_cmd.tui_words("tape", "demo.tape", session=RUN)
        for action in tui_cmd.TUI_COMMANDS:
            words = tui_cmd.tui_words(action, session=RUN)
            self.assertNotIn("tape", words)
            self.assertNotEqual(tools.tui_test_class(words), "exploit", action)                                                      # the real reader never reads `exploit` for what this builds
        # the reader does read a tape as exploit, so the check above can fail; and a typed word `tape` is text, not the command
        self.assertEqual(tools.tui_test_class(["--session", RUN, "tape", "run", "x"]), "exploit")
        self.assertEqual(tools.tui_test_class(tui_cmd.tui_words("type", "tape", session=RUN)), "mutate")
        source = (CLIQA / "tui_cmd.py").read_text()
        self.assertNotIn('"tape"', source.split("TUI_COMMANDS: Dict", 1)[1].split("TUI_JSON", 1)[0])

    def test_step_values_are_checked_before_anything_is_built(self):
        for bad in ("", "a\nb", "a\x1b[2J", "x" * 300, "caf\x85"):
            with self.assertRaises(ValueError):
                tui_cmd.check_text(bad)
        self.assertEqual(tui_cmd.check_text("caf\u00e9 100%"), "caf\u00e9 100%")
        for bad in ("", "Enter;ls", "a b", "x" * 30, "-Enter"):
            with self.assertRaises(ValueError):
                tui_cmd.check_key(bad)
        for good in ("Enter", "Up", "C-c", "Ctrl+C", "F10"):
            self.assertEqual(tui_cmd.check_key(good), good)

    def test_the_answers_are_read_by_shape_and_an_answer_not_understood_is_not_an_empty_screen(self):
        self.assertEqual(tui_cmd.lines_of({"lines": ["a", "b"]}), ["a", "b"])
        self.assertEqual(tui_cmd.lines_of({"viewport": {"text": "a\nb"}}), ["a", "b"])
        self.assertEqual(tui_cmd.lines_of([{"text": "a"}, "b"]), ["a", "b"])
        self.assertIsNone(tui_cmd.lines_of({"cols": 80}))
        self.assertIsNone(tui_cmd.lines_of(None))
        self.assertEqual(tui_cmd.text_of(None), "")
        self.assertEqual(tui_cmd.text_of({"title": "shop"}), "shop")
        self.assertIsNone(tui_cmd.text_of({"x": 1}))
        self.assertEqual(tui_cmd.exit_of({"exit_code": 139}), 139)
        self.assertEqual(tui_cmd.exit_of({"state": {"exitCode": 2}}), 2)
        self.assertIsNone(tui_cmd.exit_of({"cols": 80}))
        for raw, ok in ((b"", False), (b"nope", False), (b'{"ok": false, "error": "no session"}', False), (b"[1]", False), (b'{"ok": true, "data": {"a": 1}}', True)):
            self.assertEqual(tui_cmd.parse_answer(raw)[1], ok, raw)

    def test_a_tmux_version_below_three_one_is_unsupported_with_the_reason(self):
        for text, ok in (("tmux 3.2a\n", True), ("tmux 3.1\n", True), ("tmux 3.1c", True), ("tmux next-3.4", True), ("tmux 3.8a", True), ("tmux 3.0a", False), ("tmux 2.9a", False), ("tmux master", False), ("", False),
                         ("sh: tmux: not found", False)):
            self.assertEqual(tui_cmd.tmux_supported(text)[0], ok, text)
        self.assertIn("no tmux >= 3.1 in the image", tui_cmd.tmux_supported("tmux 3.0a")[1])
        self.assertIn("3.0", tui_cmd.tmux_supported("tmux 3.0a")[1])


class Containers(Base):
    def test_tui_runs_inside_the_container_with_a_pty_and_no_network(self):
        self.seam.judge = self.judge()
        self.up()
        start = next(c for c in self.seam.calls if "-d" in c["inner"])
        inner = start["inner"]
        self.assertEqual(start["cls"], "mutate")
        self.assertIn("-t", inner)                                                                                          # a PTY
        self.assertEqual(inner[inner.index("--network") + 1], "none")
        for flag in ("--rm", "--read-only", "ALL", "no-new-privileges"):
            self.assertIn(flag, inner)
        mounts = [inner[i + 1] for i, a in enumerate(inner) if a == "-v"]
        self.assertIn("%s:%s:ro" % (os.path.realpath(provision.install_dir("tui-test", self.lock, self.tools_env)), tui_cmd.TUI_MOUNT), mounts)    # the pinned archive's folder, read-only
        self.assertEqual([m for m in mounts if m.endswith(":rw")], ["%s:/scratch:rw" % (self.run_dir / "cli/tui-scratch")])
        entry = inner.index("--entrypoint=sleep")
        self.assertEqual(inner[entry + 2:], ["86400"])                                                                      # `tui-test run` returns, so the container's main process only holds it up
        spawn = next(c for c in self.seam.calls if c["inner"][:2] == ["docker", "exec"])                                    # the program starts in an exec of that container, through the guard at the real reader's class
        self.assertEqual(spawn["inner"][2:], [CONTAINER, TUI, "--session", RUN, "run", "--cols", "120", "--rows", "40", "--", "shopctl", "ui"])
        self.assertEqual((spawn["cls"], tools.required_class(spawn["inner"])), ("mutate", "mutate"))
        self.assertEqual(inner[inner.index("--name=%s" % CONTAINER)], "--name=%s" % CONTAINER)
        self.assertNotEqual(inner[inner.index("--user") + 1].split(":")[0], "0")
        self.assertIn("TERM=xterm-256color", inner)
        self.assertEqual(self.session()["driver"], "tui-test")
        self.assertEqual(self.session()["container"], CONTAINER)
        self.assertIsNone(tools.required_class(inner))                                                                       # a container that only sleeps names no tool: the class it runs at is the one the guard was asked for (the real gate above judged it at `mutate`)

    def test_a_mount_of_the_driver_is_accepted_only_for_the_provisioners_own_install(self):
        mount = provision.Mount(provision.Path(os.path.realpath(provision.install_dir("tui-test", self.lock, self.tools_env))), "/" "opt/tui-test", "ro")
        provision.check_tool_mount(mount, self.lock, self.tools_env)
        copy = make_project(self, {"tui-test": "x"})
        for bad in (provision.Mount(copy, "/" "opt/tui-test", "ro"), provision.Mount(mount.src, "/" "opt/tui-test", "rw"), provision.Mount(mount.src, "/" "opt/other", "ro")):
            with self.assertRaises(ValueError):
                provision.check_tool_mount(bad, self.lock, self.tools_env)
        with self.assertRaises(ValueError):                                                                                 # only the drivers of the lock's two groups: any other release tool is no tool mount
            provision.check_tool_mount(provision.Mount(mount.src, "/" "opt/ast-grep", "ro"), self.lock, self.tools_env)

    def test_the_driver_that_is_not_installed_is_a_clear_stop_and_auto_falls_back(self):
        os.environ["DEEP_QA_TOOLS_DIR"] = str(make_project(self, {}))                                                         # nothing installed here
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tui-test", "--", "ui"), 4)
        self.assertIn("provision.py install --tool tui-test", self.err.getvalue())
        self.assertEqual(self.main("up", "--run", RUN, "--", "ui"), 0, self.err.getvalue())                                  # auto: tmux 3.2a is there
        self.assertEqual(self.session()["driver"], "tmux")
        self.assertTrue(any("tui-test" in note for note in self.session()["notes"]))

    def test_a_session_killed_halfway_leaves_no_container(self):
        def killed(argv, **kw):
            if argv[:2] == ["docker", "inspect"]:
                raise SystemExit(143)                                                                                       # SIGTERM turned into an exit by `unwind_on_signals`
            return self.seam(argv, **kw)
        with mock.patch.object(cli_discover, "RUNNER", killed):
            with self.assertRaises(SystemExit):
                self.main("up", "--run", RUN, "--driver", "tui-test", "--", "ui")
        self.assertIn(CONTAINER, self.seam.rm)
        self.assertFalse((self.run_dir / "cli/tui/session.json").exists())

    def test_a_driver_whose_main_process_returns_is_not_a_session(self):
        self.seam.running = ["false"]
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tui-test", "--", "ui"), 4)
        self.assertIn("stopped right after it started", self.err.getvalue())
        self.assertFalse((self.run_dir / "cli/tui/session.json").exists())
        self.assertIn(CONTAINER, self.seam.rm)

    def test_down_removes_the_container_by_name_and_label_and_empties_the_scratch_folder(self):
        self.up()
        scratch = self.run_dir / "cli/tui-scratch"
        (scratch / "left").write_text("x")
        self.assertEqual(self.main("down", "--run", RUN), 0, self.err.getvalue())
        self.assertIn(CONTAINER, self.seam.rm)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertEqual(self.session()["state"], "down")
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 4)                                              # a session that is down takes no step

    def test_dry_run_prints_the_guard_commands_and_changes_nothing(self):
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tui-test", "--dry-run", "--", "ui"), 0, self.err.getvalue())
        printed = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(len(printed), 2)                                                                                   # the container's start and the exec that spawns the program in it
        self.assertEqual([p[p.index("--class") + 1] for p in printed], ["mutate", "mutate"])
        self.assertEqual(printed[1][printed[1].index("--") + 1:][:3], ["docker", "exec", CONTAINER])
        self.assertEqual(self.seam.calls, [])
        self.assertFalse((self.run_dir / "cli/tui").exists())
        self.assertFalse((self.run_dir / "cli/tui-scratch").exists())


class Steps(Base):
    def test_every_step_is_one_docker_exec_through_the_guard_at_the_class_the_real_reader_gives(self):
        self.seam.judge = self.judge()
        self.seam.exec = live_driver
        self.up()
        for args, wanted in ((["type", "hello"], "mutate"), (["press", "Enter"], "mutate"), (["expect-text", "Orders"], "mutate"), (["wait-exit"], "mutate"), (["expect-exit", "1"], "mutate")):
            before = len(self.seam.calls)
            self.assertEqual(self.main("step", "--run", RUN, *args), 0, (args, self.err.getvalue()))
            call = self.seam.calls[before]                                                                                  # the first exec of the step (an exit step reads `state` and `text` after it)
            self.assertEqual((call["cls"], tools.required_class(call["inner"])), (wanted, wanted), args)
            self.assertEqual(call["inner"][:3], ["docker", "exec", CONTAINER])
            self.assertEqual(call["inner"][3], TUI)
        # the snapshot: the screen is `text` (mutate: the reader gives every command but `get` that class), the clipboard and the title are `get` (observe), and the real gate agrees with each
        before = len(self.seam.calls)
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "home"), 0, self.err.getvalue())
        taken = self.seam.calls[before:]
        self.assertEqual([(c["cls"], tools.required_class(c["inner"])) for c in taken], [("mutate", "mutate"), ("observe", "observe"), ("observe", "observe")])
        for call in taken:
            self.assertIsNone(qa_guard._gate(self.judge(), call["inner"], "cli:shopctl", call["cls"])[0])
        typed = tui_cmd.exec_command(cli_discover.Ctx(self.root, RUN, self.run_dir, None, self.lock, os.environ, None), TUI, tui_cmd.tui_words("type", "x", session=RUN))
        refusal = qa_guard._gate(self.judge(), typed, "cli:shopctl", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        self.assertEqual(self.session()["exit"], {"code": 1, "signal": None, "expected": True, "tail": "Acme menu\n  > Orders\n    Customers\n    Quit\nj/k move, Enter shows, q quits"})     # `state` says exited 1, `text` the screen

    def test_an_exit_step_reads_the_programs_code_from_state_and_a_wrong_code_fails_the_step(self):
        self.seam.exec = live_driver
        self.up()
        self.assertEqual(self.main("step", "--run", RUN, "expect-exit", "0"), 4)                                            # the recorded `state` says `exited: 1`
        step = json.loads((self.run_dir / "cli/tui/steps/1.json").read_text())
        self.assertEqual((step["status"], step["why"]), ("failed", "the program exited with 1, not 0"))
        self.assertEqual(self.session()["exit"], {"code": 1, "signal": None, "expected": False, "tail": "Acme menu\n  > Orders\n    Customers\n    Quit\nj/k move, Enter shows, q quits"})
        self.assertFalse(self.session()["complete"])
        self.assertEqual(self.main("step", "--run", RUN, "wait-exit"), 0)                                                   # a wait asks for no code: the session then holds the real one
        self.assertEqual(self.session()["exit"]["code"], 1)

    def test_the_recorded_answers_are_read_as_the_driver_gave_them(self):
        state = json.loads((FIX / "live/driver-exited-state-answer.json").read_text())
        self.assertEqual(tui_cmd.exit_of(state["data"]), 1)                                                                 # `exited`, the key of the real `state`
        self.assertEqual(tui_cmd.exit_of({"exited": None, "exit_signal": 11}), 139)
        self.assertIsNone(tui_cmd.exit_of({"exited": None, "exit_signal": None}))                                           # a program that still runs
        text = json.loads((FIX / "live/driver-running-text-answer.json").read_text())
        self.assertEqual(tui_cmd.lines_of(text["data"])[0], "Acme menu")
        data, ok, why = tui_cmd.parse_answer((FIX / "live/driver-running-expect-text.json").read_bytes())
        self.assertEqual((ok, data), (False, None))
        self.assertIn("timed out after 300ms waiting for 'NoSuchText'", why)                                               # `message` is where the real failure says what happened
        self.assertEqual(tui_cmd.parse_answer((FIX / "live/driver-running-type-answer.json").read_bytes())[1:], (True, ""))      # `{"ok": true}`: no data

    def test_typed_text_is_input_the_step_is_recorded_and_a_url_in_it_goes_through_the_scope(self):
        self.seam.judge = self.judge()
        self.seam.exec = lambda words: answer({})
        self.up()
        hostile = ESC + "]52;c;ZGVtbw==" + BEL                                                                                # joined here
        self.assertEqual(self.main("step", "--run", RUN, "type", "hello world"), 0)
        self.assertEqual(self.main("step", "--run", RUN, "type", hostile), 2)                                               # a control character is never typed: a key is a `press`
        step = json.loads((self.run_dir / "cli/tui/steps/1.json").read_text())
        self.assertEqual((step["action"], step["value"], step["status"]), ("type", "hello world", "ok"))
        self.assertEqual(self.session()["steps"], 1)
        code = self.main("step", "--run", RUN, "type", "http://evil.example.test/x")                                       # a host outside the scope: the guard's own scope check judges the argv
        self.assertEqual(code, 125)
        self.assertIn("the guard did not run the command", self.err.getvalue())
        self.assertEqual(self.session()["steps"], 1)                                                                        # a step the guard refused is not a step

    def test_a_step_the_driver_could_not_answer_is_an_incomplete_session_not_a_pass(self):
        self.seam.exec = lambda words: (0, b"", b"") if "run" in words else (3, b"", b"no active session (run `open` or `run` first)\n")        # the spawn works, the session is gone later: exit 3 is what the binary says
        self.up()
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 4)
        self.assertFalse(self.session()["complete"])
        self.assertEqual(json.loads((self.run_dir / "cli/tui/steps/1.json").read_text())["status"], "failed")
        done = self.candidates()
        self.assertFalse(done["complete"])
        self.assertTrue(done["failed_runs"])

    def test_the_target_and_driver_of_a_step_must_be_the_sessions(self):
        self.up()
        self.assertEqual(self.main("step", "--run", RUN, "--target", "cli:other", "press", "Enter"), 2)
        self.assertEqual(self.main("step", "--run", RUN, "--driver", "tmux", "press", "Enter"), 2)
        self.assertEqual(self.main("step", "--run", RUN, "type"), 2)
        self.assertEqual(self.main("step", "--run", RUN, "wait-exit", "x"), 2)


class Surrogates(Base):
    def test_text_with_a_lone_surrogate_is_a_usage_error_and_never_a_traceback(self):                                          # fix round 2
        for bad in ("\udc80", "ab\udcff", "\ud800x"):                                                                       # what a byte that is not UTF-8 becomes in an argument
            with self.assertRaises(ValueError):
                tui_cmd.check_text(bad)
            with self.assertRaises(ValueError):
                tui_cmd.tmux_hex(bad)
        self.assertEqual(tui_cmd.tmux_hex("caf\u00e9"), ["63", "61", "66", "c3", "a9"])
        self.seam.exec = lambda words: (0, b"", b"")
        self.up("tmux")
        for action in ("type", "expect-text"):
            self.assertEqual(self.main("step", "--run", RUN, action, "--", "ab\udcff"), 2, action)
            self.assertIn("valid UTF-8", self.err.getvalue())
        self.assertEqual(self.session()["steps"], 0)


class Evidence(Base):
    def snapshot_with(self, clipboard):
        def exec_(words):
            if "clipboard" in words:
                return clipboard
            return live_driver(words)
        self.seam.exec = exec_
        self.up()
        return self.main("snapshot", "--run", RUN, "--name", "orders")

    def test_clipboard_and_title_state_are_the_osc52_evidence(self):
        self.assertEqual(self.snapshot_with(live_answer("driver-running-get-clipboard.json")), 0, self.err.getvalue())              # the pinned tui-test, after the buggy fixture wrote OSC 52
        snap = json.loads((self.run_dir / "cli/tui/snapshots/orders.json").read_text())
        self.assertEqual(snap["viewport"][:3], ["Acme menu", "", "  > Orders"])
        self.assertEqual((snap["clipboard"]["present"], snap["clipboard"]["chars"], snap["clipboard"]["text"]), (True, 8, "acme tui"))
        self.assertEqual(snap["clipboard"]["sha16"], importkit.sha16("acme tui"))
        self.assertEqual(snap["title"], "")                                                                                 # `{"value": null}`: no title was set
        self.assertEqual(snap["counts"]["osc52_write"], 1)                                                                  # a clipboard that holds something is an OSC 52 write the emulator took
        self.assertEqual(self.session()["counts"]["osc52_write"], 1)
        found = self.candidates()["candidates"]
        self.assertEqual([(c["oracle"], c["severity"]) for c in found], [("hostile-output", "medium")])
        self.assertEqual(found[0]["signature"], "osc52_write in the terminal session output [shopctl ui]")

    def test_an_empty_clipboard_is_no_evidence(self):
        self.assertEqual(self.snapshot_with((0, b'{"ok":true,"data":{"value":""}}', b"")), 0, self.err.getvalue())             # the shape of an empty clipboard: `value` is the empty text
        snap = json.loads((self.run_dir / "cli/tui/snapshots/orders.json").read_text())
        self.assertEqual((snap["clipboard"]["present"], snap["counts"].get("osc52_write")), (False, None))
        self.assertEqual(self.candidates()["candidates"], [])

    def test_hostile_text_in_the_screen_or_the_title_is_cleaned_and_counted_never_stored(self):
        hostile = "bad " + ESC + "]52;c;QUJD" + BEL + " title " + chr(0x202e)                                                  # joined here
        self.seam.exec = lambda words: answer({"text": hostile + "\nok"}) if "text" in words else answer({"value": hostile}) if "title" in words else answer({"value": None})
        self.up()
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "x"), 0, self.err.getvalue())
        text = (self.run_dir / "cli/tui/snapshots/x.json").read_text()
        for forbidden in (ESC, BEL, chr(0x202e)):
            self.assertNotIn(forbidden, text)
        self.assertGreaterEqual(json.loads(text)["counts"]["osc52_write"], 1)

    def test_a_snapshot_whose_screen_is_not_understood_is_incomplete_and_writes_no_screen(self):
        self.seam.exec = lambda words: answer({"cols": 80})
        self.up()
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "x"), 4)
        self.assertFalse((self.run_dir / "cli/tui/snapshots/x.json").exists())
        self.assertFalse(self.session()["complete"])
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "bad name"), 2)

    def test_a_snapshot_diff_needs_an_accepted_baseline(self):
        self.assertEqual(self.snapshot_with((0, b'{"ok":true,"data":{"value":""}}', b"")), 0)
        self.assertTrue(any(o.get("baseline") is False for o in self.candidates()["other"]))
        folder = self.root / ".deep-qa/snapshots/shopctl"
        folder.mkdir(parents=True)
        (folder / "orders.json").write_text(json.dumps({"schema": "deep-qa/tui-snapshot@1", "name": "orders", "viewport": ["Acme menu", "", "  > Orders", "    Customers", "    Quit", "", "", "", "j/k move, Enter shows, q quits"]}))
        self.assertEqual(self.candidates()["candidates"], [])                                                               # the screen is what the human accepted
        (folder / "orders.json").write_text(json.dumps({"schema": "deep-qa/tui-snapshot@1", "name": "orders", "viewport": ["Acme menu", "", "    Orders", "  > Customers"]}))
        self.assertEqual([c["oracle"] for c in self.candidates()["candidates"]], ["tui-snapshot-diff"])

    def test_a_crash_signal_the_driver_reports_at_a_wait_for_the_exit_is_a_tui_crash_and_expected_only_means_the_code_matches(self):
        self.seam.exec = lambda words: answer({"exit_code": 139})
        self.up()
        self.assertEqual(self.main("step", "--run", RUN, "wait-exit"), 0)
        self.assertEqual(self.session()["exit"], {"code": 139, "signal": 11, "expected": False, "tail": ""})                # nothing asked for a code
        self.assertEqual([(c["oracle"], c["severity"]) for c in self.candidates()["candidates"]], [("tui-crash", "high")])
        self.assertEqual(self.main("step", "--run", RUN, "expect-exit", "139"), 0)
        self.assertEqual(self.session()["exit"]["expected"], True)                                                          # the code the step asked for: still a crash
        self.assertEqual([c["oracle"] for c in self.candidates()["candidates"]], ["tui-crash"])
        self.seam.exec = lambda words: answer({"exit_code": 0})
        self.assertEqual(self.main("step", "--run", RUN, "wait-exit"), 0)
        self.assertEqual(self.candidates()["candidates"], [])                                                               # a clean exit is not


class Entrypoint(Base):
    """Fix round 1: the words after the image of a container whose entrypoint is tmux or tui-test are read by the program's own reader, through the real gate."""

    IMAGE = "img@sha256:" + "a" * 64

    def inner(self, program, *rest, volume=()):
        return ["docker", "run", "--rm", "--network", "none", *volume, "--entrypoint=" + program, self.IMAGE, *rest]

    def test_the_real_gate_refuses_tmux_that_runs_a_command_or_types_when_the_class_is_observe(self):
        judge = self.judge()
        for rest, wanted in ((["-V"], "observe"), (["-L", "deepqa", "capture-pane", "-p", "-t", "qa"], "observe"), (["-L", "deepqa", "run-shell", "id"], "mutate"),
                             (["-L", "deepqa", "send-keys", "-t", "qa", "x"], "mutate"), (["-L", "deepqa", "new-session", "-d", "--", "sh", "-c", "id"], "mutate"),
                             (["-L", "deepqa", "start-server", ";", "run-shell", "id"], "mutate"), (["-L", "deepqa", "capture-pane", ";", "run-shell", "id"], "mutate")):
            argv = self.inner("tmux", *rest)
            self.assertEqual(tools.required_class(argv), wanted, rest)
            refusal = qa_guard._gate(judge, argv, "cli:shopctl", "observe")[0]
            if wanted == "observe":
                self.assertIsNone(refusal, rest)
            else:
                self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", wanted), rest)
                self.assertIsNone(qa_guard._gate(judge, argv, "cli:shopctl", "mutate")[0], rest)
        mounted = self.inner("tmux", "-L", "deepqa", "run-shell", "id", volume=("-v", "/:/host"))
        self.assertEqual(tools.required_class(mounted), "mutate")
        self.assertEqual(qa_guard._gate(judge, mounted, "cli:shopctl", "observe")[0]["required_class"], "mutate")

    def test_the_real_gate_reads_a_compose_entrypoint_and_an_entrypoint_behind_many_other_engine_commands(self):       # fix round 2
        judge = self.judge()
        hidden = ["docker", "run", "--entrypoint=tmux", self.IMAGE, "send-keys", "-t", "qa", "x"]
        for argv in (["docker", "compose", "run", "--rm", "--entrypoint=tmux", "svc", "send-keys", "x"], ["docker-compose", "run", "--entrypoint=tmux", "svc", "run-shell", "id"],
                     ["docker", "ps"] * 6 + hidden, ["docker", "--context", "c", "ps"] * 5 + hidden):
            self.assertEqual(tools.required_class(argv), "mutate", argv)
            refusal = qa_guard._gate(judge, argv, "cli:shopctl", "observe")[0]
            self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"), argv)
            self.assertIsNone(qa_guard._gate(judge, argv, "cli:shopctl", "mutate")[0], argv)

    def test_an_inspector_load_option_behind_forty_other_commands_is_active_scan_through_the_real_gate(self):          # fix round 3: the floor read `mutate`
        judge = self.judge()
        argv = ["docker", "run", "--entrypoint=tmux", self.IMAGE, "ls", ";"] * 40 + ["docker", "run", "--entrypoint=inspector", self.IMAGE, "--cli", "--load-x"]
        self.assertEqual(tools.required_class(argv), "active-scan")
        refusal = qa_guard._gate(judge, argv, "cli:shopctl", "mutate")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))
        self.assertIsNone(qa_guard._gate(judge, argv, "cli:shopctl", "active-scan")[0])

    def test_tape_behind_an_entrypoint_is_exploit_and_no_declared_class_of_the_plan_covers_it(self):
        judge = self.judge()
        argv = self.inner(TUI, "--session", RUN, "tape", "run", "x.tape")
        self.assertEqual(tools.required_class(argv), "exploit")
        for cls in ("observe", "mutate", "active-scan"):
            self.assertEqual(qa_guard._gate(judge, argv, "cli:shopctl", cls)[0]["required_class"], "exploit", cls)


class TmuxRecorded(Base):
    """The tmux driver on what tmux 3.5a printed for the buggy fixture (task 19, `tests/fixtures/cli/live/tui-tmux-*.json`)."""

    LIVE = FIXTURES / "cli/live"

    def test_the_crash_trace_is_found_in_a_window_whose_first_lines_scrolled_and_whose_last_line_is_tmuxs_own(self):
        recorded = json.loads((self.LIVE / "tui-tmux-snapshot-after-crash.json").read_text())["viewport"]
        screen = recorded + ["Pane is dead (status 1, Wed Dec 16 09:53:59 2026)"]
        tail = tui_cmd.screen_tail(screen)
        self.assertTrue(tail.startswith("Traceback (most recent call last):"))
        self.assertTrue(tail.endswith("ZeroDivisionError: integer division or modulo by zero"))
        self.assertEqual(tail, json.loads((self.LIVE / "tui-tmux-session-after-crash.json").read_text())["exit"]["tail"])
        self.assertEqual(tui_cmd.screen_tail(["a", "", "  ", "b"] + [""] * 30), "a\nb")                                       # the 20 last non-blank lines, not the 20 last rows of the window
        self.assertEqual(len(tui_cmd.screen_tail(["line %d" % n for n in range(60)]).splitlines()), 20)

    def test_the_capture_reaches_above_the_window_and_the_status_is_read_before_the_screen(self):
        self.assertEqual(tui_cmd.TMUX_COMMANDS["capture"][:6], ("capture-pane", "-p", "-J", "-S", "-20", "-t"))            # `Pane is dead` scrolls the first line of a trace out of the 40 rows
        order = []

        def exec_(words):
            order.append("status" if "display-message" in words and "#{pane_dead}" in " ".join(words) else "capture" if "capture-pane" in words else "other")
            if order[-1] == "status":
                return 0, b"1 1 \n", b""
            if order[-1] == "capture":
                return 0, ("\n".join(json.loads((self.LIVE / "tui-tmux-snapshot-after-crash.json").read_text())["viewport"])).encode(), b""
            return 0, b"", b""
        self.seam.exec = exec_
        self.up("tmux")
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(("start " + ESC + "]52;c;YWNtZSB0dWk=" + BEL + " end").encode())                 # what `pipe-pane` kept from the first output (joined here)
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "x"), 0, self.err.getvalue())
        self.assertEqual(json.loads((self.run_dir / "cli/tui/snapshots/x.json").read_text())["counts"]["osc52_write"], 1)
        self.assertLess(order.index("status"), order.index("capture"))                                                      # a program that dies between the two reads is not read as dead with a screen that lacks its trace
        self.assertIn("ZeroDivisionError", self.session()["exit"]["tail"])


class Tmux(Base):
    def test_tmux_fallback_needs_three_one_or_later_and_a_private_socket(self):
        self.seam.version = "tmux 3.0a\n"
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tmux", "--", "ui"), 4)
        self.assertIn("unsupported: no tmux >= 3.1 in the image", self.err.getvalue())
        self.assertNotIn("start", self.seam.events)                                                                         # nothing was started for an image that cannot do it
        self.seam.version = None                                                                                            # no tmux at all: the engine could not run it
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tmux", "--", "ui"), 4)
        self.assertIn("unsupported: no tmux >= 3.1 in the image", self.err.getvalue())
        self.seam.version = "tmux 3.2a\n"
        self.seam.judge = self.judge()
        self.up("tmux")
        inner = next(c["inner"] for c in self.seam.calls if "-d" in c["inner"])
        words = inner[inner.index("--entrypoint=tmux") + 2:]
        self.assertEqual(words[:4], ["-L", "deepqa", "-f", "/dev/null"])                                                    # a private socket and no configuration file
        for needed in (["set", "-g", "set-clipboard", "off"], ["set", "-gq", "allow-passthrough", "off"], ["set", "-g", "remain-on-exit", "on"], ["new-session", "-d", "-s", "qa", "-x", "120", "-y", "40", "--", "shopctl", "ui"],
                       ["pipe-pane", "-o", "-t", "qa", "cat >> /scratch/raw.bin"]):
            joined = " ".join(words)
            self.assertIn(" ".join(needed), joined)
        self.assertLess(words.index("set-clipboard"), words.index("new-session"))                                           # the options are set before the program exists
        self.assertLess(words.index("new-session"), words.index("pipe-pane"))
        self.assertEqual(inner[inner.index("--network") + 1], "none")
        self.assertEqual(tools.required_class(inner), "mutate")                                                              # the real reader reads the words after the image: the start is `mutate`, exactly
        self.assertIsNone(qa_guard._gate(self.judge(), inner, "cli:shopctl", "mutate")[0])
        refusal = qa_guard._gate(self.judge(), inner, "cli:shopctl", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        probe = next(c for c in self.seam.calls if c["inner"][-1:] == ["-V"])
        self.assertEqual((probe["cls"], tools.required_class(probe["inner"])), ("observe", "observe"))

    def test_a_program_word_that_is_or_ends_with_a_semicolon_is_refused_for_tmux_never_run_as_a_tmux_command(self):       # fix round 1: `ui ';' run-shell 'touch X'` ran run-shell in the session
        for program in (["ui", ";", "run-shell", "touch X"], ["ui", "x;"], ["ui", "x\\;"], [";"]):
            with self.assertRaises(ValueError):
                tui_cmd.tmux_start_words(program)
        for program in (["ui", "a;b"], ["ui", ";x"], ["ui", "--flag=a;b"]):                                                  # a semicolon inside a word is not the separator
            words = tui_cmd.tmux_start_words(program)
            self.assertEqual(words[words.index("--") + 1:words.index("pipe-pane") - 1], program)
        self.seam.judge = self.judge()
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tmux", "--", "ui", ";", "run-shell", "touch X"), 4)
        self.assertIn("unsupported", self.err.getvalue())
        self.assertIn("`;`", self.err.getvalue())
        self.assertEqual([e for e in self.seam.events if e != "rm"], [])                                                    # not even the tmux -V probe ran (a container removal by name is the cleanup)
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "tmux", "--", "ui", "x;"), 4)
        self.assertEqual([e for e in self.seam.events if e != "rm"], [])
        self.assertFalse((self.run_dir / "cli/tui/session.json").exists())
        # tui-test carries the same words as plain arguments of its own `run`: `auto` does not need tmux for them
        self.assertEqual(self.main("up", "--run", RUN, "--driver", "auto", "--", "ui", ";", "run-shell", "touch X"), 0, self.err.getvalue())
        spawn = next(c["inner"] for c in self.seam.calls if c["inner"][:2] == ["docker", "exec"])
        self.assertEqual(spawn[spawn.index("--") + 1:], ["shopctl", "ui", ";", "run-shell", "touch X"])                    # after the guard word: plain arguments of tui-test's own `run`
        self.assertEqual(self.session()["driver"], "tui-test")

    def test_typed_text_reaches_tmux_as_hex_bytes_so_a_trailing_semicolon_a_backslash_and_a_dash_survive(self):
        self.seam.judge = self.judge()
        self.seam.exec = lambda words: (0, b"", b"")
        self.up("tmux")
        for text in ("abc;", "x\\;", ";", "-n", "caf\u00e9 ;;", "a;b"):
            self.seam.calls.clear()
            self.assertEqual(self.main("step", "--run", RUN, "type", "--", text), 0, (text, self.err.getvalue()))
            call = self.seam.calls[-1]
            words = call["inner"][3:]
            self.assertEqual(words[:7], ["tmux", "-L", "deepqa", "send-keys", "-t", "qa", "-H"])
            self.assertTrue(all(len(w) == 2 and all(c in "0123456789abcdef" for c in w) for w in words[7:]), words)
            self.assertEqual(bytes(int(w, 16) for w in words[7:]).decode("utf-8"), text)                                    # every byte, the trailing `;` too
            self.assertFalse(any(w.endswith(";") for w in words[3:]))                                                      # no word tmux could read as a separator
            self.assertEqual((call["cls"], tools.required_class(call["inner"])), ("mutate", "mutate"))

    def test_tmux_steps_and_snapshot_commands_pass_the_real_reader_and_gate(self):
        self.seam.judge = self.judge()
        self.seam.exec = lambda words: (0, (FIX / "tmux-capture.txt").read_bytes(), b"") if "capture-pane" in words else (0, b"0 \n", b"")
        self.up("tmux")
        self.assertEqual(self.main("step", "--run", RUN, "type", "hello"), 0, self.err.getvalue())
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 0, self.err.getvalue())
        sent = [c for c in self.seam.calls if c["inner"][:2] == ["docker", "exec"]]
        self.assertEqual(sent[0]["inner"][3:], ["tmux", "-L", "deepqa", "send-keys", "-t", "qa", "-H", "68", "65", "6c", "6c", "6f"])
        self.assertEqual(sent[1]["inner"][3:], ["tmux", "-L", "deepqa", "send-keys", "-t", "qa", "Enter"])
        self.assertEqual([(c["cls"], tools.required_class(c["inner"])) for c in sent], [("mutate", "mutate")] * 2)
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(b"menu\n")
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "home"), 0, self.err.getvalue())
        reads = [c for c in self.seam.calls[-3:] if c["inner"][:2] == ["docker", "exec"]]
        self.assertTrue(reads)
        for call in reads:
            self.assertEqual((call["cls"], tools.required_class(call["inner"])), ("observe", "observe"))

    def test_tmux_raw_capture_is_sanitized_and_counted(self):
        self.seam.exec = lambda words: (0, (FIX / "tmux-capture.txt").read_bytes(), b"") if "capture-pane" in words else (0, b"0  \n", b"")
        self.up("tmux")
        raw = (CLI_FIX / "run-osc52.bin").read_bytes() + b"menu\n"
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(raw)                                                         # what `pipe-pane` wrote in the container's folder
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "home"), 0, self.err.getvalue())
        snap = json.loads((self.run_dir / "cli/tui/snapshots/home.json").read_text())
        self.assertEqual(snap["counts"], {"osc52_write": 1})
        self.assertEqual(snap["viewport"][:2], ["Shop  Orders  Settings", "> first order"])
        self.assertNotIn(ESC, json.dumps(snap))
        quarantined = self.run_dir / "cli/quarantine/tui-raw.bin"
        self.assertEqual((stat.S_IMODE(quarantined.stat().st_mode), quarantined.read_bytes()), (0o600, raw))
        self.assertEqual([c["oracle"] for c in self.candidates()["candidates"]], ["hostile-output"])

    def test_a_raw_capture_that_is_a_link_is_not_read_and_a_missing_one_is_said(self):
        self.seam.exec = lambda words: (0, (FIX / "tmux-capture.txt").read_bytes(), b"") if "capture-pane" in words else (0, b"0  \n", b"")
        self.up("tmux")
        outside = self.root / "outside.bin"
        outside.write_bytes(b"secret " + (CLI_FIX / "run-osc52.bin").read_bytes())
        os.symlink(outside, self.run_dir / "cli/tui-scratch/raw.bin")
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "home"), 4)
        self.assertFalse(self.session()["complete"])
        self.assertIn("raw capture", self.session()["why"])
        self.assertEqual(self.session()["counts"], {})

    def test_the_exit_of_a_dead_pane_is_the_sessions_exit_and_a_crash_when_nobody_asked(self):
        def exec_(words):
            if "capture-pane" in words:
                return 0, b"Segmentation fault\n", b""
            if any("pane_dead" in w for w in words):
                return 0, b"1 139 11\n", b""
            return 0, b"x\n", b""
        self.seam.exec = exec_
        self.up("tmux")
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(b"menu\n")
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "end"), 0, self.err.getvalue())
        self.assertEqual((self.session()["exit"]["code"], self.session()["exit"]["signal"], self.session()["exit"]["expected"]), (139, 11, False))
        self.assertEqual([c["oracle"] for c in self.candidates()["candidates"]], ["tui-crash"])


class Down(Base):
    def test_down_reads_the_raw_capture_only_after_the_container_is_confirmed_gone_and_before_the_folder_is_emptied(self):     # fix round 1
        self.seam.exec = lambda words: (0, b"x\n", b"")
        self.up("tmux")
        raw = (CLI_FIX / "run-osc52.bin").read_bytes()
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(raw)
        real = tui_cmd.read_raw
        seen = []

        def spy(ctx):
            seen.append((list(self.seam.events), (self.run_dir / "cli/tui-scratch/raw.bin").exists()))
            return real(ctx)
        with mock.patch.object(tui_cmd, "read_raw", spy):
            self.assertEqual(self.main("down", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0][-1], "rm")                                                                              # the last thing that happened before the read was a confirmed removal
        self.assertTrue(seen[0][1])                                                                                         # and the folder was not yet emptied
        self.assertEqual(self.session()["counts"], {"osc52_write": 1})
        self.assertEqual((self.run_dir / "cli/quarantine/tui-raw.bin").read_bytes(), raw)
        self.assertEqual(list((self.run_dir / "cli/tui-scratch").iterdir()), [])

    def test_a_container_that_cannot_be_removed_is_not_read_and_its_folder_is_not_touched(self):
        self.seam.exec = lambda words: (0, b"x\n", b"")
        self.up("tmux")
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes((CLI_FIX / "run-osc52.bin").read_bytes())
        self.seam.rm_code = 1
        self.assertEqual(self.main("down", "--run", RUN), 4)
        self.assertTrue((self.run_dir / "cli/tui-scratch/raw.bin").exists())
        self.assertFalse((self.run_dir / "cli/quarantine/tui-raw.bin").exists())
        self.assertEqual(self.session()["counts"], {})
        session = self.session()                                                                                            # fix round 2: the session does not look complete
        self.assertEqual((session["complete"], session["state"]), (False, "up"))
        self.assertIn("removal was not confirmed", session["why"])
        done = self.candidates()
        self.assertFalse(done["complete"])
        self.assertTrue(done["failed_runs"])
        self.seam.rm_code = 0                                                                                               # a second `down` that works reads the capture and restores what the session was
        self.assertEqual(self.main("down", "--run", RUN), 0, self.err.getvalue())
        session = self.session()
        self.assertEqual((session["complete"], session["state"], session["counts"]), (True, "down", {"osc52_write": 1}))
        self.assertNotIn("unconfirmed_down", session)
        self.assertTrue(self.candidates()["complete"])


class DownKeepsTheWorstState(Base):
    """Fix round 3: a later `down` undoes only what the unconfirmed one changed."""

    def good(self, words):
        return (0, b"x\n", b"")

    def bad(self, words):
        return (1, b"", b"no such session\n")

    def setUp(self):
        super().setUp()
        self.seam.exec = self.good
        self.up("tmux")
        (self.run_dir / "cli/tui-scratch/raw.bin").write_bytes(b"menu\n")

    def unconfirmed_down(self):
        self.seam.rm_code = 1
        self.assertEqual(self.main("down", "--run", RUN), 4)
        self.seam.rm_code = 0

    def test_a_step_that_failed_after_the_unconfirmed_down_stays_incomplete_after_the_confirmed_one(self):
        self.unconfirmed_down()
        self.seam.exec = self.bad
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 4)
        failed = self.session()["why"]
        self.assertIn("no such session", failed)
        self.seam.exec = self.good
        self.assertEqual(self.main("down", "--run", RUN), 0, self.err.getvalue())
        session = self.session()
        self.assertEqual((session["complete"], session["state"], session["why"]), (False, "down", failed))
        self.assertFalse(self.candidates()["complete"])

    def test_a_snapshot_that_failed_in_between_is_kept_too(self):
        self.unconfirmed_down()
        self.seam.exec = self.bad
        self.assertEqual(self.main("snapshot", "--run", RUN, "--name", "x"), 4)
        self.seam.exec = self.good
        self.assertEqual(self.main("down", "--run", RUN), 0)
        self.assertEqual(self.session()["complete"], False)
        self.assertNotIn("removal was not confirmed", self.session()["why"])

    def test_a_reason_the_session_had_before_the_unconfirmed_down_stays_after_it(self):
        self.seam.exec = self.bad
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 4)
        earlier = self.session()["why"]
        self.seam.exec = self.good
        self.unconfirmed_down()
        self.assertEqual((self.session()["complete"], self.session()["why"]), (False, earlier))              # the failed step is the reason; the removal did not change it
        self.unconfirmed_down()
        self.assertEqual(self.session()["why"], earlier)
        self.assertEqual(self.main("down", "--run", RUN), 0, self.err.getvalue())
        self.assertEqual((self.session()["complete"], self.session()["why"], self.session()["state"]), (False, earlier, "down"))

    def test_two_unconfirmed_downs_and_a_confirmed_one_restore_a_complete_session(self):
        self.unconfirmed_down()
        self.unconfirmed_down()
        self.assertEqual(self.session()["complete"], False)
        self.assertEqual(self.main("down", "--run", RUN), 0)
        session = self.session()
        self.assertEqual((session["complete"], session["state"], "why" in session, "unconfirmed_down" in session), (True, "down", False, False))

    def test_a_step_that_succeeds_between_changes_nothing_about_the_reason(self):
        self.unconfirmed_down()
        self.assertEqual(self.main("step", "--run", RUN, "press", "Enter"), 0)
        self.assertEqual(self.main("down", "--run", RUN), 0)
        self.assertEqual(self.session()["complete"], True)


class Registration(unittest.TestCase):
    def test_the_wrapper_is_not_an_importer(self):
        self.assertNotIn("skills/cli-qa/scripts/tui_cmd.py", tools.IMPORTER_PATHS)
        self.assertNotIn("tui_cmd.py", tools.READ_ONLY_SCRIPTS)


if __name__ == "__main__":
    unittest.main()
