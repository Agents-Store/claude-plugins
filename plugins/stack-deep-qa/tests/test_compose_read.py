"""Compose files read by the pinned yq with full YAML semantics (plan 3, task 2).

The yq container is faked through `compose_read.RUNNER`. Most tests answer it from recordings of the real container
(`tests/fixtures/compose/yq/<name>/<file>.json`, project paths written as `@ROOT@` and `@PARENT@`; an exit other than 0 is
recorded as `<file>.err.json`); the sources of each recorded project sit beside the recordings.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import common
import compose_read
import provision

LOCK = provision.load_lock()
RUN = "20261209-101500-abcd"
YQ = FIXTURES / "compose/yq"


class RecordedYq:
    """The yq container, answered from the recordings of one fixture project."""

    def __init__(self, name, root, parent):
        self.folder, self.root, self.parent = YQ / name, root, parent
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[:2] == ["docker", "ps"]:
            return 0, "0123456789ab\n", ""
        if argv[:2] == ["docker", "rm"]:
            return 0, "", ""
        source = mounted_source(argv)
        relative = os.path.relpath(source, self.root)
        failure = self.folder / (relative + ".err.json")
        if failure.is_file():
            recorded = json.loads(failure.read_text())
            return recorded["code"], "", recorded["stderr"]
        text = (self.folder / (relative + ".json")).read_text()
        return 0, text.replace("@ROOT@", self.root).replace("@PARENT@", self.parent), ""

    def runs(self):
        return [argv for argv, _kw in self.calls if is_yq_run(argv)]


def project_of(test, name):
    """A temporary copy of fixture project `name` (its sources, `@PARENT@` replaced); (root, parent) as real paths."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    parent = os.path.realpath(tmp.name)
    root = os.path.join(parent, "root")
    folder = YQ / name
    for source in folder.rglob("*"):
        if source.is_file() and not source.name.endswith(".json"):
            target = Path(root) / source.relative_to(folder)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text().replace("@PARENT@", parent))
    return root, parent


def walk_fixture(test, name, files=("compose.yml",)):
    """The problems `compose_read.walk` reports for fixture project `name`; the fake is kept as `test.yq`."""
    root, parent = project_of(test, name)
    test.yq = RecordedYq(name, root, parent)
    with mock.patch.object(compose_read, "RUNNER", test.yq):
        return compose_read.walk(Path(root), list(files), lock=LOCK, run_id=RUN)


