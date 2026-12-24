"""Plan 6 task 11 a3 T9 (gaps 61, 48, 71, 82): a second `candidates` run merges by candidate id instead of overwriting the file.

The importers' `candidates` function is replaced by the demo result of `tests/fixtures/candidates/` (an earlier file and a later one that share one id); what is under test is the
command around it: the merge, `--replace`, the printed count, an id that another file holds, and the message `findings.py` gives when two files carry one id.
"""
from __future__ import annotations

import copy
import json
from unittest import mock

from helpers import *  # noqa: F401,F403
import api_results
import cli_results
import dast_import
import findings
import importkit
import pw_results
import static_import
import tg_results

RUN = "20261222-101500-abcd"
FIX = PLUGIN / "tests/fixtures/candidates"
EARLIER = json.loads((FIX / "earlier.json").read_text())
LATER = json.loads((FIX / "later.json").read_text())


def with_prefix(document, prefix):
    return json.loads(json.dumps(document).replace("API-", prefix + "-"))


class Case(unittest.TestCase):
    PREFIX = "API"

    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "candidates").mkdir(parents=True)

    def earlier(self, name):
        path = self.run_dir / "candidates" / name
        path.write_text(json.dumps(with_prefix(EARLIER, self.PREFIX)))
        return path

    def later(self):
        return with_prefix(LATER, self.PREFIX)

    def ids(self, path):
        return [c["id"] for c in json.loads(path.read_text())["candidates"]]

    def titles(self, path):
        return {c["id"]: c["title"] for c in json.loads(path.read_text())["candidates"]}


class Importkit(Case):
    def settle(self, name="x.json", **kw):
        result = copy.deepcopy(self.later())
        stats = importkit.settle(self.run_dir, self.run_dir / "candidates" / name, result, **kw)
        return result, stats

    def test_a_fresh_candidate_replaces_the_same_id_and_one_only_in_the_old_file_is_kept(self):
        self.earlier("x.json")
        result, stats = self.settle()
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0001", "API-aaaa0003", "API-aaaa0002"])
        self.assertIn("(later)", result["candidates"][0]["title"])
        self.assertEqual((stats["replaced"], stats["kept_from_earlier"], stats["already_listed"]), (1, 1, 0))

    def test_replace_does_not_read_the_old_file(self):
        (self.run_dir / "candidates" / "x.json").write_text("not json")
        result, stats = self.settle(replace=True)
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0001", "API-aaaa0003"])
        self.assertEqual((stats["replaced"], stats["kept_from_earlier"]), (0, 0))

    def test_an_old_file_that_cannot_be_read_is_not_overwritten_without_replace(self):
        (self.run_dir / "candidates" / "x.json").write_text("not json")
        with self.assertRaises(ValueError) as caught:
            self.settle()
        self.assertIn("--replace", str(caught.exception))

    def test_an_id_that_another_file_holds_is_dropped_and_that_file_is_named(self):
        self.earlier("copy.json")
        result, stats = self.settle()
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0003"])
        self.assertEqual((stats["already_listed"], stats["files"]), (1, ["copy.json"]))
        self.assertIn("candidates/copy.json", " ".join(importkit.settle_notes(stats, self.run_dir / "candidates" / "x.json")))

    def test_an_id_in_the_old_file_that_another_file_holds_is_not_kept(self):
        self.earlier("x.json")
        (self.run_dir / "candidates" / "other.json").write_text(json.dumps({"candidates": [{"id": "API-aaaa0002"}]}))
        result, stats = self.settle()
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0001", "API-aaaa0003"])
        self.assertEqual(stats["kept_from_earlier"], 0)

    def test_a_file_outside_candidates_is_not_held_against(self):
        self.earlier("x.json")
        (self.run_dir / "verify").mkdir()
        result = copy.deepcopy(self.later())
        stats = importkit.settle(self.run_dir, self.run_dir / "verify" / "y.json", result)
        self.assertEqual((stats["already_listed"], len(result["candidates"])), (0, 2))

    def test_an_id_the_old_file_carries_twice_is_kept_once_and_an_old_one_held_elsewhere_is_counted_as_dropped(self):
        old = [{"id": "API-aaaa0002", "title": "first"}, {"id": "API-aaaa0002", "title": "second"}, {"id": "API-aaaa0009", "title": "held elsewhere"}]
        (self.run_dir / "candidates" / "x.json").write_text(json.dumps({"candidates": old}))
        (self.run_dir / "candidates" / "other.json").write_text(json.dumps({"candidates": [{"id": "API-aaaa0009"}]}))
        result, stats = self.settle()
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0001", "API-aaaa0003", "API-aaaa0002"])       # fresh, then the old one once
        self.assertEqual(result["candidates"][2]["title"], "first")                                                         # the first entry wins
        self.assertEqual((stats["kept_from_earlier"], stats["dropped_from_earlier"], stats["replaced"]), (1, 1, 0))
        text = " ".join(importkit.settle_notes(stats, self.run_dir / "candidates" / "x.json"))
        self.assertIn("1 candidate(s) of an earlier run are dropped from x.json", text)
        self.assertIn("candidates/other.json", text)

    def test_the_old_duplicate_of_a_replaced_id_counts_one_replacement(self):
        old = [{"id": "API-aaaa0001", "title": "a"}, {"id": "API-aaaa0001", "title": "b"}]
        (self.run_dir / "candidates" / "x.json").write_text(json.dumps({"candidates": old}))
        result, stats = self.settle()
        self.assertEqual((stats["replaced"], stats["kept_from_earlier"], stats["dropped_from_earlier"]), (1, 0, 0))
        self.assertEqual([c["id"] for c in result["candidates"]], ["API-aaaa0001", "API-aaaa0003"])

    def test_the_notes_say_what_was_kept(self):
        self.earlier("x.json")
        _result, stats = self.settle()
        text = " ".join(importkit.settle_notes(stats, self.run_dir / "candidates" / "x.json"))
        self.assertIn("1 candidate(s) of an earlier run stay in x.json", text)
        self.assertIn("--replace", text)


