"""Local-only mode (`DEEP_QA_LIVE_LOCAL_ONLY=1`) promises that no container opens a port on this machine. A sandbox's publisher does, so every live test module that can bring a sandbox up must go through
one helper (`harness.require_ports`, `harness.require_live`, which `harness.project` and `harness.session` call) and skip in local-only mode. These tests fail when a module that starts a sandbox does not."""
from __future__ import annotations

import inspect
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import harness  # noqa: E402

# what brings a sandbox up from a live test module: the harness's session and project, a sandbox command, a module's own `sandbox_up`, the publisher itself
STARTERS = re.compile(r"harness\.(?:project|session)\(|\.sandbox\(|sandbox_up\(|sandbox\.main\(|publish\.start\(|SANDBOX,\s*\"up\"|sandbox\.py\"?,\s*\"up\"")
GATES = re.compile(r"harness\.(?:require_live|require_ports|ports_allowed|project|session)\(")
EXPLICIT = re.compile(r"(?:require_live|require_ports|ports_allowed)\(")


def live_modules():
    return sorted(HERE.glob("test_live_*.py"))


class PortsGuard(unittest.TestCase):
    def test_every_live_module_that_can_start_a_sandbox_uses_the_helper(self):
        starters = []
        for path in live_modules():
            text = path.read_text(encoding="utf-8")
            if STARTERS.search(text):
                starters.append(path.name)
                self.assertRegex(text, GATES, "%s can bring a sandbox up and never calls harness.require_live, require_ports, ports_allowed, project or session" % path.name)
        self.assertGreaterEqual(len(starters), 8, starters)                                   # the pattern really finds the modules: dynamic, network, sandbox, android, ios, ...
        for name in ("test_live_android.py", "test_live_ios.py"):
            self.assertIn(name, starters)
            self.assertRegex((HERE / name).read_text(encoding="utf-8"), EXPLICIT, "%s has its own sandbox_up and must call the helper itself" % name)

    def test_the_harness_entry_points_all_use_the_one_helper(self):
        self.assertIn("require_ports(", inspect.getsource(harness.require_live))
        for function in (harness.project, harness.session):
            self.assertRegex(inspect.getsource(function), r"require_live\(|require_ports\(|\bproject\(", function.__name__)
        self.assertIn("require_live(test)", inspect.getsource(harness.project))
        self.assertIn("LOCAL_ONLY_ENV", inspect.getsource(harness.LiveSession.sandbox))

    def test_ports_are_allowed_only_when_live_and_not_local_only(self):
        for environ, wanted in (({}, False), ({"DEEP_QA_LIVE": "1"}, True), ({"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LOCAL_ONLY": "1"}, False), ({"DEEP_QA_LIVE_LOCAL_ONLY": "1"}, False),
                                ({"DEEP_QA_LIVE": "0"}, False), ({"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LOCAL_ONLY": "0"}, True)):
            self.assertEqual(harness.ports_allowed(environ), wanted, environ)

    def test_local_only_skips_before_the_engine_is_asked(self):
        asked = []
        with mock.patch.dict(os.environ, {"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LOCAL_ONLY": "1"}), mock.patch.object(harness, "docker", lambda *a, **k: asked.append(a) or (0, "", "")):
            for call in (harness.require_live, harness.require_ports):
                with self.assertRaises(unittest.SkipTest):
                    call(self)
            with self.assertRaises(unittest.SkipTest):
                harness.project(self)
            with self.assertRaises(unittest.SkipTest):
                harness.session(self)                                   # no image is looked up or pulled before the guard has spoken
            live = harness.LiveSession.__new__(harness.LiveSession)
            with self.assertRaises(unittest.SkipTest):
                live.sandbox("up")
        self.assertEqual(asked, [])

    def test_without_the_variables_the_live_tests_still_skip(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEP_QA_LIVE", None)
            os.environ.pop("DEEP_QA_LIVE_LOCAL_ONLY", None)
            with self.assertRaises(unittest.SkipTest):
                harness.require_live(self)


if __name__ == "__main__":
    unittest.main()
