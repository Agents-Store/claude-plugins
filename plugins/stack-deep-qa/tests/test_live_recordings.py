"""What the importers do with the real output of the live Android run (Task 14), read from the recordings under `fixtures/<tool>/live/`. The documented fixtures of the
earlier tasks were written by hand from the tools' manuals; these are the tools' own words, rewritten for commit by `record.rewrite`."""
from __future__ import annotations

import json
import unittest

from helpers import *  # noqa: F401,F403
import mobile_results
import secrets_scrub
import state

APP = "com.app.damnvulnerablebank"


class Maestro(unittest.TestCase):
    def test_the_real_report_of_a_passing_flow_is_read(self):
        report = FIXTURES / "maestro/live/report.xml"
        text = report.read_text(encoding="utf-8")
        self.assertIn('status="SUCCESS"', text)                                    # the value Maestro 2.13.0 writes for a passed case
        self.assertEqual(mobile_results.passed_flows(report), ["health"])
        self.assertEqual(mobile_results.flow_outcomes(report), {"health": True})
        self.assertEqual(mobile_results.failed_count(report), 0)

    def test_a_flow_that_lost_the_device_is_an_error_and_a_locator_problem_never_a_finding(self):      # the real report of a flow whose launchApp met `device offline`
        report = FIXTURES / "maestro/live/report-device-offline.xml"
        text = report.read_text(encoding="utf-8")
        self.assertIn('status="ERROR"', text)
        self.assertEqual(mobile_results.passed_flows(report), ["health"])
        self.assertEqual(mobile_results.flow_outcomes(report), {"health": True, "balance": False})
        self.assertEqual(mobile_results.failed_count(report), 1)
        commands = json.loads((FIXTURES / "maestro/live/commands-device-offline.json").read_text(encoding="utf-8"))
        names = [mobile_results._command_name(entry)[0] for entry in commands]
        self.assertEqual(names[:3], ["defineVariablesCommand", "applyConfigurationCommand", "launchAppCommand"])
        with secrets_scrub.active(make_project(self, {})):
            step = mobile_results.failing_step(commands)
        self.assertEqual((step.command, step.status), ("launchAppCommand", "FAILED"))
        self.assertIn("device offline", step.message)                                          # the real message of the driver that lost its device
        self.assertFalse(step.command.startswith("assert"))                                    # a launch that failed is not an assertion: never a finding

    def test_the_real_commands_file_names_its_commands_as_the_importer_expects(self):
        commands = json.loads((FIXTURES / "maestro/live/commands.json").read_text(encoding="utf-8"))
        names = [mobile_results._command_name(entry)[0] for entry in commands]
        self.assertEqual(names, ["defineVariablesCommand", "applyConfigurationCommand", "launchAppCommand", "tapOnElement", "inputTextCommand", "hideKeyboardCommand",
                                 "tapOnElement", "assertConditionCommand"])
        self.assertTrue(all(entry["metadata"]["status"] == "COMPLETED" for entry in commands))
        with secrets_scrub.active(make_project(self, {})):
            self.assertIsNone(mobile_results.failing_step(commands))
        env = commands[0]["command"]["defineVariablesCommand"]["env"]
        self.assertEqual(env["MAESTRO_CLI_NO_ANALYTICS"], "1")                                 # the switches of the plugin reached the flow's own environment

    def test_the_real_folder_listing_names_a_flow_by_its_name(self):
        listing = (FIXTURES / "maestro/live/folder-listing.txt").read_text(encoding="utf-8").split()
        self.assertIn("report.xml", listing)
        self.assertTrue(any(line.endswith("/health/commands.json") for line in listing))      # artifacts/<time>/<flow name>/commands.json
        self.assertTrue(any(line.endswith("/health/logs/device-logcat.txt") for line in listing))


class Monkey(unittest.TestCase):
    def test_the_real_output_of_a_clean_run_has_events_and_no_candidate(self):
        text = (FIXTURES / "monkey/live/run-output.txt").read_text(encoding="utf-8")
        self.assertIn("Events injected: 60", text)
        self.assertIn("// Monkey finished", text)
        self.assertIn(":Monkey: seed=1234 count=60", text)
        self.assertGreater(len([line for line in text.splitlines() if line.startswith(":Sending")]), 20)
        root = make_project(self, {})
        state.init_state(root)
        run_id = state.new_run(root, "standard")
        found = mobile_results.monkey_candidates(text, "", app=APP, run_dir=state.paths.run_dir(root, run_id), command=["adb", "-s", "emulator-5554", "shell", "monkey"])
        self.assertEqual(found["candidates"], [])
        self.assertIsNone(found["failure"])


if __name__ == "__main__":
    unittest.main()