class ComposeRead(unittest.TestCase):
    def test_flow_style_and_anchors_are_read(self):                                   # FR-8 cost lifted
        self.assertEqual(walk_fixture(self, "flow-ports-anchors"), [])
        self.assertEqual(len(self.yq.runs()), 1)

    def test_flow_style_include_outside_is_refused(self):                             # Review Focus 4
        for name in ("flow-include-outside", "flow-include-relative-outside"):
            problems = walk_fixture(self, name)
            self.assertIn("include", " ".join(problems), name)
            self.assertIn("outside the project", " ".join(problems), name)

    def test_quoted_and_json_spellings_are_refused_alike(self):                       # FR-7 bypasses
        for name in ("json-include", "quoted-include", "explicit-key-include", "indented-include", "json-extends",
                     "extends-escaped-outside"):
            problems = walk_fixture(self, name)
            self.assertTrue(problems, name)
            self.assertIn("outside the project", " ".join(problems), name)

    def test_multi_document_files_are_refused(self):
        problems = walk_fixture(self, "two-documents")
        self.assertIn("one document", " ".join(problems))

    def test_alias_bomb_is_bounded(self):                                             # yq killed at the memory cap
        problems = walk_fixture(self, "alias-bomb")
        self.assertIn("could not be read", " ".join(problems))
        argv, kw = self.yq.calls[0]
        self.assertEqual(argv[argv.index("--memory") + 1], "512m")
        self.assertEqual(argv[argv.index("--memory-swap") + 1], "512m")
        self.assertEqual(argv[argv.index("--cpus") + 1], "1")
        self.assertEqual(kw["timeout"], compose_read.TIMEOUT)
        self.assertEqual(compose_read.TIMEOUT, 30.0)

    def test_yq_argv_has_no_network_and_no_file_operators(self):
        compose = make_project(self, {"compose.yml": "services: {}\n"}) / "compose.yml"                    # the file the container reads exists
        argv = compose_read.yq_argv(compose, lock=LOCK, run_id=RUN)
        self.assertIn("--network", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        for flag in ("--security-disable-file-ops", "--yaml-fix-merge-anchor-to-spec=true", "-o=json", "explode(.)"):
            self.assertIn(flag, argv)
        self.assertIn("-p=yaml", argv)
        self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=" + RUN)
        mounts = [argv[i + 1] for i, word in enumerate(argv) if word == "-v"]
        self.assertEqual(len(mounts), 1)
        self.assertTrue(mounts[0].startswith("%s:/in/" % compose) and mounts[0].endswith(":ro"), mounts)
        self.assertEqual(argv[argv.index("-o=json") + 1], "explode(.)")                  # the expression is fixed text
        self.assertEqual(argv[-2], "explode(.)")
        self.assertEqual(argv[-1], mounts[0].split(":")[1])
        self.assertIn(provision.image_ref("yq", LOCK), argv)

    def test_remote_include_paths_are_refused(self):
        problems = walk_fixture(self, "include-remote")
        self.assertTrue(problems)
        self.assertIn("remote", " ".join(problems))

    def test_nested_relative_include_inside_the_project_passes(self):
        self.assertEqual(walk_fixture(self, "include-nested-up"), [])
        self.assertEqual(len(self.yq.runs()), 3)                                          # compose.yml, cache.yml, redis.yml

    # ---- the other files Compose reads, and shapes the reader does not follow

    def test_env_file_secret_and_build_paths_outside_the_project_are_refused(self):
        for name, word in (("env-file-outside", "env_file"), ("secret-outside", "secret"), ("build-outside", "build")):
            problems = walk_fixture(self, name)
            self.assertIn(word, " ".join(problems), name)
            self.assertIn("outside the project", " ".join(problems), name)

    def test_an_include_that_is_a_block_scalar_is_refused(self):                     # a string where a list belongs
        problems = walk_fixture(self, "block-scalar-include")
        self.assertIn("include is not a list", " ".join(problems))

    def test_references_lists_every_file_a_service_or_a_top_level_key_names(self):
        doc = {
            "include": ["a.yml", {"path": ["b.yml", "c.yml"], "env_file": ["b.env", "c.env"], "project_directory": "sub"}],
            "services": {
                "web": {"extends": {"file": "base.yml", "service": "base"}, "env_file": ["w.env", {"path": "x.env", "required": False}],
                        "label_file": "l.env", "build": {"context": "app", "dockerfile": "Dockerfile.dev"}},
                "api": {"extends": "web", "env_file": "api.env", "build": "api"},
            },
            "secrets": {"k": {"file": "k.txt"}, "e": {"environment": "VAR"}},
            "configs": {"c": {"file": "c.conf"}},
        }
        found = {(r.kind, r.path) for r in compose_read.references(doc, file=Path("compose.yml"))}
        self.assertEqual(found, {
            ("include", "a.yml"), ("include", "b.yml"), ("include", "c.yml"), ("include-env", "b.env"),
            ("include-env", "c.env"), ("include-dir", "sub"), ("extends", "base.yml"), ("env_file", "w.env"),
            ("env_file", "x.env"), ("env_file", "api.env"), ("label_file", "l.env"), ("build", "app"),
            ("build", os.path.join("app", "Dockerfile.dev")), ("build", "api"), ("secret", "k.txt"), ("config", "c.conf")})
        self.assertTrue(all(r.file == Path("compose.yml") for r in compose_read.references(doc, file=Path("compose.yml"))))
        self.assertEqual(compose_read.references({"services": {"web": {"image": "x"}}}, file=Path("c.yml")), [])

    def test_references_fails_closed_on_a_shape_it_cannot_follow(self):
        for doc in ({"include": "a.yml"}, {"include": [1]}, {"include": [{"path": "a.yml", "extra": "x"}]},
                    {"include": [{"path": 3}]}, {"services": {"web": {"extends": {"file": "a", "extra": "x"}}}},
                    {"services": {"web": {"extends": 5}}}, {"services": {"web": {"env_file": 5}}},
                    {"services": {"web": {"env_file": [{"required": True}]}}}, {"services": {"web": {"build": 7}}},
                    {"services": "x"}, {"services": {"web": "x"}}, {"secrets": {"k": "x"}}):
            with self.assertRaises(compose_read.ComposeReadError, msg=doc):
                compose_read.references(doc, file=Path("compose.yml"))

    def test_a_variable_in_any_path_is_refused_before_compose_config(self):
        root = make_project(self, {"compose.yml": "x\n"})
        services = {"web": {"image": "x"}}
        shapes = {
            "include": {"include": ["${DIR}/inc.yml"], "services": services},
            "include env_file": {"include": [{"path": "a.yml", "env_file": "${DIR}/e.env"}], "services": services},
            "extends": {"services": {"web": {"extends": {"file": "${DIR}/b.yml", "service": "b"}}}},
            "env_file": {"services": {"web": {"image": "x", "env_file": "${ENV_FILE:-.env}"}}},
            "env_file entry": {"services": {"web": {"image": "x", "env_file": [{"path": "${P}/e.env", "required": False}]}}},
            "label_file": {"services": {"web": {"image": "x", "label_file": ["${P}/l.env"]}}},
            "secret": {"services": services, "secrets": {"k": {"file": "${P}/k"}}},
            "config": {"services": services, "configs": {"c": {"file": "${P}/c"}}},
            "build": {"services": {"web": {"build": "${CTX}"}}},
        }
        for label, doc in shapes.items():
            with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: (0, json.dumps(doc), "")):
                problems = compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN)
            self.assertIn("holds a variable", " ".join(problems), label)
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: (0, json.dumps({"services": {"web": {"image": "x", "env_file": ".env"}}}), "")):
            self.assertEqual(compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN), [])

    def test_a_path_that_cannot_be_mounted_is_a_refusal_not_a_usage_error(self):
        root = make_project(self, {"compose.yml": "services: {}\n", "a,b/compose.yml": "services: {}\n", "c:d/compose.yml": "services: {}\n"})
        calls = []
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "{}", "")):
            for name in ("a,b/compose.yml", "c:d/compose.yml"):
                problems = compose_read.walk(root, [name], lock=LOCK, run_id=RUN)
                self.assertIn("cannot be mounted into the yq container", " ".join(problems), name)
                with self.assertRaises(compose_read.ComposeReadError):
                    compose_read.parse(root / name, root=root, lock=LOCK, run_id=RUN)
        self.assertEqual(calls, [])

    # ---- the container call itself

    def test_a_file_over_the_size_cap_is_refused_before_yq_runs(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        (root / "compose.yml").write_text("x: " + "a" * compose_read.MAX_BYTES + "\n")
        calls = []
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "{}", "")):
            problems = compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN)
        self.assertEqual(calls, [])
        self.assertIn("larger than %d bytes" % compose_read.MAX_BYTES, " ".join(problems))
        self.assertEqual(compose_read.MAX_BYTES, 1048576)

    def test_a_file_outside_the_project_is_never_mounted_into_yq(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        other = make_project(self, {"host.yml": "services: {}\n"})
        calls = []
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: calls.append(argv) or (0, "{}", "")):
            with self.assertRaises(compose_read.ComposeReadError):
                compose_read.parse(other / "host.yml", root=root, lock=LOCK, run_id=RUN)
            link = root / "linked.yml"
            link.symlink_to(other / "host.yml")
            with self.assertRaises(compose_read.ComposeReadError):
                compose_read.parse(link, root=root, lock=LOCK, run_id=RUN)
        self.assertEqual(calls, [])

    def test_parse_returns_the_one_document_yq_printed(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        text = json.dumps({"services": {"web": {"image": "x"}}}, indent=2) + "\n"
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: (0, text, "")):
            self.assertEqual(compose_read.parse(root / "compose.yml", root=root, lock=LOCK, run_id=RUN),
                             {"services": {"web": {"image": "x"}}})

    def test_what_yq_prints_must_be_exactly_one_json_mapping(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        deep = "[" * (common.MAX_JSON_DEPTH + 2) + "]" * (common.MAX_JSON_DEPTH + 2)
        cases = {
            "two documents": ('{"a": 1}\n{"b": 2}\n', "one document"),
            "a list": ("[1]\n", "mapping"),
            "a scalar": ('"hello"\n', "mapping"),
            "an empty file": ("null\n", "mapping"),
            "nothing": ("", "could not be read"),
            "not JSON": ("services:\n", "could not be read"),
            "a duplicate key": ('{"include": ["a.yml"], "include": ["b.yml"]}\n', "duplicate"),
            "a nested duplicate key": ('{"services": {"web": {"image": "x", "image": "y"}}}\n', "duplicate"),
            "too deep": ('{"a": ' + deep + "}\n", "deep"),
            "too large": ('{"a": "' + "x" * (common.MAX_JSON_BYTES + 1) + '"}\n', "too large"),
        }
        for label, (text, word) in cases.items():
            with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: (0, text, "")):
                with self.assertRaises(compose_read.ComposeReadError, msg=label) as raised:
                    compose_read.parse(root / "compose.yml", root=root, lock=LOCK, run_id=RUN)
            self.assertIn(word, str(raised.exception), label)

    def test_a_yq_error_is_reported_with_its_masked_tail(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        err = "Error: bad file\n" + "x" * 500 + " token=abcdef0123456789abcdef0123456789"
        with mock.patch.object(compose_read, "RUNNER", lambda argv, **kw: (1, "", err)):
            with self.assertRaises(compose_read.ComposeReadError) as raised:
                compose_read.parse(root / "compose.yml", root=root, lock=LOCK, run_id=RUN)
        message = str(raised.exception)
        self.assertTrue(message.startswith("compose file could not be read: "), message)
        self.assertLessEqual(len(message), len("compose file could not be read: ") + 300)
        self.assertNotIn("abcdef0123456789abcdef0123456789", message)

    def test_a_timeout_removes_the_container_it_started(self):                        # Review Focus 5
        root = make_project(self, {"compose.yml": "services: {}\n"})
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            if is_yq_run(argv):
                return 124, "", "docker: timed out"
            if argv[:2] == ["docker", "ps"]:
                return 0, "0123456789ab\n", ""
            return 0, "", ""
        with mock.patch.object(compose_read, "RUNNER", runner):
            with self.assertRaises(compose_read.ComposeReadError) as raised:
                compose_read.parse(root / "compose.yml", root=root, lock=LOCK, run_id=RUN)
        self.assertIn("could not be read", str(raised.exception))
        run = next(c for c in calls if is_yq_run(c))
        labels = [run[i + 1] for i, word in enumerate(run) if word == "--label"]
        token = next(item for item in labels if not item.startswith("deep-qa.run="))
        listing = next(c for c in calls if c[:2] == ["docker", "ps"])
        self.assertIn("label=" + token, listing)                                          # only the container of this call
        self.assertIn(["docker", "rm", "-f", "0123456789ab"], calls)
        for other in (c for c in calls if c[:2] in (["docker", "ps"], ["docker", "rm"])):
            self.assertNotIn("prune", other)

    def test_a_clean_run_leaves_nothing_to_remove(self):
        root = make_project(self, {"compose.yml": "services: {}\n"})
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            return 0, '{"services": {}}\n', ""
        with mock.patch.object(compose_read, "RUNNER", runner):
            compose_read.parse(root / "compose.yml", root=root, lock=LOCK, run_id=RUN)
        self.assertEqual([c[:2] for c in calls], [["docker", "run"]])

    def test_the_yq_container_carries_the_run_label_or_the_unscoped_one(self):         # Review Focus 5
        document = make_project(self, {"doc.yml": "a: 1\n"}) / "doc.yml"                                  # the file the container reads exists
        argv = compose_read.yq_argv(document, lock=LOCK, run_id=None)
        self.assertEqual(argv[argv.index("--label") + 1], "deep-qa.run=" + provision.UNSCOPED_RUN)
        again = compose_read.yq_argv(document, lock=LOCK, run_id=RUN, token="t0k3n")
        labels = [again[i + 1] for i, word in enumerate(again) if word == "--label"]
        self.assertEqual(labels[0], "deep-qa.run=" + RUN)
        self.assertEqual(len(labels), 2)
        self.assertTrue(labels[1].endswith("=t0k3n"))

    def test_read_yaml_is_the_reader_of_every_yaml_document_with_its_own_size_cap(self):
        root = make_project(self, {"spec.yaml": "x: " + "a" * 2000 + "\n"})
        calls = []
        text = '{"openapi": "3.0.3"}\n'

        def runner(argv, **kw):
            calls.append(argv)
            return 0, text, ""
        self.assertEqual(compose_read.read_yaml(root / "spec.yaml", lock=LOCK, run_id=RUN, max_bytes=4096, what="spec",
                                                runner=runner), {"openapi": "3.0.3"})
        with self.assertRaises(compose_read.ComposeReadError) as raised:
            compose_read.read_yaml(root / "spec.yaml", lock=LOCK, run_id=RUN, max_bytes=1000, what="spec", runner=runner)
        self.assertIn("spec is larger than 1000 bytes", str(raised.exception))
        self.assertEqual(len(calls), 1)

    # ---- the project's own `.env` files and the regular-file rule (moved from the line reader)

    def test_the_env_file_of_every_folder_involved_must_be_a_regular_file_inside_the_project(self):
        other = make_project(self, {"host.env": "A=1\n"})
        root = make_project(self, {"compose.yml": "x\n", "sub/inc.yml": "x\n"})
        doc = {"compose.yml": {"include": ["sub/inc.yml"]}, "sub/inc.yml": {"services": {"s": {"image": "x"}}}}

        def runner(argv, **kw):
            return 0, json.dumps(doc[os.path.relpath(mounted_source(argv), os.path.realpath(str(root)))]), ""
        with mock.patch.object(compose_read, "RUNNER", runner):
            self.assertEqual(compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN), [])
            (root / "sub/.env").symlink_to(other / "host.env")                            # a link out, in an included folder
            problems = compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN)
            self.assertIn("project .env", " ".join(problems))
            (root / "sub/.env").unlink()
            (root / "sub/.env").mkdir()                                                   # not a regular file
            self.assertIn("project .env", " ".join(compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN)))

    def test_a_project_env_that_cannot_be_checked_is_a_problem_and_not_an_absent_file(self):
        # `os.path.lexists` read an unsearchable name as "not there": the project then read as one with no `.env`
        root = make_project(self, {"compose.yml": "x\n", ".env": "A=1\n"})
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path).endswith("/.env"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        def runner(argv, **kw):
            return 0, json.dumps({"services": {"s": {"image": "x"}}}), ""
        with mock.patch.object(compose_read, "RUNNER", runner):
            self.assertEqual(compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN), [])
            with mock.patch.object(os, "lstat", lstat):
                problems = " ".join(compose_read.walk(root, ["compose.yml"], lock=LOCK, run_id=RUN))
        self.assertIn("project .env", problems)
        self.assertIn("cannot be checked", problems)

    def test_read_problem_is_the_one_path_rule(self):
        other = make_project(self, {"host.env": "A=1\n"})
        root = make_project(self, {"ok.env": "A=1\n"})
        (root / "dir").mkdir()
        (root / "lk").symlink_to(other / "host.env")
        os.mkfifo(str(root / "pipe"))
        self.assertIsNone(compose_read.read_problem(root, str(root / "ok.env"), "file", "x"))
        self.assertIsNone(compose_read.read_problem(root, str(root / "dir"), "dir", "x"))
        self.assertIsNone(compose_read.read_problem(root, str(root / "dir"), "any", "x"))
        self.assertIsNone(compose_read.read_problem(root, str(root / "missing"), "file", "x"))
        for path, kind in ((str(root / "lk"), "file"), (str(root / "dir"), "file"), (str(root / "ok.env"), "dir"),
                           (str(root / "pipe"), "file"), (str(root / "pipe"), "any"), ("${X}/a", "file"),
                           (str(root.parent), "dir")):
            self.assertTrue(compose_read.read_problem(root, path, kind, "x"), (path, kind))

    def test_the_module_does_not_import_the_sandbox(self):
        text = (DEEPQA / "compose_read.py").read_text()
        self.assertNotRegex(text, r"(?m)^\s*(import sandbox|from sandbox import)")


if __name__ == "__main__":
    unittest.main()
