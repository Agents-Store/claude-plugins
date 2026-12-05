from __future__ import annotations

import json
import re

from helpers import *  # noqa: F401,F403
import provision
import report

TOML = (REPO / "tests/plugins/stack-deep-qa/plugin-test.toml").read_text(encoding="utf-8")


class Release(unittest.TestCase):
    def test_versions_agree(self):
        plugin = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())["version"]
        market = [p for p in json.loads((REPO / ".claude-plugin/marketplace.json").read_text())["plugins"]
                  if p["name"] == "stack-deep-qa"][0]["version"]
        self.assertEqual({plugin, market, report.TOOL_VERSION}, {"0.2.0"})

    def test_readme_names_the_ip_literal_redirect(self):                        # Review Focus 1
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        for needle in ("IP-literal redirect", "Trivy is held at 0.69.3", "DEEP_QA_TOOLS_DIR", "AGPL-3.0"):
            self.assertIn(needle, text)

    def test_env_example_documents_the_tools_dir(self):
        self.assertRegex((REPO / ".env.example").read_text(encoding="utf-8"), r"(?m)^#.*\bDEEP_QA_TOOLS_DIR\b")

    def test_every_pinned_tool_is_an_upstream_source(self):
        for name, entry in provision.load_lock()["tools"].items():
            up = entry["upstream"]
            if up is None:
                continue
            block = '[[upstream.source]]\nkind = "%s"\nid = "%s"\npinned = "%s"' % (up["kind"], up["id"], up["pinned"])
            self.assertIn(block, TOML, name)
        self.assertNotIn("aquasecurity/trivy", TOML)
        self.assertRegex(TOML, r"(?m)^reviewed = 2026-12-\d\d$")

    def test_every_npm_package_of_web_node_is_its_own_source(self):             # Ruling M21
        entry = provision.load_lock()["tools"]["web-node"]
        for package, version in entry["packages"].items():
            block = '[[upstream.source]]\nkind = "npm"\nid = "%s"\npinned = "%s"' % (package, version)
            self.assertIn(block, TOML, package)

    def test_every_tool_is_in_the_readme_with_its_licence(self):
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        for name, entry in provision.load_lock()["tools"].items():
            self.assertIn("`%s`" % name, text, name)
            self.assertIn(entry["license"], text, name)

    def test_the_licence_of_every_tool_is_spelled_as_the_lock_spells_it(self):
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^\|\s*`trufflehog`.*AGPL-3\.0")
        self.assertRegex(text, r"(?m)^\|\s*`opengrep`.*LGPL-2\.1")
