"""`remote.py`: the plugin's commands on a leased Docker host. No ssh process starts here: a fake seam runs the remote command line in a local shell whose home folder is a temp "remote" root."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import lease
import ledger
import remote
import secrets_scrub
import state
from cmdkit import Stop

LEASE = "lease-1a2b3c4d"
KEY = "id_demo"
GIT_ENV = {"GIT_AUTHOR_NAME": "Demo", "GIT_AUTHOR_EMAIL": "demo@example.test", "GIT_COMMITTER_NAME": "Demo", "GIT_COMMITTER_EMAIL": "demo@example.test",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
SCOPE = """version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan, exploit]
"""


def git(folder, *args):
    env = dict(os.environ)
    env.update(GIT_ENV)
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *args], cwd=str(folder), env=env, capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError("git %s failed: %s" % (args, done.stderr))
    return done.stdout.strip()


def commit_all(folder, message="demo"):
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", message)
    return git(folder, "rev-parse", "HEAD")


def fragments(*parts):
    """A value built at run time, so that no file of the tests holds a whole credential shape."""
    return "".join(parts)


def production_values():
    return {"stripe": fragments("sk_", "live_", "A1b2C3d4E5f6G7h8I9j0K1l2"),
            "telegram": fragments("123456789", ":", "AAH", "x1y2z3" * 6),
            "github": fragments("ghp", "_", "a1B2c3D4e5" * 4)}


@unittest.skipIf(shutil.which("git") is None or shutil.which("tar") is None or shutil.which("sh") is None, "git, tar and sh are needed")
class RemoteBase(unittest.TestCase):
    plugin_repo = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        folder = Path(cls._tmp.name) / "plugin"
        for sub in ("skills/qa-guard", "skills/deep-qa/scripts"):
            shutil.copytree(str(PLUGIN / sub), str(folder / sub), ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "evals"))
        (folder / "README.md").write_text("demo plugin\n")
        git(folder, "init", "-q")
        cls.plugin_sha = commit_all(folder)
        cls.plugin_repo = folder

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.root = make_project(self, {".gitignore": "ignored.log\n", "app.py": "print('demo')\n", "docs/readme.txt": "hello\n"})
        git(self.root, "init", "-q")
        self.project_sha = commit_all(self.root)
        self.remote_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.remote_tmp.cleanup)
        self.home = Path(self.remote_tmp.name)
        self.run_id = state.new_run(self.root, "quick")
        self.environ = {"DEEP_QA_SSH_KEY": str(self.root / KEY), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.spawns = []
        self.pushes = []
        self.spawn_hook = None
        self.rec = {"id": LEASE, "provider": "scaleway", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                    "name": "deepqa-%s-abcd" % self.run_id, "ip": "203.0.113.9", "ssh_user": "ubuntu", "purpose": "docker-host", "engine": "ssh", "surface": "security",
                    "created_at": "2026-12-18T10:00:00Z", "deadline_at": lease.iso(time.time() + 3600), "deleted_at": None, "prepared_at": "2026-12-18T10:20:00Z"}
        lease.save_record(self.root, self.rec)
        for patcher in (mock.patch.object(remote, "SPAWN", self.spawn), mock.patch.object(lease, "PUSH", self.push), mock.patch.object(remote, "PLUGIN_ROOT", self.plugin_repo)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.base = self.home / "deep-qa-run" / LEASE

    # ---- the fake remote machine: a local shell whose home folder is `self.home`

    def remote_env(self):
        return {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}

    def spawn(self, argv, **kwargs):
        self.spawns.append(list(argv))
        assert argv[0] == "ssh" and argv[-2] != "--", argv
        command = argv[-1]
        if self.spawn_hook is not None:
            replaced = self.spawn_hook(command)
            if replaced is not None:
                command = replaced
        return subprocess.Popen(["/bin/sh", "-c", command], cwd=str(self.home), env=self.remote_env(), stdin=kwargs.get("stdin"), stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))

    def push(self, tar_argv, ssh_argv, timeout, env):
        self.pushes.append((list(tar_argv), list(ssh_argv)))
        self.spawns.append(list(ssh_argv))
        producer = subprocess.Popen(list(tar_argv), stdout=subprocess.PIPE)
        try:
            done = subprocess.run(["/bin/sh", "-c", ssh_argv[-1]], stdin=producer.stdout, cwd=str(self.home), env=self.remote_env(), capture_output=True)
        finally:
            producer.stdout.close()
            producer.wait()
        return (done.returncode, done.stderr.decode()[-200:]) if done.returncode else (0, "")

    # ---- the commands

    def remote(self, *args, env=None):
        merged = dict(self.environ)
        merged.update(env or {})
        merged.update(GIT_ENV)
        return run_main(remote, "--root", str(self.root), *args, cwd=self.root, env=merged)

    def push_ok(self, *extra):
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), *extra)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def exec_(self, *command, with_secrets=False, env=None):
        flags = ("--with-secrets",) if with_secrets else ()
        return self.remote("exec", "--lease", LEASE, *flags, "--", *command, env=env)

    def tree(self, folder):
        return sorted(str(p.relative_to(folder)) for p in Path(folder).rglob("*"))

    def set_lease(self, **changes):
        self.rec.update(changes)
        lease.save_record(self.root, self.rec)


class Push(RemoteBase):
    def test_push_sends_only_tracked_files_and_records_both_commits(self):
        (self.root / "ignored.log").write_text("local noise\n")
        (self.root / "app.py").write_text("print('edited, not committed')\n")            # a tracked file that differs from HEAD: the commit is what is sent
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)                              # untracked and not counted: the state folder never travels with the project
        (self.root / ".deep-qa/approvals/secret-note").write_text("never leaves\n")
        shown = self.push_ok()
        self.assertEqual(set(shown), {"lease", "project_sha", "plugin_sha", "bytes"})
        self.assertEqual((shown["lease"], shown["project_sha"], shown["plugin_sha"]), (LEASE, self.project_sha, self.plugin_sha))
        self.assertGreater(shown["bytes"], 0)
        project = self.base / "project"
        self.assertEqual(self.tree(project), [".gitignore", "app.py", "docs", "docs/readme.txt"])
        self.assertEqual((project / "app.py").read_text(), "print('demo')\n")
        self.assertTrue((self.base / "plugin/skills/qa-guard/scripts/qa_guard.py").is_file())
        self.assertTrue((self.base / "plugin/README.md").is_file())
        self.assertFalse((self.base / "secrets.env").exists())
        plan = json.loads((self.root / ".deep-qa/runs" / self.run_id / "plan.json").read_text())
        self.assertEqual((plan["lease"], plan["engine"]), (LEASE, "ssh"))                 # the run records its lease and engine
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual([n["detail"]["remote"] for n in notes], ["push"])
        self.assertEqual((notes[0]["detail"]["project_sha"], notes[0]["detail"]["plugin_sha"]), (self.project_sha, self.plugin_sha))

    def test_push_refuses_untracked_files_and_sends_nothing(self):
        (self.root / "notes.txt").write_text("not committed\n")
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("notes.txt", done.stderr)
        self.assertEqual((self.pushes, self.spawns), ([], []))
        self.assertFalse((self.base).exists())

    def test_push_refuses_a_project_that_is_not_a_git_work_tree(self):
        plain = make_project(self, {"a.txt": "x\n"})
        done = self.remote("push", "--lease", LEASE, "--project", str(plain))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.pushes, [])

    def test_a_second_push_replaces_the_files_and_keeps_the_runs_made_on_the_machine(self):
        self.push_ok()
        runs = self.base / "project/.deep-qa/runs/20261218-101500-abcd"
        runs.mkdir(parents=True)
        (runs / "ledger.jsonl").write_text("held\n")
        (self.base / "project/stale.txt").write_text("old\n")
        (self.root / "app.py").write_text("print('v2')\n")
        commit_all(self.root)
        self.push_ok()
        self.assertEqual((self.base / "project/app.py").read_text(), "print('v2')\n")
        self.assertFalse((self.base / "project/stale.txt").exists())
        self.assertEqual((runs / "ledger.jsonl").read_text(), "held\n")

    def test_push_state_sends_exactly_the_scope_at_mode_0600(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        for name in ("approvals/a.json", "cache/c.json", "leases/l.known_hosts", "runs/ignored-run.txt", "leases.json.bak"):
            target = self.root / ".deep-qa" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("local only\n")
        shown = self.push_ok("--state")
        self.assertEqual(shown["state"], ["scope.yml"])
        folder = self.base / "project/.deep-qa"
        self.assertEqual(self.tree(folder), ["scope.yml"])
        self.assertEqual(stat.S_IMODE(os.stat(str(folder / "scope.yml")).st_mode), 0o600)
        self.assertEqual((folder / "scope.yml").read_text(), SCOPE)

    def test_push_state_without_a_scope_is_refused_before_anything_is_sent(self):
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--state")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.pushes, [])

    def test_a_push_without_the_confirmed_scope_makes_the_remote_guard_refuse_anything_above_observe(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        self.push_ok("--state")
        made = self.exec_(sys.executable, "{PLUGIN}/skills/deep-qa/scripts/state.py", "new-run", "--mode", "quick", "--lease", LEASE)
        self.assertEqual(made.returncode, 0, made.stderr)
        remote_run = json.loads(made.stdout)["run_id"]
        guard = "{PLUGIN}/skills/qa-guard/scripts/qa_guard.py"
        observe = self.exec_(sys.executable, guard, "--root", ".", "check", "--target", "localhost", "--class", "observe", "--run", remote_run)
        scan = self.exec_(sys.executable, guard, "--root", ".", "check", "--target", "localhost", "--class", "active-scan", "--run", remote_run)
        self.assertEqual(observe.returncode, 0, observe.stdout + observe.stderr)
        self.assertNotEqual(scan.returncode, 0, scan.stdout + scan.stderr)               # no confirmation was made on the machine: the guard asks, and nothing runs
        self.assertIn("scope-unconfirmed", scan.stdout + scan.stderr)


class Secrets(RemoteBase):
    VALUE = "demo token with 'quotes', $dollar and `ticks`\nsecond line"

    def everything_local(self):
        """All the bytes this project's state holds, the ledger included."""
        chunks = []
        for path in sorted((self.root / ".deep-qa").rglob("*")):
            if path.is_file():
                chunks.append(path.read_bytes())
        return b"".join(chunks)

    def test_secrets_without_yes_print_the_names_and_send_nothing(self):
        done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN,DEMO_OTHER", env={"DEMO_TOKEN": self.VALUE, "DEMO_OTHER": "plain-value"})
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(json.loads(done.stdout)["would_send"], ["DEMO_TOKEN", "DEMO_OTHER"])
        self.assertNotIn("plain-value", done.stdout + done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_secrets_never_reach_argv_logs_or_the_ledger(self):
        done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", "--yes", env={"DEMO_TOKEN": self.VALUE})
        self.assertEqual(done.returncode, 0, done.stderr)
        target = self.base / "secrets.env"
        self.assertEqual(stat.S_IMODE(os.stat(str(target)).st_mode), 0o600)
        self.assertEqual(self.tree(self.base), ["secrets.env"])                              # no `.new` file is left behind
        for needle in ("quotes", "dollar", "second line"):
            for argv in self.spawns:
                self.assertFalse([w for w in argv if needle in w], argv)                    # a value is never an argument
            self.assertNotIn(needle, done.stdout + done.stderr)
            self.assertNotIn(needle.encode(), self.everything_local())                      # nor in the ledger or any file of the state folder
        loaded = subprocess.run(["/bin/sh", "-c", '. "$0" && printf %s "$DEMO_TOKEN"', str(target)], capture_output=True, text=True)
        self.assertEqual(loaded.stdout, self.VALUE)                                         # the file is shell-safe: sourcing it gives back the exact value
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "secrets", "lease": LEASE, "names": ["DEMO_TOKEN"]})

    def test_secrets_reach_a_command_only_when_it_asks_for_them(self):
        self.push_ok()
        self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", "--yes", env={"DEMO_TOKEN": "abc"})
        script = 'printf "%s" "${DEMO_TOKEN:-unset}"'
        self.assertEqual(self.exec_("sh", "-c", script).stdout.strip(), "unset")
        self.assertEqual(self.exec_("sh", "-c", script, with_secrets=True).stdout.strip(), "abc")

    def test_secrets_refuse_a_production_shaped_value(self):
        for label, value in production_values().items():
            self.assertTrue(secrets_scrub.production_shaped(value), label)
            done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", "--yes", env={"DEMO_TOKEN": value})
            self.assertEqual(done.returncode, 2, (label, done.stderr))
            self.assertIn("DEMO_TOKEN", done.stderr)
            self.assertNotIn(value, done.stdout + done.stderr)                              # the refusal names the variable, never the value
            self.assertIn("live credential", done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))
        self.assertFalse((self.base / "secrets.env").exists())

    def test_secrets_refuse_the_plugins_own_credentials_and_unset_or_malformed_names(self):
        cases = (("SCW_SECRET_KEY", {"SCW_SECRET_KEY": "x"}), (lease.SSH_KEY_VAR, {lease.SSH_KEY_VAR: "x"}), ("NOT_SET", {}), ("bad name", {"bad name": "x"}), ("A,A", {"A": "x"}), ("", {}))
        for names, env in cases:
            done = self.remote("secrets", "--lease", LEASE, "--names", names, "--yes", env=env)
            self.assertEqual(done.returncode, 2, (names, done.stderr))
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_a_placeholder_that_only_looks_like_a_key_is_not_production_shaped(self):
        self.assertFalse(secrets_scrub.production_shaped(fragments("sk_", "live_", "x" * 24)))
        self.assertFalse(secrets_scrub.production_shaped(fragments("sk_", "test_", "A1b2C3d4E5f6G7h8I9j0K1l2")))
        self.assertFalse(secrets_scrub.production_shaped("a plain password"))


