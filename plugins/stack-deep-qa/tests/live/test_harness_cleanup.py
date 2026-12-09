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


if __name__ == "__main__":
    unittest.main()
