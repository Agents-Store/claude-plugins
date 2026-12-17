"""Final fix wave B4: a result folder that cannot be searched is an incomplete run, never an empty one.

`os.path.lexists` reads every error as "not there", so a folder that is not searchable (EACCES) read as one that holds no results, and a run with no results reads as clean. The importers now ask
`importkit.present`, which says "absent" for FileNotFoundError alone and raises `Skip` for every other error, and each place marks the run incomplete. The tests run as root (permission bits do not
apply), so the error is injected where the code asks: `os.lstat` of one named path raises PermissionError, the answer of an unsearchable parent folder."""
from __future__ import annotations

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


class NoPlaceStillAsksLexists(unittest.TestCase):
    def test_the_ten_places_of_the_review_no_longer_use_lexists(self):
        here = Path(__file__).resolve().parents[1] / "skills"
        for rel in ("telegram-qa/scripts/tg_results.py", "mcp-qa/scripts/mcp_results.py", "cli-qa/scripts/cli_results.py", "mcp-qa/scripts/mcp_lint.py", "cli-qa/scripts/tui_cmd.py",
                    "api-qa/scripts/api_results.py", "cli-qa/scripts/cli_discover.py", "mcp-qa/scripts/mcp_probe.py"):
            self.assertNotIn("lexists", (here / rel).read_text(encoding="utf-8"), rel)


if __name__ == "__main__":
    unittest.main()
