"""The harness removes its temporary project folder even when building the project fails (no Docker needed)."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


class Cleanup(unittest.TestCase):
    def test_a_failure_while_building_the_project_leaves_no_folder(self):
        class Probe(unittest.TestCase):
            def runTest(self):
                pass

        probe = Probe()
        made = []
        real = harness.tempfile.mkdtemp

        def remember(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        with mock.patch.object(harness, "require_live"), mock.patch.object(harness.tempfile, "mkdtemp", remember), \
                mock.patch.object(harness.state, "init_state", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                harness.project(probe)
        self.assertEqual(len(made), 1)
        self.assertTrue(Path(made[0]).is_dir())                    # still there until the probe's cleanups run
        probe.doCleanups()
        self.assertFalse(Path(made[0]).exists())


class DoctorRow(unittest.TestCase):
    def test_an_absent_not_installed_part_is_an_empty_list(self):                 # final fix wave D4 (final M2)
        self.assertEqual(harness.tools_not_installed("23 of 23 provisioned tools installed"), [])
        self.assertEqual(harness.tools_not_installed(""), [])
        self.assertEqual(harness.tools_not_installed("1 of 23 provisioned tools not installed: noir (provision.py install; DEEP_QA_TOOLS_DIR set)"),
                         ["noir"])
        self.assertEqual(harness.tools_not_installed("2 of 23 provisioned tools not installed: noir, zap-x (provision.py install; x)"),
                         ["noir", "zap-x"])


class ProxyLogReading(unittest.TestCase):
    def test_a_denial_that_the_client_cut_short_is_still_a_denial(self):           # final fix wave E1: `TCP_DENIED_ABORTED/403` under load
        import test_live_egress
        import test_live_network
        aborted = "1796888760.764      0 10.0.87.2 TCP_DENIED_ABORTED/403 295 CONNECT allowed.example.test:443 - HIER_NONE/- text/html"
        plain = "1796888760.760      0 10.0.87.2 TCP_DENIED/403 1570 GET http://other.example.test/ - HIER_NONE/- text/html"
        served = "1796888760.737      1 10.0.87.2 TCP_MISS/200 213 GET http://allowed.example.test/ - HIER_DIRECT/10.0.88.3 -"
        tunnel = "1796888760.763      0 10.0.87.2 TCP_TUNNEL/200 39 CONNECT allowed.example.test:80 - HIER_DIRECT/10.0.88.3 -"
        for pattern in (test_live_egress.EgressLive.DENIED, test_live_network.DENIED):
            self.assertTrue(pattern.search(aborted))
            self.assertTrue(pattern.search(plain))
            self.assertFalse(pattern.search(served))
            self.assertFalse(pattern.search(tunnel))

    def test_the_log_reader_waits_for_the_denial_lines_not_just_for_any_line_naming_them(self):
        import test_live_egress

        class Probe(test_live_egress.EgressLive):
            reads = 0

        aborted = "TCP_DENIED_ABORTED/403 295 CONNECT allowed.example.test:443"
        before = "TCP_TUNNEL/200 39 CONNECT allowed.example.test:443"              # the line is there, but it is no denial yet
        answers = [(0, before, ""), (0, before + "\n" + aborted, "")]

        def logs(*_args, **_kwargs):
            return answers.pop(0) if len(answers) > 1 else answers[0]
        with mock.patch.object(test_live_egress.harness, "docker", logs), mock.patch.object(test_live_egress.time, "sleep"):
            live = type("Live", (), {"run_id": "20261210-074609-c12c"})()
            lines = Probe("test_egress_live").proxy_log(live, ["allowed.example.test:443"], [], seconds=30.0)
        self.assertTrue(any("ABORTED" in l for l in lines), lines)


if __name__ == "__main__":
    unittest.main()
