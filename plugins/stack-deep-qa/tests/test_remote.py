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
        # the login shell of a leased machine is bash (its own setup scripts run with `bash`), and `exec --` is a bash form: dash has no such option end
        return subprocess.Popen(["/bin/bash", "-c", command], cwd=str(self.home), env=self.remote_env(), stdin=kwargs.get("stdin"), stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))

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


    def test_push_without_a_plan_is_an_input_error_and_sends_nothing(self):
        (self.root / ".deep-qa/runs" / self.run_id / "plan.json").unlink()
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("plan.json", done.stderr)
        self.assertIn(self.run_id, done.stderr)                                              # it says which run has no plan, in the push's own words
        self.assertEqual((self.pushes, self.spawns), ([], []))

    def test_a_push_that_fails_part_way_leaves_the_run_unbound(self):
        calls = []

        def failing(tar_argv, ssh_argv, timeout, env):
            calls.append(1)
            return (0, "") if len(calls) == 1 else (1, "connection reset")

        with mock.patch.object(lease, "PUSH", failing):
            done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertEqual(len(calls), 2)                                                      # the project went, the plugin did not
        plan = json.loads((self.root / ".deep-qa/runs" / self.run_id / "plan.json").read_text())
        self.assertNotIn("lease", plan)
        self.assertNotIn("engine", plan)
        self.push_ok()                                                                       # and the run can still be pushed, bound once everything was sent
        plan = json.loads((self.root / ".deep-qa/runs" / self.run_id / "plan.json").read_text())
        self.assertEqual((plan["lease"], plan["engine"]), (LEASE, "ssh"))

    def test_a_run_bound_to_another_lease_is_refused_before_anything_is_sent(self):
        state.bind_engine(self.root / ".deep-qa/runs" / self.run_id, "lease-99999999")
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual((self.pushes, self.spawns), ([], []))


