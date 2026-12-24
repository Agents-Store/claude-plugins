"""Final fix wave B4: a result folder that cannot be searched is an incomplete run, never an empty one.

`os.path.lexists` reads every error as "not there", so a folder that is not searchable (EACCES) read as one that holds no results, and a run with no results reads as clean. The importers now ask
`importkit.present`, which says "absent" for FileNotFoundError alone and raises `Skip` for every other error, and each place marks the run incomplete. The tests run as root (permission bits do not
apply), so the error is injected where the code asks: `os.lstat` of one named path raises PermissionError, the answer of an unsearchable parent folder."""
from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_results
import cli_discover
import cli_results
import importkit
import mcp_lint
import mcp_probe
import mcp_results
import secrets_scrub
import tg_results
import tui_cmd

RUN = "20261204-101500-abcd"
_REAL_LSTAT = os.lstat


def deny(test: unittest.TestCase, *suffixes: str) -> None:
    """From now on `os.lstat` of a path that ends with one of `suffixes` raises PermissionError (EACCES), as it does below a folder that cannot be searched; every other path is answered for real."""
    def lstat(path, *args, **kwargs):
        if any(str(path).endswith(s) for s in suffixes):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return _REAL_LSTAT(path, *args, **kwargs)
    patcher = mock.patch.object(os, "lstat", lstat)
    patcher.start()
    test.addCleanup(patcher.stop)


class Present(unittest.TestCase):
    def test_only_a_missing_path_is_absent_and_a_link_even_a_broken_one_is_there(self):
        root = make_project(self, {"a/file.json": "{}"})
        self.assertTrue(importkit.present(root / "a/file.json"))
        self.assertTrue(importkit.present(root / "a"))
        self.assertFalse(importkit.present(root / "a/missing.json"))
        self.assertFalse(importkit.present(root / "nothing/at/all"))
        os.symlink(str(root / "gone"), str(root / "broken"))
        self.assertTrue(importkit.present(root / "broken"))                              # a link that leads nowhere is a link that is there: the caller refuses to follow it

    def test_every_other_error_is_skip_not_absent(self):
        root = make_project(self, {"a/file.json": "{}"})
        for label, path in (("a parent that is a file", root / "a/file.json" / "x"), ("a name too long for the file system", root / ("n" * 300)), ("a NUL in the name", "a\0b")):
            with self.assertRaises(importkit.Skip, msg=label):
                importkit.present(path)
        deny(self, "file.json")
        with self.assertRaises(importkit.Skip) as raised:
            importkit.present(root / "a/file.json")
        self.assertIn("Permission denied", str(raised.exception))
        self.assertFalse(importkit.present(root / "a/other.json"))                       # the other paths are still answered for real


