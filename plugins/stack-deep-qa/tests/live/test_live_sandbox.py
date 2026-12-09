"""LEDGER:145, 160 and the HOME check of plan 3 task 2: the sandbox on the demo Compose file, mail through a real Mailpit."""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402


class SandboxLive(unittest.TestCase):
    def test_sandbox_live(self):
        # plan 3 task 2: Compose runs without HOME, USER, LOGNAME and the proxy variables, and `up` and `down` still work
        with mock.patch.dict(os.environ, {"HOME": os.environ.get("HOME", "/nonexistent"), "USER": "someone", "LOGNAME": "someone",
                                          "HTTPS_PROXY": "http://proxy.example.test:3128"}):
            composed = sandbox._compose_env()
        for name in ("HOME", "USER", "LOGNAME", "HTTPS_PROXY"):
            self.assertNotIn(name, composed)
        self.assertIn("PATH", composed)
        live = harness.session(self)
        project = sandbox.project_name(live.run_id)
        info = live.env_json()
        self.assertEqual(sorted(info["services"]), ["headers", "mail", "redirect", "shop", "xss"])
        self.assertEqual(info["project"], project)
        # the loopback ports answer, and the app is Juice Shop
        status, body = live.fetch(live.url("shop", 3000) + "/rest/admin/application-version")
        self.assertEqual(status, 200, body[:200])
        # LEDGER:160: `docker compose -p NAME` without -f for ps, port, exec and down
        code, out, err = provision.run_command(["docker", "compose", "-p", project, "ps", "--format", "json"])
        self.assertEqual(code, 0, err)
        code, out, err = provision.run_command(["docker", "compose", "-p", project, "port", "shop", "3000"])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip().startswith(harness.LOOPBACK + ":"), out)
        # seed, reset: the seed replays on the same ports
        before = info["services"]["shop"]["3000"]
        done = live.sandbox("seed", "--run", live.run_id, "--service", "mail", "--", "/mailpit", "version")
        self.assertEqual(done.returncode, 0, done.stderr)
        done = live.sandbox("reset", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        live.wait_http(live.url("shop", 3000))
        self.assertEqual(live.env_json()["services"]["shop"]["3000"], before)
        # LEDGER:145: mail through Mailpit's discovery in `docker compose ps`, sent through Mailpit's own API
        mail = live.url("mail", 8025)
        message = json.dumps({"From": {"Email": "shop@example.test"}, "To": [{"Email": "jane.doe@example.test"}],
                              "Subject": "Confirm your address",
                              "Text": "Open https://shop.example.test/confirm?id=42 and enter 483920"}).encode()
        status, body = live.fetch(mail + "/api/v1/send", data=message, headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200, body[:300])
        done = live.sandbox("mail", "--run", live.run_id, "--to", "jane.doe@example.test")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("subject: Confirm your address", done.stdout)
        self.assertIn("link: https://shop.example.test/confirm?id=42", done.stdout)
        self.assertIn("code: 483920", done.stdout)
        done = live.sandbox("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        mine = [r for r in json.loads(done.stdout) if r["run"] == live.run_id]
        self.assertTrue(mine and all(r["state"] == "running" for r in mine), done.stdout)
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})


if __name__ == "__main__":
    unittest.main()
