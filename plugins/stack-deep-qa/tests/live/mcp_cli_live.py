"""Helpers of the live MCP, CLI and TUI checks (plan 5, task 19): the seeded fixture pairs, their images, and a project session that holds one target.

Every image here is built from the plugin's pinned `python-slim` (or, for the Go fixture, a pinned `golang`) and tagged `dq-live-<fixture>:<tag>`; the
build uses the network of the Docker engine once (to read the hash-locked wheels), nothing else does. A session is one temporary project with a confirmed scope that
names one `mcp` or `cli` target, one run, and the fixture's Compose service (which only holds the image: the target runner starts the program itself).
The Go fixture's image build also reads three modules from the Go module proxy (checked against `go.sum` and the checksum database); everything that runs is offline. Nothing publishes a port: a target here is a stdio server or a command line, and the Compose file has no `ports`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402  (also puts every script folder on sys.path)
from helpers import CLIQA, MCPQA  # noqa: E402
import paths  # noqa: E402
import provision  # noqa: E402

FIXTURES = HERE / "fixtures"
LIVE_LABEL = provision.RUN_LABEL

SCOPE_HEAD = ("version: 1\n"
              "project: live-%s\n"
              "capability_level: L0\n"
              "targets:\n")


LOOPBACK_TARGET = ("  - id: local-ip\n    kind: host\n    match: %s\n    env: local\n    classes: [observe, mutate, active-scan]\n    rate: {rps: 50, burst: 100}\n"
                   % harness.LOOPBACK)          # the bridge and the Inspector name the loopback of the target's own namespace on their command lines: the guard judges it like any host


def target_entry(*, kind: str, name: str, run: Sequence[str], service: Optional[str] = "server", classes: Sequence[str] = ("observe", "mutate", "active-scan"),
                 extra: str = "") -> str:
    words = ", ".join(json.dumps(w) for w in run)
    text = ("  - id: %s\n    kind: %s\n    match: %s\n    env: local\n    classes: [%s]\n    rate: {rps: 50, burst: 100}\n    run: [%s]\n"
            % (name, kind, name, ", ".join(classes), words))
    if service:
        text += "    service: %s\n" % service
    return text + extra


def image_tag(fixture: str, tag: str) -> str:
    return "dq-live-%s:%s" % (fixture.replace("_", "-"), tag)


def image_id(tag: str) -> Optional[str]:
    code, out, _err = harness.docker("image", "inspect", "--format", "{{.Id}}", tag, timeout=60.0)
    return out.strip() if code == 0 and out.strip() else None


def build_image(fixture: str, tag: str, *, timeout: float = 1800.0) -> str:
    """Build `tests/live/fixtures/<fixture>/Dockerfile` as `dq-live-<fixture>:<tag>` unless it exists; the image id. The build context is the fixture folder itself."""
    wanted = image_tag(fixture, tag)
    found = image_id(wanted)
    if found:
        return found
    code, out, err = harness.docker("build", "--label", "%s=live-build" % LIVE_LABEL, "-t", wanted, "-q", str(FIXTURES / fixture), timeout=timeout)
    if code != 0:
        raise unittest.SkipTest("cannot build %s (the build reads packages from the network once): %s" % (wanted, (err or out).strip()[-300:]))      # not a failure of the plugin: the live test cannot start
    return out.strip()


class Project:
    """One temporary project of a live check: a copy of the fixture folder's Compose file, a confirmed scope with the given targets, one run, and the sandbox up."""

    def __init__(self, test: unittest.TestCase, fixture: str, scope_targets: str, *, mode: str = "standard") -> None:
        harness.require_live(test)
        import tempfile
        import confirmations
        import qa_guard
        import state
        self.test = test
        self.root = Path(tempfile.mkdtemp(prefix="deep-qa-live-"))
        test.addCleanup(shutil.rmtree, str(self.root), True)
        os.chmod(str(self.root), 0o755)
        shutil.copyfile(str(FIXTURES / fixture / "compose.yml"), str(self.root / "compose.yml"))
        state.init_state(self.root)
        (self.root / paths.STATE_DIR / "scope.yml").write_text(SCOPE_HEAD % fixture.replace("_", "-") + LOOPBACK_TARGET + scope_targets, encoding="utf-8")
        self.run_id = state.new_run(self.root, mode)
        scope = qa_guard.need_scope(self.root)
        confirmations.confirm(paths.approvals_dir(self.root), run_id=self.run_id, scope_sha256=scope.sha256,
                              answer="yes, this scope is right (live harness plays the human)")
        self.live = harness.LiveSession(test, self.root, self.run_id)
        test.addCleanup(self.live.cleanup)           # registered after the folder's removal, so it runs first: it needs the folder to run `sandbox.py down`

    def up(self) -> None:
        done = self.live.sandbox("up", "--run", self.run_id, "--compose", "compose.yml", timeout=900.0)
        if done.returncode != 0:
            raise AssertionError("sandbox up failed (exit %d): %s" % (done.returncode, done.stderr.strip()[-800:]))

    @property
    def run_dir(self) -> Path:
        return self.live.runs_dir()

    def script(self, path: Path, *args: str, timeout: float = 900.0, stdin: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
        return self.live.script(path, *args, timeout=timeout, stdin=stdin)

    def json_line(self, done: "subprocess.CompletedProcess[str]") -> dict:
        lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
        return json.loads(lines[-1]) if lines else {}


# ---------------------------------------------------------------- the three surfaces of one project

def read_json(path: Path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Surface:
    """A project plus the plugin's own scripts of one surface (`mcp-qa` or `cli-qa`), driven the way the agent drives them: one subprocess per command, the JSON line it prints, its exit code."""

    folder: Path

    def __init__(self, project: Project, scripts: Path, name: str) -> None:
        self.project, self.scripts, self.name = project, scripts, name
        self.target = "%s:%s" % (self.kind, name)

    kind = ""

    @property
    def run_id(self) -> str:
        return self.project.run_id

    @property
    def run_dir(self) -> Path:
        return self.project.run_dir

    def call(self, script: str, *args: str, timeout: float = 1800.0) -> "subprocess.CompletedProcess[str]":
        return self.project.script(self.scripts / script, *args, timeout=timeout)

    def say(self, script: str, *args: str, timeout: float = 1800.0) -> Tuple[int, dict, str]:
        done = self.call(script, *args, timeout=timeout)
        return done.returncode, self.project.json_line(done), done.stderr

    def candidates(self, script: str, surface_folder: str) -> List[dict]:
        done = self.call(script, "candidates", "--run", self.run_id, "--dir", ".deep-qa/runs/%s/%s" % (self.run_id, surface_folder))
        if done.returncode != 0:
            raise AssertionError("%s candidates: exit %d: %s" % (script, done.returncode, done.stderr.strip()[-400:]))
        document = read_json(Path(self.project.json_line(done)["out"]))
        return document["candidates"] if isinstance(document, dict) else []


class McpSurface(Surface):
    kind = "mcp"

    def __init__(self, project: Project, name: str) -> None:
        super().__init__(project, MCPQA, name)

    def mcp(self, *args: str, timeout: float = 1800.0) -> Tuple[int, dict, str]:
        return self.say("mcp_cmd.py", *args, "--run", self.run_id, timeout=timeout)

    def up(self, *extra: str) -> Tuple[int, dict, str]:
        return self.say("mcp_cmd.py", "up", "--run", self.run_id, "--target", self.target, *extra)

    def down(self) -> None:
        self.call("mcp_cmd.py", "down", "--run", self.run_id)

    def starts(self) -> int:
        counter = self.run_dir / "mcp" / "target" / "starts.txt"
        return len(counter.read_text(encoding="utf-8").splitlines()) if counter.exists() else 0


class CliSurface(Surface):
    kind = "cli"

    def __init__(self, project: Project, name: str) -> None:
        super().__init__(project, CLIQA, name)

    def cli(self, script: str, command: str, *args: str, timeout: float = 1800.0) -> Tuple[int, dict, str]:
        return self.say(script, command, "--run", self.run_id, *args, timeout=timeout)

    def run(self, *argv: str, input_kind: str = "benign", extra: Sequence[str] = ()) -> Tuple[int, dict, str]:
        return self.say("cli_cmd.py", "run", "--run", self.run_id, "--target", self.target, "--input", input_kind, *extra, "--", *argv)

    def down(self) -> None:
        self.call("cli_cmd.py", "down", "--run", self.run_id)


def copy_vendor(root: Path, fixture: str, tag: str) -> None:
    """The `vendor` folder that the Go fixture's image made at build time (`go mod vendor`, the modules pinned by `go.sum`), copied out into the project under test: the plugin's Go fuzz run needs the
    module vendored because its container has no network, and the third-party sources are never stored in the repository."""
    image = image_tag(fixture, tag)
    done = subprocess.run(["docker", "run", "--rm", "--network", "none", "--label", "%s=live-copy" % LIVE_LABEL, "--entrypoint", "tar", image, "-C", "/usr/local/lib/acme", "-cf", "-", "vendor"],
                          capture_output=True, timeout=300)
    if done.returncode != 0:
        raise AssertionError("cannot read the vendor folder of %s: %s" % (image, done.stderr.decode("utf-8", "replace")[-300:]))
    unpack = subprocess.run(["tar", "-C", str(root), "-xf", "-"], input=done.stdout, capture_output=True, timeout=120)
    if unpack.returncode != 0:
        raise AssertionError("cannot unpack the vendor folder: %s" % unpack.stderr.decode("utf-8", "replace")[-300:])