class Exec(RemoteBase):
    def setUp(self):
        super().setUp()
        self.push_ok()

    def test_exec_cleans_every_output_line_and_passes_the_exit_code(self):
        script = r"printf 'a\033]52;c;AAAA\007b\n'; printf 'x\033[2Jy\033]8;;https://evil.example/\033\\link\033]8;;\033\\\n'; printf 'err\033[6n\n' >&2; printf 'bell\007\n'; exit 7"
        done = self.exec_("sh", "-c", script)
        self.assertEqual(done.returncode, 7, done.stderr)
        for text in (done.stdout, done.stderr):
            self.assertNotRegex(text, "[\x00-\x08\x0b-\x1f\x7f-\x9f]", repr(text))
        self.assertIn("<OSC52", done.stdout)
        self.assertIn("<ESC>", done.stdout)
        self.assertIn("<BEL>", done.stdout)
        self.assertIn("<OSC8 host=evil.example>", done.stdout)
        self.assertIn("err", done.stderr)
        self.assertEqual(self.exec_("true").returncode, 0)
        self.assertEqual(self.exec_("sh", "-c", "exit 0").returncode, 0)
        self.assertEqual(self.exec_("sh", "-c", "exit 255").returncode, 255)

    def test_exec_quotes_every_word_and_never_gives_the_remote_shell_a_raw_string(self):
        nasty = ["a b", "x; touch pwned", "$(touch pwned2)", "`touch pwned3`", "it's", 'say "hi"', "*", "a\nb", "&& echo no", ""]
        done = self.exec_("printf", "<%s>", *nasty)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "".join("<%s>" % w for w in nasty).replace("\n", "\n") + "\n")
        self.assertEqual([p for p in self.home.rglob("pwned*")], [])
        command = self.spawns[-1][-1]
        for word in nasty[1:4]:
            self.assertNotIn(word, command.replace("'%s'" % word, ""))                      # each hostile word appears only inside its own quotes

    def test_exec_puts_the_plugin_path_in_before_quoting_and_sets_the_variable(self):
        home = str(self.home)
        expected = "%s/deep-qa-run/%s/plugin" % (home, LEASE)
        done = self.exec_("printf", "%s|", "{PLUGIN}", "{PLUGIN}/skills/x y", "pre{PLUGIN}post")
        self.assertEqual(done.stdout.strip(), "%s|%s/skills/x y|pre%spost|" % (expected, expected, expected))
        shown = self.exec_("sh", "-c", 'printf %s "$DEEP_QA_PLUGIN"')
        self.assertEqual(shown.stdout.strip(), expected)

    def test_exec_runs_in_the_remote_project_with_stdin_closed(self):
        self.push_ok()
        self.assertEqual(self.exec_("pwd").stdout.strip(), str(self.base / "project"))
        self.assertEqual(self.exec_("cat").returncode, 0)                                    # standard input is closed, so `cat` ends at once instead of waiting
        self.assertEqual(self.exec_("sh", "-c", "test -f app.py").returncode, 0)
        self.assertEqual(self.spawns[-1][-1].count("exec "), 1)

    def test_exec_needs_a_command(self):
        done = self.remote("exec", "--lease", LEASE, "--")
        self.assertEqual(done.returncode, 2, done.stderr)

    def test_exec_without_a_project_folder_or_secrets_file_fails_with_its_own_codes(self):
        self.assertEqual(self.exec_("true", with_secrets=True).returncode, 98)
        shutil.rmtree(str(self.base / "project"))
        self.assertEqual(self.exec_("true").returncode, 97)

    def test_exec_hides_the_value_of_a_role_secret_the_scope_names(self):
        state.init_state(self.root)
        value = "demo-role-secret-value-1234"
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n")
        done = self.exec_("sh", "-c", "echo token is %s; echo again %s >&2" % (value, value), env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": value})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(value, done.stdout + done.stderr)
        self.assertIn("token is", done.stdout)

    def test_exec_logs_the_command_name_and_the_exit_code_only(self):
        self.exec_("sh", "-c", "echo hidden-argument-text; exit 3")
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "exec", "lease": LEASE, "command": "sh", "words": 3, "secrets": False, "exit": 3})


