"""The live fixtures read as files (no Docker needed): what pins them, and what the build of the Go fixture is allowed to do."""
from __future__ import annotations

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402,F401  (puts the test helpers on the path)
import mcp_cli_live as L  # noqa: E402
import provision  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GO = FIXTURES / "cli_go"


class GoFixture(unittest.TestCase):
    def test_go_sum_pins_cobra_pflag_and_mousetrap_by_hash(self):
        lines = (GO / "go.sum").read_text().splitlines()
        for module, version in (("github.com/spf13/cobra", "v1.10.2"), ("github.com/spf13/pflag", "v1.0.9"), ("github.com/inconshreveable/mousetrap", "v1.1.0")):
            source = [l for l in lines if l.startswith("%s %s h1:" % (module, version))]              # the hash of the module's files, not only of its go.mod
            self.assertEqual(len(source), 1, module)
            self.assertRegex(source[0], r" h1:[A-Za-z0-9+/]{43}=$", module)
        self.assertTrue(all(re.fullmatch(r"\S+ v\S+(?:/go\.mod)? h1:[A-Za-z0-9+/]{43}=", line) for line in lines if line.strip()))

    def test_the_build_checks_what_it_reads_against_go_sum_and_the_checksum_database(self):
        docker = (GO / "Dockerfile").read_text()
        instructions = [l for l in docker.splitlines() if not l.lstrip().startswith("#")]
        code = "\n".join(instructions)
        self.assertIn("ENV GOFLAGS=-mod=mod", code)
        self.assertLess(code.index("ENV GOFLAGS=-mod=mod"), code.index("go mod vendor"))                  # go.sum is read, never rewritten around
        for forbidden in ("GONOSUMDB", "GONOSUMCHECK", "GOSUMDB=off", "GOFLAGS=-insecure", "-insecure", "GOINSECURE", "GOPRIVATE", "GOFLAGS=-mod=mod -", "go mod tidy", "go get"):
            self.assertNotIn(forbidden, code, forbidden)
        self.assertIn("COPY go.mod go.sum main.go", code)
        self.assertRegex(docker, r"(?m)^# THE BUILD USES THE NETWORK, ONCE")                              # said plainly where the build is written

    def test_the_golang_base_is_the_digest_of_the_lock_and_the_network_use_is_said_in_every_place(self):
        entry = provision.load_lock()["tools"]["golang"]
        self.assertIn("FROM golang@%s" % entry["digest"], (GO / "Dockerfile").read_text())
        self.assertIn("Go module proxy", entry["note"])
        self.assertNotIn("builds it with no network", entry["note"])
        readme = (Path(__file__).resolve().parent / "README.md").read_text()
        row = next(l for l in readme.splitlines() if l.startswith("| `fixtures/cli_go`"))
        self.assertIn("Go module proxy", row)
        self.assertNotIn("build needs no network", row)


class BaseImages(unittest.TestCase):
    def test_every_python_fixture_builds_on_the_pinned_python_slim(self):
        pinned = provision.load_lock()["tools"]["python-slim"]["digest"]
        for folder in sorted(FIXTURES.iterdir()):
            docker = (folder / "Dockerfile")
            if folder.name.startswith(("mcp_", "cli_clean", "cli_buggy", "tui_")):
                self.assertIn("FROM python:3.12-slim@%s" % pinned, docker.read_text(), folder.name)

    def test_the_tui_fixtures_say_that_the_tmux_package_is_not_pinned(self):
        for name in ("tui_clean", "tui_buggy"):
            text = (FIXTURES / name / "Dockerfile").read_text()
            self.assertRegex(text, r"(?i)moving part", name)
            self.assertIn("apt-get install -y --no-install-recommends tmux", text)


class Skips(unittest.TestCase):
    def test_a_fixture_image_that_cannot_be_built_skips_the_class_with_the_reason(self):
        with mock.patch.object(harness, "docker", lambda *args, **kw: (1, "", "pull access denied")):
            with self.assertRaises(unittest.SkipTest) as caught:
                L.build_image("mcp_clean", "no-such-tag")
        self.assertIn("pull access denied", str(caught.exception))
        self.assertIn("dq-live-mcp-clean:no-such-tag", str(caught.exception))

    def test_the_cli_class_needs_the_pinned_golang_image_before_it_builds_anything(self):
        source = (Path(__file__).resolve().parent / "test_live_mcp_cli.py").read_text()
        body = source[source.index("class CliLive"):source.index("def open(self, fixture: str, *, mode")]
        self.assertIn('"golang"', body)
        self.assertLess(body.index("need_tool(tool)"), body.index("L.build_image"))

    def test_a_missing_pinned_tool_skips_with_its_name(self):
        with mock.patch.object(provision, "_docker_state", lambda *a, **k: (False, "image not pulled")):
            with self.assertRaises(unittest.SkipTest) as caught:
                harness.need_tool("golang")
        self.assertIn("golang", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