def cli(module, *args, root, **kw):
    return run_main(module, "--root", str(root), *args, cwd=root)


class ApiResults(Case):
    PREFIX = "API"

    def run_cands(self, *extra):
        folder = self.run_dir / "api" / "schemathesis" / "1"
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(api_results, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(api_results, "candidates", "--run", RUN, "--tool", "schemathesis", "--dir", str(folder), *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("api-schemathesis.json")
        done = self.run_cands()
        summary = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"]), (1, 1, 0))
        self.assertEqual(summary["candidates"], len(self.ids(out)))              # the printed count is the file
        self.assertEqual(set(self.ids(out)), {"API-aaaa0001", "API-aaaa0002", "API-aaaa0003"})
        self.assertIn("(later)", self.titles(out)["API-aaaa0001"])
        self.assertIn("--replace", done.stderr)

    def test_replace_overwrites_as_before(self):
        out = self.earlier("api-schemathesis.json")
        done = self.run_cands("--replace")
        summary = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(self.ids(out), ["API-aaaa0001", "API-aaaa0003"])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["candidates"]), (0, 0, 2))

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("api-copy.json")
        done = self.run_cands()
        summary = json.loads(done.stdout.strip().splitlines()[-1])
        out = self.run_dir / "candidates" / "api-schemathesis.json"
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))
        self.assertEqual(self.ids(out), ["API-aaaa0003"])
        self.assertIn("candidates/api-copy.json", done.stderr)


