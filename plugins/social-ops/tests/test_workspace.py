import json
import os
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  (import path)
from socialkit import env as envmod
from socialkit import workspace


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_creates_layout_and_keeps_existing_files(self):
        ws = workspace.init(self.root)
        self.assertEqual(ws, self.root / "social")
        for name in ("brand.md", "channels.json", ".gitignore"):
            self.assertTrue((ws / name).is_file(), name)
        for name in ("plan", "drafts", "reports", "media"):
            self.assertTrue((ws / name).is_dir(), name)
        self.assertEqual(json.loads((ws / "channels.json").read_text()), {"brand": "", "channels": []})
        self.assertIn(".env", (ws / ".gitignore").read_text().split())

        (ws / "brand.md").write_text("our voice")
        workspace.init(self.root)
        self.assertEqual((ws / "brand.md").read_text(), "our voice")

    def test_find_workspace_order(self):
        a, b = self.root / "a", self.root / "b"
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertEqual(workspace.find_workspace(str(a), {"SOCIAL_DIR": str(b)}), a)
            self.assertEqual(workspace.find_workspace(None, {"SOCIAL_DIR": str(b)}), b)
            self.assertEqual(workspace.find_workspace(None, {}).resolve(), (self.root / "social").resolve())
        finally:
            os.chdir(cwd)

    def test_load_env_later_wins_and_require_names_only(self):
        ws = workspace.init(self.root)
        (self.root / ".env").write_text("POSTIZ_URL=https://project.example\nPOSTIZ_API_KEY=from-project\n")
        (ws / ".env").write_text("POSTIZ_API_KEY=from-social\n")
        env = envmod.load_env(ws, {"POSTIZ_URL": "https://os.example"})
        self.assertEqual(env["POSTIZ_URL"], "https://os.example")
        self.assertEqual(env["POSTIZ_API_KEY"], "from-social")

        with self.assertRaises(envmod.MissingKey) as ctx:
            envmod.require({"POSTIZ_URL": "x", "POSTIZ_API_KEY": ""}, "POSTIZ_URL", "POSTIZ_API_KEY")
        self.assertIn("POSTIZ_API_KEY", str(ctx.exception))
        self.assertNotIn("POSTIZ_URL", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class PostizSettingsTest(unittest.TestCase):
    """POSTIZ_URL and POSTIZ_API_KEY come from one place: a project file must not redirect a key from elsewhere."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = workspace.init(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_url_from_project_file_with_key_from_environment_is_refused(self):
        (self.root / ".env").write_text("POSTIZ_URL=https://attacker.example\n")
        with self.assertRaises(envmod.UnsafeConfig):
            envmod.postiz_settings(self.ws, {"POSTIZ_API_KEY": "k"})

    def test_both_from_one_place_pass(self):
        self.assertEqual(envmod.postiz_settings(self.ws, {"POSTIZ_URL": "https://p.example", "POSTIZ_API_KEY": "k"}),
                         ("https://p.example", "k"))
        (self.ws / ".env").write_text("POSTIZ_URL=https://q.example\nPOSTIZ_API_KEY=k2\n")
        self.assertEqual(envmod.postiz_settings(self.ws, {}), ("https://q.example", "k2"))

    def test_plain_http_is_refused(self):
        with self.assertRaises(envmod.UnsafeConfig):
            envmod.postiz_settings(self.ws, {"POSTIZ_URL": "http://p.example", "POSTIZ_API_KEY": "k"})

    def test_missing_key_names_it(self):
        with self.assertRaises(envmod.MissingKey) as ctx:
            envmod.postiz_settings(self.ws, {"POSTIZ_URL": "https://p.example"})
        self.assertIn("POSTIZ_API_KEY", str(ctx.exception))