class Lease(RemoteBase):
    COMMANDS = (("push", "--project"), ("secrets", "--names"), ("exec", None), ("pull", "--run"), ("status", None))

    def argv(self, name, lease_id):
        extra = {"push": ["--project", str(self.root)], "secrets": ["--names", "DEMO_TOKEN", "--yes"], "exec": ["--", "true"], "pull": ["--run", self.run_id], "status": []}[name]
        return [name, "--lease", lease_id, *extra]

    def assertRefused(self, code, **changes):
        if changes:
            self.set_lease(**changes)
        for name, _ in self.COMMANDS:
            done = self.remote(*self.argv(name, LEASE), env={"DEMO_TOKEN": "demo"})
            self.assertEqual(done.returncode, code, (name, done.stdout, done.stderr))
        self.assertEqual((self.spawns, self.pushes), ([], []), "nothing is started for a lease that is refused")

    def test_every_subcommand_refuses_an_unknown_deleted_or_expired_lease(self):
        for name, _ in self.COMMANDS:
            done = self.remote(*self.argv(name, "lease-unknown"), env={"DEMO_TOKEN": "demo"})
            self.assertEqual(done.returncode, 2, (name, done.stderr))
            self.assertIn("no such lease", done.stderr)
            self.assertEqual(self.remote(*self.argv(name, "Bad Id!"), env={"DEMO_TOKEN": "demo"}).returncode, 2, name)
        self.assertEqual((self.spawns, self.pushes), ([], []))
        self.assertRefused(4, deleted_at="2026-12-18T10:30:00Z")
        self.set_lease(deleted_at=None)
        self.assertRefused(4, deadline_at=lease.iso(time.time() - 60))
        self.assertRefused(4, deadline_at=None)

    def test_a_lease_that_is_not_a_docker_host_is_refused(self):
        self.set_lease(purpose=None)
        self.rec.pop("purpose")
        lease.save_record(self.root, self.rec)
        self.assertRefused(2)

    def test_a_deadline_is_judged_by_the_leases_own_clock(self):
        with mock.patch.object(lease, "CLOCK", lambda: time.time() + 7200):
            done = self.remote("status", "--lease", LEASE)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("deadline", done.stderr)