class Telegram(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.tg = self.run_dir / "telegram"
        (self.tg / "user").mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def result(self):
        return tg_results.candidates(self.tg, run_dir=self.run_dir)

    def failed(self, result):
        return json.dumps(result["failed_runs"])

    def test_a_folder_that_cannot_be_checked_is_an_incomplete_surface_not_an_empty_one(self):
        self.assertTrue(self.result()["complete"])
        deny(self, "telegram/http", "telegram/seams")
        result = self.result()
        self.assertFalse(result["complete"])
        self.assertIn("http cannot be checked", self.failed(result))
        self.assertIn("seams cannot be checked", self.failed(result))
        self.assertGreaterEqual(result["skipped"], 2)

    def test_a_result_file_that_cannot_be_checked_is_a_failed_read(self):
        (self.tg / "http/1").mkdir(parents=True)
        (self.tg / "http/1/result.json").write_text("{}")
        deny(self, "http/1/result.json")
        result = self.result()
        self.assertFalse(result["complete"])
        self.assertIn("could not be checked", self.failed(result))

    def test_a_transcript_that_cannot_be_checked_is_not_an_empty_one(self):
        (self.tg / "user/transcript.jsonl").write_text("")
        self.assertTrue(self.result()["complete"])
        deny(self, "user/transcript.jsonl")
        result = self.result()
        self.assertFalse(result["complete"])
        self.assertIn("transcript could not be checked", self.failed(result))

    def test_the_relays_record_log_that_cannot_be_checked_is_not_a_bot_that_sent_nothing(self):
        (self.tg / "recorded.jsonl").write_text('{"end":true,"records":0,"dropped":0}\n')
        self.assertTrue(self.result()["complete"])
        deny(self, "telegram/recorded.jsonl")
        result = self.result()
        self.assertFalse(result["complete"])
        self.assertIn("record log could not be checked", self.failed(result))


class Cli(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.cli = self.run_dir / "cli"
        (self.cli / "runs").mkdir(parents=True)
        (self.cli / "tui/snapshots").mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def result(self):
        return cli_results.candidates(self.cli, run_dir=self.run_dir)

    def test_a_run_file_that_cannot_be_checked_is_a_failed_run(self):
        (self.cli / "runs/1.json").write_text("{}")
        deny(self, "runs/1.json")
        result = self.result()
        self.assertFalse(result["complete"])
        self.assertIn("could not be checked", json.dumps(result["failed_runs"]))

    def test_a_baseline_that_cannot_be_checked_is_not_a_missing_baseline(self):
        snapshot = {"schema": "deep-qa/tui-snapshot@1", "name": "home", "driver": "tmux", "target": "cli:shopctl", "viewport": ["a"], "complete": True}
        session = {"schema": "deep-qa/tui-session@1", "target": "cli:shopctl", "driver": "tmux", "state": "up", "program": ["shopctl"], "steps": [], "counts": {}, "exit": None, "complete": True}
        (self.cli / "tui/session.json").write_text(json.dumps(session))
        (self.cli / "tui/snapshots/home.json").write_text(json.dumps(snapshot))
        baseline = self.root / ".deep-qa/snapshots/shopctl"
        baseline.mkdir(parents=True)
        (baseline / "home.json").write_text(json.dumps(dict(snapshot, viewport=["b"])))
        self.assertIn("tui-snapshot-diff", [c["oracle"] for c in self.result()["candidates"]])        # readable: compared, and it differs
        deny(self, "shopctl/home.json")
        result = self.result()
        self.assertIn("baseline could not be checked", json.dumps(result["failed_runs"]))
        self.assertFalse(result["complete"])


class Mcp(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.mcp = self.run_dir / "mcp"
        (self.mcp / "inventory").mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def test_a_result_file_that_cannot_be_checked_is_a_failed_run(self):
        (self.mcp / "inventory/initialize.json").write_text("{}")
        deny(self, "inventory/initialize.json")
        result = mcp_results.candidates(self.mcp, run_dir=self.run_dir)
        self.assertEqual(result["skipped"], 1)
        self.assertIn("could not be checked", json.dumps(result["failed_runs"]))

    def test_an_inventory_file_that_cannot_be_checked_is_not_a_missing_one(self):
        (self.mcp / "inventory/tools.json").write_text("{}")
        _listing, failed, _files, _era = mcp_lint.read_inventory(self.mcp)
        self.assertIn("the file is missing", json.dumps(failed))                          # absent: said so
        deny(self, "inventory/tools.json")
        _listing, failed, _files, _era = mcp_lint.read_inventory(self.mcp)
        text = json.dumps(failed)
        self.assertIn("inventory/tools.json", text)
        self.assertIn("could not be checked", text)

    def test_a_baseline_that_cannot_be_checked_is_an_error_never_no_baseline(self):
        self.assertIsNone(mcp_lint.read_baseline(self.root, "demo"))                      # absent: no baseline
        folder = self.root / ".deep-qa" / mcp_lint.BASELINE_DIR
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "demo.json").write_text("{}")
        deny(self, "demo.json")
        with self.assertRaises(ValueError) as raised:
            mcp_lint.read_baseline(self.root, "demo")
        self.assertIn("cannot be checked", str(raised.exception))


class Tui(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli/tui").mkdir(parents=True)

    def test_a_session_file_that_cannot_be_checked_is_a_damaged_session_not_no_session(self):
        self.assertIsNone(tui_cmd.read_session(self.run_dir))
        (self.run_dir / "cli/tui/session.json").write_text("{}")
        deny(self, "tui/session.json")
        with self.assertRaises(tui_cmd.Stop) as raised:
            tui_cmd.read_session(self.run_dir)
        self.assertEqual(raised.exception.code, 5)
        self.assertIn("cannot be checked", raised.exception.message)

    def test_a_raw_capture_that_cannot_be_checked_is_not_read_as_a_clean_zero(self):
        class Ctx:
            cli_dir = self.run_dir / "cli"
        scratch = tui_cmd._scratch(Ctx)
        scratch.mkdir(parents=True)
        (scratch / tui_cmd.RAW_FILE).write_bytes(b"plain text")
        self.assertEqual(tui_cmd.read_raw(Ctx), (b"plain text", False))
        deny(self, tui_cmd.RAW_FILE)
        self.assertEqual(tui_cmd.read_raw(Ctx), (None, False))                            # the caller names a capture that is not read a problem of the session


class ClosingRound(unittest.TestCase):
    """The four places the first round did not list (closing round): the same rule, each with a test that fails on `os.path.lexists`."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def test_a_hurl_report_that_cannot_be_checked_is_a_skipped_file_not_an_absent_one(self):
        folder = self.run_dir / "api/hurl/1"
        folder.mkdir(parents=True)
        self.assertEqual(api_results.candidates("hurl", folder, run_dir=self.run_dir)["skipped"], 0)       # absent: nothing to read
        (folder / "report.json").write_text("[]")
        deny(self, "hurl/1/report.json")
        found = api_results.candidates("hurl", folder, run_dir=self.run_dir)
        self.assertGreaterEqual(found["skipped"], 1)

    def test_a_command_tree_that_cannot_be_checked_is_an_error_not_no_tree(self):
        (self.run_dir / "cli").mkdir()
        self.assertIsNone(cli_discover.read_tree(self.run_dir))
        (self.run_dir / "cli/tree.json").write_text("{}")
        deny(self, "cli/tree.json")
        with self.assertRaises(ValueError) as raised:
            cli_discover.read_tree(self.run_dir)
        self.assertIn("cannot be checked", str(raised.exception))

    def test_an_mcp_inventory_that_cannot_be_checked_is_exit_5_not_the_exit_4_of_no_inventory(self):
        with self.assertRaises(mcp_probe.Stop) as raised:
            mcp_probe.read_tools(self.run_dir)
        self.assertEqual(raised.exception.code, 4)
        (self.run_dir / "mcp/inventory").mkdir(parents=True)
        (self.run_dir / "mcp/inventory/tools.json").write_text("{}")
        deny(self, "inventory/tools.json")
        with self.assertRaises(mcp_probe.Stop) as raised:
            mcp_probe.read_tools(self.run_dir)
        self.assertEqual(raised.exception.code, 5)
        self.assertIn("cannot be checked", raised.exception.message)

    def test_earlier_probe_candidates_that_cannot_be_checked_are_not_written_over(self):
        out = self.run_dir / "candidates" / "mcp-probe.json"
        out.parent.mkdir()
        out.write_text(json.dumps({"candidates": [], "other": [{"message": "an earlier note"}]}))
        deny(self, "candidates/mcp-probe.json")
        with self.assertRaises(mcp_probe.Stop) as raised:
            mcp_probe.write_candidates(self.run_dir, [], ["a new note"], out)
        self.assertEqual(raised.exception.code, 5)
        self.assertIn("earlier note", out.read_text())                                                   # untouched


def lexists_uses(source: str):
    """The `(line, text)` of every use of `lexists` in `source`: a call or a reference of an attribute or a name called `lexists`, or an import of it. Docstrings and comments are not code and are not read."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == "lexists":
            found.append((node.lineno, "attribute"))
        elif isinstance(node, ast.Name) and node.id == "lexists":
            found.append((node.lineno, "name"))
        elif isinstance(node, ast.ImportFrom) and any(alias.name == "lexists" for alias in node.names):
            found.append((node.lineno, "import"))
    return found


class NoPlaceStillAsksLexists(unittest.TestCase):
    def test_the_check_reads_code_and_not_words(self):
        self.assertEqual(lexists_uses('"""os.path.lexists is the old way"""\n# os.path.lexists\nx = "lexists"\n'), [])
        self.assertEqual(lexists_uses("import os\nif os.path.lexists(p):\n    pass\n"), [(2, "attribute")])
        self.assertEqual(lexists_uses("from os.path import lexists\nlexists(p)\n"), [(1, "import"), (2, "name")])
        self.assertEqual(lexists_uses("import posixpath\nposixpath.lexists(p)\n"), [(2, "attribute")])

    def test_no_plugin_script_uses_lexists(self):
        # `os.path.lexists` says "not there" for every error: a folder that cannot be searched read as one that holds nothing (a clean run, a machine not found, a folder not removed). A script asks
        # `importkit.present` (`Skip` on any other error than FileNotFoundError), `importkit.is_present` (a bool, for the delete, sweep and forget paths of `lease.py`) or `os.lstat` itself.
        plugin = Path(__file__).resolve().parents[1]
        # every Python file under skills/ (scripts and assets) and every file of hooks/ but the hook itself: `hooks/guard.py` is exempt by name, it runs without the skills' helpers and asks `os.lstat` for itself
        # (the plan-5 ledger's ruling on the 33rd site); a hook file added later (the token reader is one) is covered without a change here
        hook_files = sorted(plugin.glob("hooks/*.py"))
        scripts = sorted((plugin / "skills").rglob("*.py")) + [path for path in hook_files if path.name != "guard.py"]
        self.assertGreater(len(scripts), 50)                                                # the glob found the plugin's scripts: an empty result is not a pass
        self.assertIn(plugin / "hooks" / "guard.py", hook_files)                            # the glob does see the hook, so leaving it out below is a choice and not a miss
        self.assertIn(plugin / "hooks" / "hook_tokens.py", scripts)
        self.assertNotIn(plugin / "hooks" / "guard.py", scripts)
        self.assertEqual(sorted(path for path in scripts if path.parent == plugin / "hooks"), [path for path in hook_files if path.name != "guard.py"])     # every hooks/*.py but the hook itself
        offenders = ["%s:%d (%s)" % (path.relative_to(plugin), line, kind) for path in scripts for line, kind in lexists_uses(path.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [], "ask importkit.present or importkit.is_present instead: " + ", ".join(offenders))


class PlacesThatCannotCheck(unittest.TestCase):
    """The places that asked `os.path.lexists`, each with the answer it gives now when the path cannot be checked (the error is injected where the code asks: `os.lstat` of one named path)."""

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)

    def test_is_present_is_a_bool_that_never_raises(self):
        (self.root / "file").write_text("x")
        self.assertTrue(importkit.is_present(self.root / "file"))
        self.assertFalse(importkit.is_present(self.root / "absent"))
        deny(self, "file")
        self.assertFalse(importkit.is_present(self.root / "file"))                       # the delete paths go on: it reads as absent, as it did
        with self.assertRaises(importkit.Skip):
            importkit.present(self.root / "file")                                        # and the importers still stop

    def test_a_removal_that_cannot_be_checked_is_not_confirmed(self):
        import secret_file
        folder = self.root / "private"
        folder.mkdir()
        self.assertTrue(secret_file.remove_private_dir(folder))
        folder.mkdir()
        (folder / "key").write_text("x")
        deny(self, "private")
        self.assertFalse(secret_file.remove_private_dir(folder))

    def test_a_codify_target_that_cannot_be_checked_is_exit_4(self):
        import codify
        (self.run_dir / "cli").mkdir()
        self.assertFalse(codify._there(self.run_dir / "cli" / "bats"))
        deny(self, "cli/bats")
        with self.assertRaises(codify.Exit) as raised:
            codify._there(self.run_dir / "cli" / "bats")
        self.assertEqual(raised.exception.code, 4)

    def test_the_out_folder_of_a_generator_that_cannot_be_checked_is_refused(self):
        import tg_gen
        (self.run_dir / "telegram").mkdir()
        self.assertEqual(tg_gen.out_folder(self.root, RUN, "tests"), self.run_dir / "telegram" / "tests")
        deny(self, "telegram/tests")
        with self.assertRaises(tg_gen.Stop) as raised:
            tg_gen.out_folder(self.root, RUN, "tests")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("cannot be checked", raised.exception.message)

    def test_a_run_folder_that_cannot_be_checked_is_refused_and_a_missing_one_is_planned(self):
        import target_run
        (self.run_dir / "telegram").mkdir()
        self.assertEqual(target_run._planned_folder(self.root, RUN, self.run_dir / "telegram" / "new"), self.run_dir / "telegram" / "new")
        deny(self, "telegram/new")
        with self.assertRaises(ValueError) as raised:
            target_run._planned_folder(self.root, RUN, self.run_dir / "telegram" / "new")
        self.assertIn("cannot be checked", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