class DastImport(Case):
    PREFIX = "DAST"

    def run_cands(self, *extra):
        folder = self.run_dir / "dast" / "nuclei"
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(dast_import, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(dast_import, "candidates", "--run", RUN, "--tool", "nuclei", "--dir", str(folder), *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("dast-nuclei.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"], summary["candidates"]), (1, 1, 0, 3))
        self.assertEqual(set(self.ids(out)), {"DAST-aaaa0001", "DAST-aaaa0002", "DAST-aaaa0003"})

    def test_replace_overwrites_as_before(self):
        out = self.earlier("dast-nuclei.json")
        self.run_cands("--replace")
        self.assertEqual(self.ids(out), ["DAST-aaaa0001", "DAST-aaaa0003"])

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("dast-copy.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))


class StaticImport(Case):
    PREFIX = "SEC"

    def run_cands(self, *extra):
        with mock.patch.object(static_import, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(static_import, "candidates", "--run", RUN, *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("security-static.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"], summary["candidates"]), (1, 1, 0, 3))
        self.assertEqual(set(self.ids(out)), {"SEC-aaaa0001", "SEC-aaaa0002", "SEC-aaaa0003"})

    def test_replace_overwrites_as_before(self):
        out = self.earlier("security-static.json")
        self.run_cands("--replace")
        self.assertEqual(self.ids(out), ["SEC-aaaa0001", "SEC-aaaa0003"])

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("security-copy.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))


class PwResults(Case):
    PREFIX = "WEB"

    def later(self):
        made = with_prefix(LATER, "WEB")
        made.update({"heal": [], "blocked": [], "other": [], "refused_paths": 0, "attempts": 1})
        return made

    def run_cands(self, *extra):
        report = self.run_dir / "web" / "r.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("{}")
        with mock.patch.object(pw_results, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(pw_results, "candidates", "--run", RUN, "--flow", "login", "--report", str(report), *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("web-login.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"], summary["candidates"]), (1, 1, 0, 3))
        self.assertEqual(set(self.ids(out)), {"WEB-aaaa0001", "WEB-aaaa0002", "WEB-aaaa0003"})

    def test_replace_overwrites_as_before(self):
        out = self.earlier("web-login.json")
        self.run_cands("--replace")
        self.assertEqual(self.ids(out), ["WEB-aaaa0001", "WEB-aaaa0003"])

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("web-copy.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))


class CliResults(Case):
    PREFIX = "CLI"

    def later(self):
        made = with_prefix(LATER, "CLI")
        made.update({"other": [], "failed_runs": [], "refused": [], "scored": False, "complete": True})
        return made

    def run_cands(self, *extra):
        folder = self.run_dir / "cli"
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(cli_results, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(cli_results, "candidates", "--run", RUN, "--dir", str(folder), *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("cli-results.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"], summary["candidates"]), (1, 1, 0, 3))
        self.assertEqual(set(self.ids(out)), {"CLI-aaaa0001", "CLI-aaaa0002", "CLI-aaaa0003"})

    def test_replace_overwrites_as_before(self):
        out = self.earlier("cli-results.json")
        self.run_cands("--replace")
        self.assertEqual(self.ids(out), ["CLI-aaaa0001", "CLI-aaaa0003"])

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("cli-copy.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))


class TgResults(Case):
    PREFIX = "TG"

    def later(self):
        made = with_prefix(LATER, "TG")
        made.update({"other": [], "failed_runs": [], "complete": True})
        return made

    def run_cands(self, *extra):
        folder = self.run_dir / "telegram"
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(tg_results, "candidates", lambda *a, **k: copy.deepcopy(self.later())):
            return cli(tg_results, "candidates", "--run", RUN, "--dir", str(folder), *extra, root=self.root)

    def test_a_second_candidates_run_merges_by_id_and_reports_kept_and_replaced(self):
        out = self.earlier("telegram-results.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["kept_from_earlier"], summary["replaced"], summary["already_listed"], summary["candidates"]), (1, 1, 0, 3))
        self.assertEqual(set(self.ids(out)), {"TG-aaaa0001", "TG-aaaa0002", "TG-aaaa0003"})

    def test_replace_overwrites_as_before(self):
        out = self.earlier("telegram-results.json")
        self.run_cands("--replace")
        self.assertEqual(self.ids(out), ["TG-aaaa0001", "TG-aaaa0003"])

    def test_the_printed_count_equals_the_file_and_an_id_held_elsewhere_is_reported_already_listed(self):
        self.earlier("telegram-copy.json")
        summary = json.loads(self.run_cands().stdout.strip().splitlines()[-1])
        self.assertEqual((summary["candidates"], summary["already_listed"]), (1, 1))


class RealImporters(Case):
    """The merge on what the importers really read: no `candidates()` is replaced. Two demo folders of one tool go through the command, then the second again with `--replace`."""

    def passes(self, module, tool, first, second, name):
        """`(ids the importer reads from each folder, the printed summaries, the file's ids)` after the runs on `first`, `second` (a merge) and `second --replace`."""
        read = {key: [c["id"] for c in module.candidates(tool, folder, run_dir=self.run_dir)["candidates"]] for key, folder in (("first", first), ("second", second))}
        out = self.run_dir / "candidates" / name
        summaries, after = [], []
        for folder, flags in ((first, ()), (second, ()), (second, ("--replace",))):
            done = cli(module, "candidates", "--run", RUN, "--tool", tool, "--dir", str(folder), *flags, root=self.root)
            self.assertEqual(done.returncode, 0, done.stderr)
            summaries.append(json.loads(done.stdout.strip().splitlines()[-1]))
            after.append(self.ids(out))
        return read, summaries, after

    def folders(self, area, tool, files):
        found = []
        for number, (target, source) in enumerate(files, 1):
            folder = self.run_dir / area / tool / str(number)
            folder.mkdir(parents=True)
            (folder / target).write_text((PLUGIN / "tests/fixtures" / source).read_text())
            found.append(folder)
        return found

    def check(self, read, summaries, after):
        first, second = set(read["first"]), set(read["second"])
        self.assertTrue(first - second and second - first)                                     # the two demo folders differ both ways
        self.assertEqual(set(after[0]), first)
        self.assertEqual(set(after[1]), first | second)                                        # a second run keeps the union by id
        self.assertEqual(len(after[1]), len(first | second))                                   # and no id twice
        self.assertEqual((summaries[1]["kept_from_earlier"], summaries[1]["replaced"]), (len(first - second), len(first & second)))
        self.assertEqual(summaries[1]["candidates"], len(first | second))
        self.assertEqual(set(after[2]), second)                                                # `--replace` writes only the fresh ones
        self.assertEqual((summaries[2]["kept_from_earlier"], summaries[2]["replaced"]), (0, 0))

    def test_api_results_merges_two_schemathesis_runs_by_id_and_replace_keeps_only_the_last(self):
        first, second = self.folders("api", "schemathesis", (("events.ndjson", "schemathesis/live/events.ndjson"), ("events.ndjson", "schemathesis/events.ndjson")))
        self.check(*self.passes(api_results, "schemathesis", first, second, "api-schemathesis.json"))

    def test_dast_import_merges_two_zap_reports_by_id_and_replace_keeps_only_the_last(self):
        first, second = self.folders("dast", "zap", (("report.json", "zap/report.json"), ("report.json", "zap/live/report.json")))
        self.check(*self.passes(dast_import, "zap", first, second, "dast-zap.json"))


class FindCandidate(Case):
    def test_find_candidate_names_both_files_when_an_id_differs_between_them(self):
        (self.run_dir / "candidates" / "a.json").write_text(json.dumps(EARLIER))
        (self.run_dir / "candidates" / "b.json").write_text(json.dumps(LATER))
        with self.assertRaises(ValueError) as caught:
            findings.find_candidate(self.run_dir, "API-aaaa0001")
        text = str(caught.exception)
        self.assertIn("candidates/a.json", text)
        self.assertIn("candidates/b.json", text)
        self.assertIn("differ", text)
        self.assertIn("outside candidates/", text)

    def test_the_message_for_identical_copies_names_both_files_too(self):
        (self.run_dir / "candidates" / "a.json").write_text(json.dumps(EARLIER))
        (self.run_dir / "candidates" / "a.copy.json").write_text(json.dumps(EARLIER))
        with self.assertRaises(ValueError) as caught:
            findings.find_candidate(self.run_dir, "API-aaaa0001")
        self.assertIn("candidates/a.copy.json", str(caught.exception))
        self.assertIn("candidates/a.json", str(caught.exception))
        self.assertIn("identical", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