class SshLine(RemoteBase):
    def test_every_ssh_call_is_the_lease_command_line_and_opens_no_port(self):
        self.push_ok()
        self.exec_("true")
        self.remote("status", "--lease", LEASE)
        self.assertGreaterEqual(len(self.spawns), 5)
        built = lease.ssh_argv(self.rec, self.environ, "x", self.root)
        for argv in self.spawns:
            self.assertEqual(argv[:-1], built[:-1], argv)                                   # exactly what `lease.ssh_argv` builds, only the remote command differs
            options = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
            for setting in ("ClearAllForwardings=yes", "ControlMaster=no", "BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none"):
                self.assertIn(setting, options)
            self.assertNotIn("-L", argv)
            self.assertNotIn("-R", argv)
        self.assertNotIn("DOCKER_HOST", "".join(self.spawns[-1]))

    def test_the_module_sets_no_docker_host(self):
        text = (DEEPQA / "remote.py").read_text(encoding="utf-8")
        self.assertNotIn("DOCKER_HOST", text.replace("`DOCKER_HOST=ssh://`", ""))


class Status(RemoteBase):
    def test_status_prints_the_lease_the_disk_and_the_container_counts(self):
        self.push_ok()
        done = self.remote("status", "--lease", LEASE)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual((shown["lease"]["id"], shown["lease"]["purpose"], shown["lease"]["engine"]), (LEASE, "docker-host", "ssh"))
        self.assertGreater(shown["lease"]["minutes_left"], 50)
        self.assertIsInstance(shown["disk"]["free_kb"], int)
        self.assertGreater(shown["disk"]["total_kb"], 0)
        self.assertEqual(set(shown["containers"]), {"run", "tool"})
        self.assertNotIn("ip", shown["lease"])

    def test_status_counts_the_labelled_containers_a_docker_answers_with(self):
        fake = self.home / "bin"
        fake.mkdir()
        (fake / "docker").write_text('#!/bin/sh\ncase "$*" in *deep-qa.run*) printf "c1\\nc2\\n";; *) ;; esac\n')
        (fake / "docker").chmod(0o755)
        original = RemoteBase.remote_env
        with mock.patch.object(RemoteBase, "remote_env", lambda s: {**original(s), "PATH": "%s:%s" % (fake, os.environ.get("PATH", ""))}):
            shown = json.loads(self.remote("status", "--lease", LEASE).stdout)
        self.assertEqual(shown["containers"], {"run": 2, "tool": 0})


