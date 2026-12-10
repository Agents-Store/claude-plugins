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


# runs inside a `python-slim` client container on the run's scan network: what a name resolves to there, or why it does not
DNS_CLIENT = (
    "import socket, sys, time\n"
    "for name in sys.argv[1:]:\n"
    "    start = time.monotonic()\n"
    "    try:\n"
    "        found = sorted({a[4][0] for a in socket.getaddrinfo(name, None)})\n"
    "        print(name + ' | resolved | ' + ','.join(found) + ' | %.1f' % (time.monotonic() - start))\n"
    "    except OSError as exc:\n"
    "        print(name + ' | failed | ' + type(exc).__name__ + ' | %.1f' % (time.monotonic() - start))\n")


class SandboxLive(unittest.TestCase):
    def resolve_from(self, live, network, names):
        """`{name: (outcome, detail, seconds)}` for the names looked up from a labelled, capped `python-slim` client on `network`."""
        lock = provision.load_lock()
        folder = live.root / "dns"
        folder.mkdir(mode=0o755, exist_ok=True)
        (folder / "dns.py").write_text(DNS_CLIENT, encoding="utf-8")
        os.chmod(str(folder / "dns.py"), 0o644)
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64",
                "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id), "-v", "%s:/c:ro" % folder.resolve(),
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", lock), "/c/dns.py", *names]
        code, out, err = provision.run_command(argv, timeout=180.0)
        self.assertEqual(code, 0, err[-500:])
        rows = {}
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(" | ")]
            if len(parts) == 4:
                rows[parts[0]] = (parts[1], parts[2], float(parts[3]))
        return rows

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
        # C4 (security lead 3): from the run's internal scan network an external name does not resolve (the embedded resolver does not
        # forward there, so a name cannot leave as a one-way channel past the proxy), and the forwarder and a service resolve by name
        self.assertTrue(info["forwarder"])
        scan = sandbox._scan_network(live.run_id)
        external = "example.com"                    # an IANA name that resolves on an ordinary network (a lookup of it never leaves a bridge here)
        answers = self.resolve_from(live, scan, [external, info["forwarder"], "shop"])
        for name, answer in sorted(answers.items()):
            print("scan network lookup of %-26s %s" % (name, answer))
        self.assertEqual(answers[external][0], "failed", answers)
        self.assertLess(answers[external][2], 10.0, "the lookup hung instead of failing: %s" % (answers[external],))
        self.assertEqual(answers[info["forwarder"]][0], "resolved", answers)
        self.assertEqual(answers["shop"][0], "resolved", answers)
        done = live.sandbox("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        mine = [r for r in json.loads(done.stdout) if r["run"] == live.run_id]
        self.assertTrue(mine and all(r["state"] == "running" for r in mine), done.stdout)
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})


if __name__ == "__main__":
    unittest.main()
