from __future__ import annotations

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import tools
from tools import CLASS_RANK, SHELLS, TOOL_MIN_CLASS, class_covers, required_class, tool_of

BRIEF_TABLE = {
    "zap-baseline.py": "observe",
    **{t: "active-scan" for t in (
        "zap.sh", "zap", "zap-full-scan.py", "zap-api-scan.py", "nuclei", "schemathesis", "st", "cats",
        "nikto", "wapiti", "ffuf", "gobuster", "feroxbuster", "nmap", "masscan", "garak")},
    **{t: "exploit" for t in (
        "sqlmap", "dalfox", "sstimap", "sstimap.py", "commix", "commix.py", "ssrfmap", "ssrfmap.py",
        "strix", "shannon")},
    "k6": "load",
}


class Tools(unittest.TestCase):
    def test_the_table_is_exactly_the_decided_rows(self):
        self.assertEqual(TOOL_MIN_CLASS, BRIEF_TABLE)
        self.assertEqual(CLASS_RANK, {"observe": 0, "mutate": 1, "active-scan": 2, "exploit": 3})
        self.assertEqual(SHELLS, frozenset(("bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh",
                                            "powershell", "cmd")))
        for alias in ("zaproxy", "zap-stable", "zap-weekly", "zap-bare"):
            self.assertNotIn(alias, TOOL_MIN_CLASS)
            self.assertEqual(tools.ZAP_IMAGE_ALIASES[alias], "zap.sh")

    def test_tool_of_sees_through_wrappers(self):
        cases = {("env", "A=1", "timeout", "60", "nuclei", "-u", "x"): "nuclei",
                 ("sudo", "-u", "qa", "sqlmap", "-u", "x"): "sqlmap",
                 ("uvx", "schemathesis==4.1.0", "run"): "schemathesis",
                 ("python3", "-m", "schemathesis", "run"): "schemathesis",
                 ("docker", "run", "--rm", "--network", "qa-net", "ghcr.io/zaproxy/zaproxy:stable", "zap-baseline.py", "-t", "x"): "zap-baseline.py",
                 ("docker", "run", "--rm", "projectdiscovery/nuclei:v3", "-u", "x"): "nuclei",
                 ("npx", "-y", "playwright", "test"): "playwright",
                 ("bash", "-c", "nuclei -u x"): "bash"}
        for argv, tool in cases.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_more_wrappers(self):
        cases = {
            ("A=1", "B=two words", "nuclei"): "nuclei",
            ("env", "-u", "HOME", "-C", "work", "nmap", "x"): "nmap",
            ("env", "-i", "--", "nmap"): "nmap",
            ("env", "-S", "nuclei -u x"): "nuclei",
            ("sudo", "-n", "-g", "qa", "-h", "box", "ffuf"): "ffuf",
            ("sudo", "--user=qa", "ffuf"): "ffuf",
            ("sudo", "--user", "qa", "ffuf"): "ffuf",
            ("doas", "-u", "qa", "nikto"): "nikto",
            ("nice", "-n", "10", "nuclei"): "nuclei",
            ("nice", "-10", "nuclei"): "nuclei",
            ("nohup", "nuclei"): "nuclei",
            ("timeout", "-k", "5", "-s", "KILL", "60", "nuclei"): "nuclei",
            ("timeout", "--signal=KILL", "60", "nuclei"): "nuclei",
            ("timeout", "--foreground", "1m", "nuclei"): "nuclei",
            ("time", "-p", "sqlmap"): "sqlmap",
            ("stdbuf", "-oL", "-e", "0", "nuclei"): "nuclei",
            ("ionice", "-c", "3", "nmap"): "nmap",
            ("exec", "-a", "x", "nuclei"): "nuclei",
            ("command", "nuclei"): "nuclei",
            ("command", "-v", "nuclei"): "command",
            ("nice", "env", "A=1", "sudo", "timeout", "9", "nohup", "./bin/nuclei"): "nuclei",
            ("bunx", "--bun", "nuclei@1.2.3"): "nuclei",
            ("npx", "--package", "foo", "sqlmap"): "sqlmap",
            ("npx", "-y", "@scope/dalfox@2"): "dalfox",
            ("npx", "-c", "nuclei -u x"): "npx",
            ("pnpm", "dlx", "sqlmap"): "sqlmap",
            ("pnpm", "install"): "pnpm",
            ("yarn", "dlx", "ffuf"): "ffuf",
            ("pipx", "run", "--spec", "schemathesis==4", "st", "run"): "st",
            ("uvx", "--from", "schemathesis", "st"): "st",
            ("uv", "tool", "run", "nikto==1"): "nikto",
            ("python3", "-B", "-W", "ignore", "-m", "schemathesis.cli", "run"): "schemathesis",
            ("python3.11", "./bin/zap-baseline.py", "-t", "x"): "zap-baseline.py",
            ("python3", "-c", "print(1)"): "python3",
            ("python3",): "python3",
            ("./bin/NUCLEI.exe", "-u", "x"): "nuclei",
            ("sudo",): "sudo",
            ("timeout",): "timeout",
        }
        for argv, tool in cases.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_tool_of_has_nothing_for_an_empty_command(self):
        self.assertIsNone(tool_of([]))
        self.assertIsNone(tool_of(["A=1"]))

    def test_docker_forms(self):
        cases = {
            ("docker", "run", "-e", "A=1", "-v", "vol:work", "--name", "x", "img", "sqlmap"): "sqlmap",
            ("podman", "create", "--rm", "img", "nuclei"): "nuclei",
            ("docker", "container", "run", "--rm", "projectdiscovery/nuclei:v3"): "nuclei",
            ("docker", "-H", "tcp://scan.example.test", "run", "projectdiscovery/nuclei"): "nuclei",
            ("docker", "run", "--entrypoint", "sqlmap", "img", "-u", "x"): "sqlmap",
            ("docker", "run", "--entrypoint=sqlmap", "img", "-u", "x"): "sqlmap",
            ("docker", "run", "--env=A=1", "-it", "registry.example.test/team/nuclei:v3@sha256:" + "0" * 64): "nuclei",
            ("docker", "run", "img", "timeout", "5", "nuclei", "-u", "x"): "nuclei",
            ("docker", "run", "--rm", "zaproxy/zap-stable", "zap.sh", "-daemon"): "zap.sh",
            ("docker", "run", "--rm", "zaproxy/zap-weekly"): "zap.sh",
            ("docker", "run", "--rm", "zaproxy/zap-bare"): "zap.sh",
            ("docker", "run", "--rm", "alpine", "sh", "-c", "x"): "alpine",
            ("docker", "run", "--rm"): "docker",
            ("docker", "ps"): "docker",
            ("docker",): "docker",
        }
        for argv, tool in cases.items():
            self.assertEqual(tool_of(list(argv)), tool, argv)

    def test_required_class_table(self):
        self.assertEqual([required_class([t]) for t in ["zap-baseline.py", "nuclei", "sqlmap", "k6", "playwright"]],
                         ["observe", "active-scan", "exploit", "load", None])
        self.assertEqual(required_class(["docker", "run", "ghcr.io/zaproxy/zaproxy:stable"]), "active-scan")
        for tool, cls in BRIEF_TABLE.items():
            self.assertEqual(required_class(["env", "A=1", tool]), cls, tool)
        self.assertIsNone(required_class([]))

    def test_class_covers(self):
        self.assertTrue(class_covers("exploit", "active-scan")); self.assertFalse(class_covers("observe", "active-scan"))
        self.assertTrue(class_covers("load", "load")); self.assertFalse(class_covers("exploit", "load"))
        self.assertFalse(class_covers("load", "observe"))
        self.assertTrue(class_covers("mutate", "observe"))
        self.assertTrue(class_covers("active-scan", "active-scan"))
        self.assertFalse(class_covers("active-scan", "exploit"))
        self.assertFalse(class_covers("bogus", "observe"))
        self.assertFalse(class_covers("exploit", "bogus"))


if __name__ == "__main__":
    unittest.main()