class Pull(RemoteBase):
    def make_remote_run(self):
        """A real run on the machine: pushed project and plugin, a run made by the plugin's own `state.py` through `exec`."""
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        self.push_ok("--state")
        made = self.exec_(sys.executable, "{PLUGIN}/skills/deep-qa/scripts/state.py", "new-run", "--mode", "quick", "--lease", LEASE)
        self.assertEqual(made.returncode, 0, made.stderr)
        run = json.loads(made.stdout)["run_id"]
        folder = self.base / "project/.deep-qa/runs" / run
        (folder / "evidence/shot.txt").write_text("evidence\n")
        (folder / "report.md").write_text("# report\n")
        return run, folder

    def pull(self, run):
        return self.remote("pull", "--lease", LEASE, "--run", run)

    def pulled(self, run):
        return self.root / ".deep-qa/remote" / LEASE / "runs" / run

    def test_pull_brings_the_run_and_verifies_its_ledger(self):
        run, _folder = self.make_remote_run()
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual((shown["run"], shown["complete"], shown["ledger"]["ok"]), (run, True, True))
        self.assertGreaterEqual(shown["ledger"]["entries"], 1)
        self.assertEqual(shown["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))
        pulled = self.pulled(run)
        self.assertEqual((pulled / "report.md").read_text(), "# report\n")
        self.assertEqual((pulled / "evidence/shot.txt").read_text(), "evidence\n")
        self.assertFalse((pulled / "incomplete.json").exists())
        self.assertFalse((pulled / "ledger.jsonl.lock").exists())
        self.assertTrue(ledger.verify(pulled / "ledger.jsonl").ok)                           # the pulled copy verifies on its own, with the guard's own check
        self.assertEqual(stat.S_IMODE(os.stat(str(pulled / "report.md")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(str(pulled)).st_mode), 0o700)
        self.assertEqual([p.name for p in pulled.parent.iterdir()], [run])                   # no staging folder is left
        self.assertEqual(state.resume(self.root), self.run_id)                               # a pulled run is not a local run: `resume` still finds only the run made here

    def test_pull_marks_a_run_with_a_broken_ledger_chain_incomplete(self):
        run, folder = self.make_remote_run()
        text = (folder / "ledger.jsonl").read_text()
        (folder / "ledger.jsonl").write_text(text.replace('"quick"', '"deep"', 1))           # an entry changed after it was chained
        done = self.pull(run)
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertIn("incomplete.json", done.stderr)
        pulled = self.pulled(run)
        marker = json.loads((pulled / "incomplete.json").read_text())
        self.assertEqual((marker["schema"], marker["lease"], marker["run"]), ("deep-qa/remote-incomplete@1", LEASE, run))
        self.assertIn("hash", marker["reason"])
        self.assertFalse(json.loads(done.stdout)["complete"])
        self.assertTrue((pulled / "report.md").exists())                                     # the evidence is kept, marked
        self.assertFalse((pulled / "ledger.jsonl.lock").exists())

    def test_pull_marks_a_run_without_a_ledger_incomplete(self):
        run, folder = self.make_remote_run()
        (folder / "ledger.jsonl").unlink()
        done = self.pull(run)
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertTrue((self.pulled(run) / "incomplete.json").exists())

    def test_pull_never_overwrites_an_existing_local_run(self):
        run, _folder = self.make_remote_run()
        pulled = self.pulled(run)
        pulled.mkdir(parents=True)
        (pulled / "mine.txt").write_text("keep me\n")
        count = len(self.spawns)
        done = self.pull(run)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.tree(pulled), ["mine.txt"])
        self.assertEqual((pulled / "mine.txt").read_text(), "keep me\n")
        self.assertEqual(len(self.spawns), count)                                            # nothing was even asked of the machine for it

    def test_pull_a_second_time_is_refused_and_changes_nothing(self):
        run, _folder = self.make_remote_run()
        self.assertEqual(self.pull(run).returncode, 0)
        before = {p: p.read_bytes() for p in self.pulled(run).rglob("*") if p.is_file()}
        count = len(self.spawns)
        self.assertEqual(self.pull(run).returncode, 2)
        self.assertEqual(len(self.spawns), count)
        self.assertEqual({p: p.read_bytes() for p in self.pulled(run).rglob("*") if p.is_file()}, before)

    def test_pull_refuses_a_link_in_the_run_folder_and_leaves_nothing_behind(self):
        run, folder = self.make_remote_run()
        os.symlink("report.md", str(folder / "evidence/link"))
        done = self.pull(run)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("link", done.stderr)
        self.assertFalse(self.pulled(run).exists())
        self.assertEqual(os.listdir(str(self.pulled(run).parent)), [])                       # the staging folder is gone too

    def test_pull_refuses_an_invalid_run_id_before_asking_the_machine(self):
        for run in ("../x", "20261218-101500", "x", "20261218-101500-ABCD"):
            self.assertEqual(self.pull(run).returncode, 2, run)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.spawns, [])

    def test_pull_of_a_run_the_machine_does_not_have_fails_cleanly(self):
        self.push_ok()
        (self.base / "project/.deep-qa/runs").mkdir(parents=True)
        done = self.pull("20261218-101500-abcd")
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(self.pulled("20261218-101500-abcd").exists())

    def archive_of(self, members, run=None):
        """The bytes of a tar archive made of `(name, kind, data)` triples, as a hostile machine could send it."""
        run = run or self.run_id
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, kind, data in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                if kind == tarfile.SYMTYPE or kind == tarfile.LNKTYPE:
                    info.linkname = "/etc/passwd"
                if kind in (tarfile.CHRTYPE, tarfile.BLKTYPE):
                    info.devmajor = 1
                payload = data if isinstance(data, bytes) else b""
                info.size = len(payload) if kind == tarfile.REGTYPE else 0
                archive.addfile(info, io.BytesIO(payload) if kind == tarfile.REGTYPE else None)
        return buffer.getvalue()

    def check(self, members, run=None):
        run = run or self.run_id
        with tarfile.open(fileobj=io.BytesIO(self.archive_of(members, run))) as archive:
            return remote._check_archive(archive, run)

    def test_the_archive_check_refuses_links_devices_absolute_and_dotdot_paths(self):
        r = self.run_id
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE):
            with self.assertRaises(Stop, msg=kind) as caught:
                self.check([(r + "/", tarfile.DIRTYPE, None), (r + "/x", kind, None)])
            self.assertEqual(caught.exception.code, 4)
        for name in ("/etc/passwd", "/" + self.run_id + "/x", r + "/../x", r + "/a/../../x", "../" + r + "/x", "other/x", r + "/a\\b", r + "/" + "d/" * 60 + "f", r + "/bad\x1bname"):
            with self.assertRaises(Stop, msg=name) as caught:
                self.check([(name, tarfile.REGTYPE, b"x")])
            self.assertEqual(caught.exception.code, 4, name)

    def test_the_archive_check_refuses_a_name_twice_the_reserved_marker_and_the_size_caps(self):
        r = self.run_id
        with self.assertRaises(Stop):
            self.check([(r + "/a", tarfile.REGTYPE, b"1"), (r + "/a", tarfile.REGTYPE, b"2")])
        with self.assertRaises(Stop):
            self.check([(r + "/incomplete.json", tarfile.REGTYPE, b"{}")])
        with self.assertRaises(Stop):
            self.check([])
        members = [(r + "/a", tarfile.REGTYPE, b"x" * 100), (r + "/b", tarfile.REGTYPE, b"y" * 100)]
        self.assertEqual(len(self.check(members)), 2)
        with mock.patch.object(remote, "MAX_PULL_FILE_BYTES", 99):
            with self.assertRaises(Stop):
                self.check(members)
        with mock.patch.object(remote, "MAX_PULL_TOTAL_BYTES", 150):
            with self.assertRaises(Stop):
                self.check(members)
        with mock.patch.object(remote, "MAX_PULL_MEMBERS", 1):
            with self.assertRaises(Stop):
                self.check(members)

    def test_a_hostile_archive_from_the_machine_writes_nothing_outside_the_pulled_folder(self):
        r = self.run_id
        outside = self.root / ".deep-qa/remote/escaped.txt"
        hostile = self.archive_of([(r + "/", tarfile.DIRTYPE, None), (r + "/ok.txt", tarfile.REGTYPE, b"fine"), (r + "/../../../escaped.txt", tarfile.REGTYPE, b"bad")])
        crafted = self.home / "crafted.tar"
        crafted.write_bytes(hostile)
        self.push_ok()
        self.spawn_hook = lambda command: "cat %s" % crafted if command.startswith("cd ") and "tar -cf -" in command else None
        done = self.pull(r)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(outside.exists())
        self.assertFalse(self.pulled(r).exists())
        self.assertEqual(os.listdir(str(self.pulled(r).parent)), [])

    def test_a_file_that_the_archive_names_under_an_existing_file_is_refused_not_followed(self):
        r = self.run_id
        hostile = self.archive_of([(r + "/a", tarfile.REGTYPE, b"1"), (r + "/a/b", tarfile.REGTYPE, b"2")])
        crafted = self.home / "crafted.tar"
        crafted.write_bytes(hostile)
        self.spawn_hook = lambda command: "cat %s" % crafted if "tar -cf -" in command else None
        done = self.pull(r)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(self.pulled(r).exists())

    def test_something_that_is_not_a_tar_archive_is_refused(self):
        crafted = self.home / "crafted.tar"
        crafted.write_bytes(b"this is not a tar archive" * 100)
        self.spawn_hook = lambda command: "cat %s" % crafted if "tar -cf -" in command else None
        done = self.pull(self.run_id)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(self.pulled(self.run_id).exists())

    def test_an_archive_larger_than_the_cap_is_cut_off(self):
        crafted = self.home / "crafted.tar"
        crafted.write_bytes(b"\0" * 5000)
        self.spawn_hook = lambda command: "cat %s" % crafted if "tar -cf -" in command else None
        with mock.patch.object(remote, "MAX_PULL_TOTAL_BYTES", 100), mock.patch.object(remote, "MAX_PULL_MEMBERS", 1):
            done = self.pull(self.run_id)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("larger", done.stderr)


class Process(RemoteBase):
    def test_the_script_is_a_command_with_the_documented_subcommands(self):
        done = run_py(DEEPQA / "remote.py", "--help", cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        for word in ("push", "secrets", "exec", "pull", "status"):
            self.assertIn(word, done.stdout)
        failed = run_py(DEEPQA / "remote.py", "--root", str(self.root), "status", "--lease", "lease-unknown", cwd=self.root)
        self.assertEqual(failed.returncode, 2, failed.stderr)


if __name__ == "__main__":
    unittest.main()