class PushWithoutGit(RemoteBase):
    """A marketplace install copies the plugin without its `.git`."""

    def setUp(self):
        super().setUp()
        self.installed = Path(tempfile.mkdtemp(prefix="deepqa-installed-"))
        self.addCleanup(shutil.rmtree, str(self.installed), True)
        self.plugin = self.installed / "plugin"
        shutil.copytree(str(self.plugin_repo), str(self.plugin), ignore=shutil.ignore_patterns(".git"))
        (self.plugin / "skills/deep-qa/scripts/__pycache__").mkdir()
        (self.plugin / "skills/deep-qa/scripts/__pycache__/x.cpython-310.pyc").write_bytes(b"\0compiled")
        (self.plugin / "skills/deep-qa/scripts/stray.pyc").write_bytes(b"\0compiled")
        (self.plugin / ".git").mkdir()
        (self.plugin / ".git/HEAD").write_text("not a repository\n")
        patcher = mock.patch.object(remote, "PLUGIN_ROOT", self.plugin)
        patcher.start()
        self.addCleanup(patcher.stop)

    def identity(self):
        """The documented identity, worked out here from the definition: sorted paths, each with its mode and the sha256 of its content."""
        import hashlib
        entries = []
        for path in sorted(p for p in self.plugin.rglob("*") if p.is_file()):
            rel = path.relative_to(self.plugin).as_posix()
            if ".git" in rel.split("/") or "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
                continue
            mode = 0o755 if os.stat(str(path)).st_mode & 0o111 else 0o644
            entries.append([rel, "%04o" % mode, hashlib.sha256(path.read_bytes()).hexdigest()])
        return "sha256:" + hashlib.sha256(json.dumps(entries, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()

    def test_a_plugin_without_git_is_sent_and_gets_a_content_identity(self):
        first = self.push_ok()
        self.assertRegex(first["plugin_sha"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(first["plugin_sha"], self.identity())
        self.assertEqual(self.push_ok()["plugin_sha"], first["plugin_sha"])                  # stable across two pushes
        sent = self.base / "plugin"
        self.assertTrue((sent / "skills/deep-qa/scripts/remote.py").is_file())
        self.assertTrue((sent / "README.md").is_file())
        names = self.tree(sent)
        self.assertFalse([n for n in names if ".git" in n.split("/") or "__pycache__" in n.split("/") or n.endswith(".pyc")], names)
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[0]["detail"]["plugin_sha"], first["plugin_sha"])
        (self.plugin / "README.md").write_text("changed\n")
        self.assertNotEqual(self.push_ok()["plugin_sha"], first["plugin_sha"])               # the identity follows the content

    def test_a_link_in_a_plugin_without_git_is_refused_and_nothing_is_sent(self):
        os.symlink("README.md", str(self.plugin / "skills/link.md"))
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("link.md", done.stderr)
        self.assertEqual((self.pushes, self.spawns), ([], []))
        plan = json.loads((self.root / ".deep-qa/runs" / self.run_id / "plan.json").read_text())
        self.assertNotIn("lease", plan)

    def test_a_fifo_in_a_plugin_without_git_is_refused(self):
        os.mkfifo(str(self.plugin / "skills/pipe"))
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.pushes, [])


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

    def test_secrets_refuse_a_name_that_changes_how_the_remote_command_runs(self):
        value = "demo-value-that-must-not-be-echoed"
        classes = {"shell": ("PATH", "path", "HOME", "SHELL", "IFS", "ENV", "BASH_ENV", "PS4", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "CDPATH", "GLOBIGNORE", "TMPDIR", "bash_func_x"),
                   "loader": ("LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "ld_audit"),
                   "interpreter": ("PYTHONPATH", "PYTHONSTARTUP", "NODE_OPTIONS", "NODE_PATH", "PERL5LIB", "PERL5OPT", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS"),
                   "git": ("GIT_SSH_COMMAND", "GIT_DIR", "git_config_global"),
                   "docker": ("DOCKER_HOST", "DOCKER_CONFIG"),
                   "ssh": ("SSH_AUTH_SOCK", "SSH_ASKPASS"),
                   "plugin": ("DEEP_QA_PLUGIN", "DEEP_QA_ANYTHING", "deep_qa_plugin"),
                   "renter": ("SCW_SECRET_KEY", "scw_access_key")}
        for kind, names in classes.items():
            for name in names:
                done = self.remote("secrets", "--lease", LEASE, "--names", name, "--yes", env={name: value})
                self.assertEqual(done.returncode, 2, (kind, name, done.stderr))
                self.assertIn(name, done.stderr)                                             # the refusal names the variable,
                self.assertNotIn(value, done.stdout + done.stderr)                           # never its value
        self.assertEqual((self.spawns, self.pushes), ([], []))
        self.assertFalse((self.base / "secrets.env").exists())

    def test_secrets_still_send_the_names_an_application_uses(self):
        names = ("NODE_ENV", "DATABASE_URL", "DEMO_ADMIN_PASSWORD", "LDAP_URL", "APP_PATH", "SSHD_PORT_LABEL")
        done = self.remote("secrets", "--lease", LEASE, "--names", ",".join(names), "--yes", env={n: "demo-%s" % n.lower() for n in names})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["sent"], list(names))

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
        self.assertEqual(done.stdout, "".join("<%s>" % w for w in nasty) + "\n")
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

    ROLE_SCOPE = SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n"

    def long_line(self, text):
        """`text` as the one line a remote command prints, written to a file on the machine so that no argument limit gets in the way."""
        (self.home / "long.txt").write_bytes(text.encode("utf-8"))
        return self.exec_("cat", str(self.home / "long.txt"), env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": self.SECRET})

    SECRET = "demo-role-secret-value-1234"

    def role_scope(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(self.ROLE_SCOPE)

    def test_a_secret_across_the_old_line_boundary_never_appears(self):
        self.role_scope()
        cut = remote.LINE_CAP - 10
        done = self.long_line("x" * cut + self.SECRET + "y" * 200 + "\nnext line\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        output = done.stdout + done.stderr
        self.assertNotIn(self.SECRET[:10], output)                                           # neither half of the value is printed
        self.assertNotIn(self.SECRET[10:], output)
        self.assertNotIn("xxxxxxxx", output)                                                 # an over-long line is not printed in pieces at all
        self.assertEqual(done.stdout.count("\n"), 2, done.stdout)                           # one marker line, then the line after it
        self.assertIn("stdout", done.stdout.splitlines()[0])
        self.assertIn(str(cut + len(self.SECRET) + 200), done.stdout.splitlines()[0])        # the marker says how many bytes were dropped (the newline is not one)
        self.assertEqual(done.stdout.splitlines()[1], "next line")

    def test_an_escape_sequence_across_the_old_line_boundary_never_appears(self):
        self.role_scope()
        cut = remote.LINE_CAP - 3
        done = self.long_line("x" * cut + "\x1b]52;c;QUFBQUFBQQ==\x07" + "tail\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("QUFBQUFBQQ", done.stdout + done.stderr)
        self.assertNotRegex(done.stdout, "[\x00-\x08\x0b-\x1f\x7f-\x9f]")
        self.assertEqual(done.stdout.count("\n"), 1, done.stdout)

    def test_an_over_long_line_on_standard_error_is_named_as_such(self):
        done = self.exec_("sh", "-c", "head -c %d /dev/zero | tr '\\0' z >&2; echo >&2; echo fine" % (remote.LINE_CAP * 3))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("stderr", done.stderr)
        self.assertNotIn("zzzz", done.stderr)
        self.assertEqual(done.stdout, "fine\n")

    def test_lines_up_to_the_cap_are_printed_whole(self):
        edge = "e" * (remote.LINE_CAP - 1)
        done = self.long_line(edge + "\nshort\nno newline at the end")
        self.assertEqual(done.stdout, edge + "\nshort\nno newline at the end\n")

    def test_exec_logs_the_command_name_and_the_exit_code_only(self):
        self.exec_("sh", "-c", "echo hidden-argument-text; exit 3")
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "exec", "lease": LEASE, "command": "sh", "words": 3, "secrets": False, "exit": 3})


class ExecOptions(unittest.TestCase):
    """What the remote login shell does with the command line `exec_command` builds. The fake machine of the other tests is `/bin/sh` (dash), which has no options for `exec`; bash has them
    (`exec -c nuclei` runs `nuclei` with an empty environment, `exec -l`, `exec -a NAME`, and a leading `--` ends them), and a leased machine's login shell is bash. So this runs the real line under bash."""
    BASH = "/bin/bash"

    def setUp(self):
        if not os.path.exists(self.BASH):
            self.skipTest("no bash")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        (self.home / "deep-qa-run" / LEASE / "project").mkdir(parents=True)
        self.bin = Path(self.tmp.name) / "stub"
        self.bin.mkdir()
        self.marker = Path(self.tmp.name) / "ran"
        for name in ("nuclei", "sqlmap"):
            stub = self.bin / name
            stub.write_text("#!/bin/sh\necho %s >> %s\n" % (name, self.marker))
            stub.chmod(0o755)

    def run_line(self, line):
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % self.bin, "LANG": "C.UTF-8"}
        return subprocess.run([self.BASH, "-c", line], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def run_words(self, words):
        return self.run_line(remote.exec_command(LEASE, str(self.home), words, False))

    def test_the_stub_is_found_by_an_exec_that_has_no_double_dash(self):                       # the control: the harness would see a scanner that ran
        for words in (["-c", "nuclei"], ["-l", "nuclei"], ["-a", "x", "nuclei"]):
            self.marker.unlink() if self.marker.exists() else None
            done = self.run_line("cd %s/deep-qa-run/%s/project && exec %s" % (self.home, LEASE, " ".join(words)))
            self.assertEqual(done.returncode, 0, (words, done.stderr))
            self.assertEqual(self.marker.read_text().split(), ["nuclei"], words)

    def test_no_word_of_the_command_is_read_as_an_option_of_exec(self):                         # RED at 6bd7fa0a: `exec -c nuclei` ran the scanner
        for words in (["--", "nuclei"], ["-c", "nuclei"], ["-a", "x", "nuclei"], ["-l", "nuclei"], ["-cl", "nuclei"], ["-lc", "sqlmap"], ["-c", "-l", "-a", "x", "nuclei"], ["--", "-c", "nuclei"]):
            self.marker.unlink() if self.marker.exists() else None
            done = self.run_words(words)
            self.assertFalse(self.marker.exists(), (words, done.stdout, done.stderr))           # the stub never ran
            self.assertNotEqual(done.returncode, 0, words)                                      # the program is the first word, `-c` or `--`, and it does not exist

    def test_a_plain_command_still_runs_exactly_as_given(self):
        done = self.run_words(["printf", "%s|", "a b", "-c", "--", "$HOME"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "a b|-c|--|$HOME|")
        done = self.run_words(["sh", "-c", "echo hi; exit 3"])
        self.assertEqual((done.returncode, done.stdout), (3, "hi\n"))
        done = self.run_words(["nuclei", "-u", "x"])                                            # a scanner as the program word still runs on the machine: the guard on the machine judges it
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.marker.read_text().split(), ["nuclei"])
        self.assertTrue(remote.exec_command(LEASE, str(self.home), ["ls"], False).endswith("; exec -- ls"))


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

    def test_status_of_a_fresh_lease_still_reports_the_disk(self):
        self.assertFalse(self.base.exists())                                                 # nothing was pushed: there is no deep-qa-run folder yet
        shown = json.loads(self.remote("status", "--lease", LEASE).stdout)
        self.assertIsInstance(shown["disk"]["free_kb"], int)
        self.assertGreater(shown["disk"]["total_kb"], 0)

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

    def web_project(self, folder):
        """The layout `pw_project.py init` leaves in a run: `web/project` with its specs and results, and `node_modules` as a link to the provisioned install (outside the run folder)."""
        install = self.home / "tools/web-node/node_modules"
        (install / "pkg").mkdir(parents=True)
        (install / "pkg/index.js").write_text("module.exports = 1;\n")
        project = folder / "web/project"
        (project / "specs").mkdir(parents=True)
        (project / "results").mkdir()
        (project / "specs/home.spec.ts").write_text("// spec\n")
        (project / "results/report.json").write_text("{}\n")
        (project / "package.json").write_text('{"private": true}\n')
        os.symlink(str(install), str(project / "node_modules"))
        return install

    def test_pull_brings_a_run_whose_web_project_links_node_modules_and_names_what_it_left_out(self):          # RED before the fix: exit 4, "refused: the archive holds a link"
        run, folder = self.make_remote_run()
        install = self.web_project(folder)
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual((shown["complete"], shown["ledger"]["ok"]), (True, True))
        self.assertEqual((shown["left_out"], shown["left_out_total"]), (["web/project/node_modules"], 1))
        self.assertEqual((shown["skipped"], shown["skipped_total"]), ([], 0))
        pulled = self.pulled(run)
        self.assertEqual((pulled / "web/project/specs/home.spec.ts").read_text(), "// spec\n")             # the results of the run came back
        self.assertEqual((pulled / "web/project/results/report.json").read_text(), "{}\n")
        self.assertEqual((pulled / "report.md").read_text(), "# report\n")
        self.assertFalse(os.path.lexists(str(pulled / "web/project/node_modules")))
        self.assertTrue((install / "pkg/index.js").exists())                                                   # the install on the machine is untouched
        self.assertEqual(self.links_under(pulled), [])
        self.assertNotIn("skipped", done.stderr)                                                               # what the plugin itself derived is expected, not a warning

    def test_pull_leaves_a_copied_node_modules_out_too_whatever_its_size(self):
        run, folder = self.make_remote_run()
        copy = folder / "web/project/node_modules/pkg"
        copy.mkdir(parents=True)
        (copy / "big.js").write_text("x" * 5000)
        (folder / "web/project/results").mkdir(parents=True)
        (folder / "web/project/results/ok.json").write_text("{}\n")
        with mock.patch.object(remote, "MAX_PULL_TOTAL_BYTES", 4000):                                        # the copy alone would have been refused as too large
            done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown["left_out"], ["web/project/node_modules"])
        self.assertFalse(os.path.lexists(str(self.pulled(run) / "web/project/node_modules")))
        self.assertTrue((self.pulled(run) / "web/project/results/ok.json").is_file())

    def test_a_clean_run_has_nothing_left_out_and_nothing_skipped(self):
        run, _folder = self.make_remote_run()
        shown = json.loads(self.pull(run).stdout)
        self.assertEqual((shown["left_out"], shown["left_out_total"], shown["skipped"], shown["skipped_total"]), ([], 0, [], 0))

    def test_the_pull_command_leaves_out_only_the_derived_folders_by_name(self):
        command = remote._pull_command(LEASE, self.run_id)
        self.assertIn("tar -cf - --exclude=node_modules -- %s" % self.run_id, command)
        self.assertEqual(remote.DERIVED_FOLDERS, ("node_modules",))

    def test_the_names_the_summary_lists_come_from_the_machine_only_when_they_are_below_the_run_folder(self):
        run, folder = self.make_remote_run()
        self.web_project(folder)
        listing = self.home / "listing.txt"
        listing.write_bytes(("%s/web/project/node_modules\n/etc/passwd\nother/node_modules\n%s/a\x1b[31mb/node_modules\n" % (run, run)).encode())
        self.spawn_hook = lambda command: "cat %s" % listing if "find " in command else None
        shown = json.loads(self.pull(run).stdout)
        self.assertEqual(len(shown["left_out"]), 2, shown["left_out"])
        self.assertIn("web/project/node_modules", shown["left_out"])
        self.assertTrue(all("\x1b" not in name for name in shown["left_out"]), shown["left_out"])

    def links_under(self, folder):
        return sorted(os.path.join(d, n) for d, dirs, files in os.walk(str(folder)) for n in dirs + files if os.path.islink(os.path.join(d, n)))

    def test_pull_skips_a_link_that_is_not_a_derived_folder_names_it_and_creates_none(self):
        run, folder = self.make_remote_run()
        os.symlink("report.md", str(folder / "evidence/link"))
        os.symlink("/etc/passwd", str(folder / "absolute-link"))
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(sorted((e["path"], e["kind"]) for e in shown["skipped"]), [("absolute-link", "link"), ("evidence/link", "link")])
        self.assertEqual(shown["skipped_total"], 2)
        self.assertIn("skipped 2 entries", done.stderr)
        self.assertIn("evidence/link (link)", done.stderr)
        pulled = self.pulled(run)
        self.assertEqual(self.links_under(pulled), [])
        self.assertFalse(os.path.lexists(str(pulled / "evidence/link")))
        self.assertFalse(os.path.lexists(str(pulled / "absolute-link")))
        self.assertEqual((pulled / "evidence/shot.txt").read_text(), "evidence\n")
        self.assertEqual(os.listdir(str(pulled.parent)), [run])                                              # no staging folder is left

    def crafted(self, members):
        path = self.home / "crafted.tar"
        path.write_bytes(self.archive_of(members))
        self.spawn_hook = lambda command: "cat %s" % path if "tar -cf -" in command else None

    def test_pull_refuses_absolute_paths_and_overwrites(self):
        remote_root = self.root / ".deep-qa/remote"
        parent = self.pulled("x").parent
        run, _folder = self.make_remote_run()
        # a member with an absolute path, sent by a hostile machine
        target = remote_root / "absolute-escape.txt"
        self.crafted([(self.run_id + "/", tarfile.DIRTYPE, None), (self.run_id + "/fine.txt", tarfile.REGTYPE, b"fine"), (str(target), tarfile.REGTYPE, b"bad")])
        done = self.pull(self.run_id)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(target.exists())
        self.assertFalse(self.pulled(self.run_id).exists())
        self.assertEqual(os.listdir(str(parent)), [])
        # a pull into a run that is already here
        self.spawn_hook = None
        kept = self.pulled(run)
        kept.mkdir(parents=True)
        (kept / "mine.txt").write_text("keep me\n")
        count = len(self.spawns)
        done = self.pull(run)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.tree(kept), ["mine.txt"])
        self.assertEqual((kept / "mine.txt").read_text(), "keep me\n")
        self.assertEqual(len(self.spawns), count)
        self.assertEqual(os.listdir(str(parent)), [run])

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
            return remote._check_archive(archive, run)[0]

    def check_skipped(self, members, run=None):
        run = run or self.run_id
        with tarfile.open(fileobj=io.BytesIO(self.archive_of(members, run))) as archive:
            return remote._check_archive(archive, run)

    def test_the_archive_check_skips_links_devices_and_fifos_and_never_lets_one_into_the_members(self):
        r = self.run_id
        for kind, word in ((tarfile.SYMTYPE, "link"), (tarfile.LNKTYPE, "link"), (tarfile.CHRTYPE, "device"), (tarfile.BLKTYPE, "device"), (tarfile.FIFOTYPE, "fifo")):
            members, skipped = self.check_skipped([(r + "/", tarfile.DIRTYPE, None), (r + "/ok", tarfile.REGTYPE, b"1"), (r + "/a/x", kind, None)])
            self.assertEqual([parts for _info, parts in members], [(), ("ok",)], kind)
            self.assertEqual(skipped, [{"path": "a/x", "kind": word}], kind)

    def test_the_archive_check_refuses_absolute_and_dotdot_paths_whatever_the_entry_is(self):
        r = self.run_id
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE, tarfile.REGTYPE, tarfile.DIRTYPE):
            for name in ("/etc/passwd", r + "/../x", r + "/a/../../x", "../" + r + "/x", "other/x", r + "/bad\x1bname"):
                with self.assertRaises(Stop, msg=(kind, name)) as caught:
                    self.check([(name, kind, b"x" if kind == tarfile.REGTYPE else None)])
                self.assertEqual(caught.exception.code, 4, (kind, name))
        for name in ("/" + self.run_id + "/x", r + "/a\\b", r + "/" + "d/" * 60 + "f"):
            with self.assertRaises(Stop, msg=name) as caught:
                self.check([(name, tarfile.REGTYPE, b"x")])
            self.assertEqual(caught.exception.code, 4, name)

    def test_a_skipped_name_counts_as_a_name_and_as_an_entry(self):
        r = self.run_id
        with self.assertRaises(Stop):
            self.check([(r + "/a", tarfile.SYMTYPE, None), (r + "/a", tarfile.REGTYPE, b"1")])
        with self.assertRaises(Stop):
            self.check([(r + "/a", tarfile.SYMTYPE, None), (r + "/a", tarfile.SYMTYPE, None)])
        with mock.patch.object(remote, "MAX_PULL_MEMBERS", 2):
            with self.assertRaises(Stop):
                self.check([(r + "/", tarfile.DIRTYPE, None), (r + "/a", tarfile.SYMTYPE, None), (r + "/b", tarfile.SYMTYPE, None)])
        with self.assertRaises(Stop):                                                                          # nothing but skipped entries is no run folder
            self.check([(r + "/a", tarfile.SYMTYPE, None)])

    def test_a_hostile_archive_with_a_link_a_device_and_a_file_below_the_link_creates_no_special_entry(self):
        r = self.run_id
        outside = self.root / ".deep-qa/remote/escaped"
        members = [(r + "/", tarfile.DIRTYPE, None), (r + "/report.md", tarfile.REGTYPE, b"# report\n"), (r + "/evidence", tarfile.SYMTYPE, None), (r + "/evidence/x", tarfile.REGTYPE, b"below"),
                   (r + "/dev", tarfile.CHRTYPE, None), (r + "/pipe", tarfile.FIFOTYPE, None), (r + "/hard", tarfile.LNKTYPE, None)]
        self.crafted(members)
        self.push_ok()
        done = self.pull(r)
        self.assertEqual(done.returncode, 5, done.stderr)                                                      # it ran to the ledger: a crafted run has none, so it is marked incomplete
        shown = json.loads(done.stdout)
        self.assertEqual(sorted((e["path"], e["kind"]) for e in shown["skipped"]), [("dev", "device"), ("evidence", "link"), ("hard", "link"), ("pipe", "fifo")])
        pulled = self.pulled(r)
        for _dir, dirs, files in os.walk(str(pulled)):
            for name in dirs + files:
                mode = os.lstat(os.path.join(_dir, name)).st_mode
                self.assertTrue(stat.S_ISREG(mode) or stat.S_ISDIR(mode), name)
        self.assertTrue((pulled / "evidence").is_dir() and not (pulled / "evidence").is_symlink())            # what a hostile link would have redirected is a plain folder
        self.assertEqual((pulled / "evidence/x").read_text(), "below")
        self.assertFalse(outside.exists())
        self.assertFalse(os.path.lexists(str(pulled / "dev")) or os.path.lexists(str(pulled / "pipe")) or os.path.lexists(str(pulled / "hard")))

    def test_a_hostile_archive_with_a_link_and_a_dotdot_path_is_refused_and_creates_nothing(self):
        r = self.run_id
        self.crafted([(r + "/", tarfile.DIRTYPE, None), (r + "/link", tarfile.SYMTYPE, None), (r + "/../../x", tarfile.REGTYPE, b"bad")])
        done = self.pull(r)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(self.pulled(r).exists())
        self.assertEqual(os.listdir(str(self.pulled(r).parent)), [])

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
