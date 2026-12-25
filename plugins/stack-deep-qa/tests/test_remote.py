"""`remote.py`: the plugin's commands on a leased Docker host. No ssh process starts here: a fake seam runs the remote command line in a local shell whose home folder is a temp "remote" root."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import envfile
import lease
import ledger
import remote
from masking import mask_text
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
        for sub in ("skills/qa-guard", "skills/deep-qa/scripts", "skills/deep-qa/assets/lease", "skills/mobile-qa/scripts"):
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
        self.vouch_home = Path(tempfile.mkdtemp(prefix="remote-state-"))               # the state home: the one place that vouches for the machine's address and login (`leases.json` is the project's, and writable by the app under test)
        self.addCleanup(shutil.rmtree, str(self.vouch_home), True)
        self.environ["XDG_STATE_HOME"] = str(self.vouch_home)
        self.vouch()
        for patcher in (mock.patch.object(remote, "SPAWN", self.spawn), mock.patch.object(lease, "PUSH", self.push), mock.patch.object(remote, "PLUGIN_ROOT", self.plugin_repo)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.base = self.home / "deep-qa-run" / LEASE

    def vouch(self, **changes):
        """The deadline's key file of the lease in the state home, which `lease.py create` writes: it holds the machine's address and login. `changes` replace fields of the record it is written from."""
        record = {**self.rec, "price_per_hour": 0.077, "fee": 0.0, "min_hours": 1, "trusted_id": False, **changes}
        self.vouched = lease.write_env_file(self.root, record, "scw-secret-demo", "project-demo", self.environ)
        return self.vouched

    # ---- the fake remote machine: a local shell whose home folder is `self.home`

    def remote_env(self):
        quiet = self.home / ".quiet-bin"                  # a `docker` that knows no container: what a machine without a running sandbox says, whatever the host that runs this test has
        if not quiet.exists():
            quiet.mkdir()
            (quiet / "docker").write_text("#!/bin/sh\nexit 0\n")
            (quiet / "docker").chmod(0o755)
        return {"HOME": str(self.home), "PATH": "%s:%s" % (quiet, os.environ.get("PATH", "/usr/bin:/bin")), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}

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
        if {"ip", "ssh_user", "deadline_at"} & set(changes):
            self.vouch()


class Push(RemoteBase):
    def test_push_sends_only_tracked_files_and_records_both_commits(self):
        (self.root / "ignored.log").write_text("local noise\n")
        (self.root / "app.py").write_text("print('edited, not committed')\n")            # a tracked file that differs from HEAD: the commit is what is sent
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)                              # untracked and not counted: the state folder never travels with the project
        (self.root / ".deep-qa/approvals/secret-note").write_text("never leaves\n")
        shown = self.push_ok()
        self.assertEqual(set(shown), {"lease", "project_sha", "plugin_sha", "bytes", "ignore_lines"})
        self.assertEqual(shown["ignore_lines"], [".dockerignore"])
        self.assertEqual((shown["lease"], shown["project_sha"], shown["plugin_sha"]), (LEASE, self.project_sha, self.plugin_sha))
        self.assertGreater(shown["bytes"], 0)
        project = self.base / "project"
        self.assertEqual(self.tree(project), [".dockerignore", ".gitignore", "app.py", "docs", "docs/readme.txt"])
        self.assertEqual((project / "app.py").read_text(), "print('demo')\n")
        self.assertTrue((self.base / "plugin/skills/qa-guard/scripts/qa_guard.py").is_file())
        self.assertTrue((self.base / "plugin/README.md").is_file())
        self.assertFalse((self.base / "secrets.env").exists())
        plan = json.loads((self.root / ".deep-qa/runs" / self.run_id / "plan.json").read_text())
        self.assertEqual((plan["lease"], plan["engine"]), (LEASE, "ssh"))                 # the run records its lease and engine
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual([n["detail"]["remote"] for n in notes], ["push"])
        self.assertEqual((notes[0]["detail"]["project_sha"], notes[0]["detail"]["plugin_sha"]), (self.project_sha, self.plugin_sha))
        self.assertEqual(notes[0]["detail"]["ignore_lines"], 1)

    # ---- the evidence that a folder is a pushed copy (D-P2-1): beside `project/`, never inside it

    def test_push_writes_the_evidence_beside_the_project_and_the_build_reads_it(self):
        self.push_ok()
        evidence = self.base / lease.PUSH_EVIDENCE
        self.assertEqual(json.loads(evidence.read_text()), {"schema": lease.PUSH_EVIDENCE_SCHEMA, "lease": LEASE, "project": remote.PROJECT, "project_sha": self.project_sha})
        self.assertEqual(os.stat(evidence).st_mode & 0o777, 0o600)
        self.assertEqual(lease.PUSH_PROJECT, remote.PROJECT)
        self.assertFalse(list((self.base / "project").rglob(lease.PUSH_EVIDENCE)))                    # nothing inside the copy: the app under test cannot make it
        self.assertEqual([p.name for p in self.base.iterdir() if p.name.startswith("pushed")], [lease.PUSH_EVIDENCE])    # no half-written file is left
        self.assertEqual(lease.pushed_copy_sha(self.base / "project"), self.project_sha)
        self.assertIsNone(lease.pushed_copy_sha(self.root))                                            # a local project is no pushed copy

    def test_a_second_push_replaces_the_evidence_with_the_new_commit(self):
        self.push_ok()
        (self.root / "app.py").write_text("print('v2')\n")
        second = commit_all(self.root)
        self.push_ok()
        self.assertEqual(lease.pushed_copy_sha(self.base / "project"), second)

    def test_a_project_transfer_that_fails_leaves_no_evidence_of_the_earlier_push(self):
        self.push_ok()
        (self.root / "app.py").write_text("print('v2')\n")
        commit_all(self.root)
        with mock.patch.object(lease, "PUSH", lambda tar_argv, ssh_argv, timeout, env: self.push(["printf", "not a tar archive"], ssh_argv, timeout, env)):
            done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse((self.base / lease.PUSH_EVIDENCE).exists())                                  # the half-replaced copy is not "as pushed": a build there is refused
        self.assertIsNone(lease.pushed_copy_sha(self.base / "project"))

    # ---- the `.deep-qa/` line of the ignore files of the copy (plan 6, task 11, A1-5)

    def commit_files(self, files, links=None):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
        for name, target in (links or {}).items():
            (self.root / name).symlink_to(target)
        commit_all(self.root)

    def sent(self, name):
        return (self.base / "project" / name).read_bytes()

    def test_a_project_without_an_ignore_file_gets_a_root_one_in_the_copy_only(self):
        shown = self.push_ok()
        self.assertEqual(self.sent(".dockerignore"), b".deep-qa/\n")
        self.assertEqual(shown["ignore_lines"], [".dockerignore"])
        self.assertFalse((self.root / ".dockerignore").exists())                       # the local project is untouched
        self.assertEqual(git(self.root, "status", "--porcelain", "--", ".", ":(exclude).deep-qa"), "")

    def test_the_line_is_added_last_to_the_root_file_and_every_ignore_file_of_the_copy(self):
        self.commit_files({".dockerignore": "node_modules\n!node_modules/keep\n", "Dockerfile.dockerignore": "*.md", "api/.dockerignore": "# nothing\n", "api/web.dockerignore": "dist\r\n",
                           "api/readme.md": "x\n", "notes.dockerignore.txt": "not an ignore file\n"})
        before = (self.root / ".dockerignore").read_bytes()
        shown = self.push_ok()
        self.assertEqual(self.sent(".dockerignore"), b"node_modules\n!node_modules/keep\n.deep-qa/\n")
        self.assertEqual(self.sent("Dockerfile.dockerignore"), b"*.md\n.deep-qa/\n")           # no trailing newline: one is added first
        self.assertEqual(self.sent("api/.dockerignore"), b"# nothing\n.deep-qa/\n")
        self.assertEqual(self.sent("api/web.dockerignore"), b"dist\r\n.deep-qa/\n")
        self.assertEqual(self.sent("notes.dockerignore.txt"), b"not an ignore file\n")
        self.assertEqual(sorted(shown["ignore_lines"]), [".dockerignore", "Dockerfile.dockerignore", "api/.dockerignore", "api/web.dockerignore"])
        self.assertEqual((self.root / ".dockerignore").read_bytes(), before)                 # the local files are untouched
        self.assertEqual(git(self.root, "status", "--porcelain", "--", ".", ":(exclude).deep-qa"), "")

    def test_a_file_whose_last_pattern_is_the_line_already_is_left_as_it_is(self):
        text = "build\n.deep-qa/\n\n# kept\n"
        self.commit_files({".dockerignore": text})
        shown = self.push_ok()
        self.assertEqual(self.sent(".dockerignore").decode(), text)
        self.assertEqual(shown["ignore_lines"], [])

    def test_a_second_push_adds_the_line_once(self):
        self.push_ok()
        self.push_ok()
        self.assertEqual(self.sent(".dockerignore"), b".deep-qa/\n")

    def test_the_line_in_the_middle_is_not_enough_a_later_pattern_could_bring_the_state_back(self):
        self.commit_files({".dockerignore": ".deep-qa/\n!.deep-qa/scope.yml\n"})
        self.push_ok()
        self.assertEqual(self.sent(".dockerignore"), b".deep-qa/\n!.deep-qa/scope.yml\n.deep-qa/\n")

    def test_a_link_named_like_an_ignore_file_is_not_followed_and_is_listed(self):
        self.commit_files({"real.txt": "target text\n"}, links={"Dockerfile.dockerignore": "real.txt"})
        shown = self.push_ok()
        self.assertEqual(shown["ignore_skipped"], ["Dockerfile.dockerignore"])
        self.assertTrue((self.base / "project/Dockerfile.dockerignore").is_symlink())
        self.assertEqual(self.sent("real.txt"), b"target text\n")                              # what it points at is not changed either
        self.assertEqual(self.sent(".dockerignore"), b".deep-qa/\n")

    def test_an_ignore_file_over_the_cap_is_skipped_not_changed(self):
        big = b"a\n" * (remote.MAX_IGNORE_BYTES // 2 + 1)
        self.commit_files({"big.dockerignore": big})
        shown = self.push_ok()
        self.assertEqual(shown["ignore_skipped"], ["big.dockerignore"])
        self.assertEqual(self.sent("big.dockerignore"), big)

    def test_the_copy_keeps_modes_and_content_of_every_other_file(self):
        self.commit_files({"run.sh": "#!/bin/sh\necho hi\n"})
        os.chmod(self.root / "run.sh", 0o755)
        git(self.root, "add", "-A")
        git(self.root, "update-index", "--chmod=+x", "run.sh")
        git(self.root, "commit", "-q", "-m", "mode")
        self.push_ok()
        self.assertEqual(os.stat(self.base / "project/run.sh").st_mode & 0o111, 0o111)
        self.assertEqual(self.sent("app.py"), b"print('demo')\n")

    def test_the_state_sent_with_it_is_not_in_the_image_context_the_copy_builds_from(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        self.push_ok("--state")
        self.assertTrue((self.base / "project/.deep-qa/scope.yml").is_file())
        self.assertEqual(self.sent(".dockerignore").decode().splitlines()[-1], ".deep-qa/")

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

    def test_push_state_also_sends_the_plain_files_of_the_env_folder_except_pilot_env(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        (env / "docker-compose.yml").write_text("services: {}\n")
        (env / "seed.sql").write_text("select 1;\n")
        (env / "pilot.env").write_text("DEMO_DB_PASSWORD=local-demo-value\n")                       # reaches the machine through `secrets --env-file` only
        (env / ".other-note").write_text("dot-note-stays-home-demo\n")
        shown = self.push_ok("--state")
        self.assertEqual(shown["state"], ["scope.yml", "env/docker-compose.yml", "env/seed.sql"])
        folder = self.base / "project/.deep-qa"
        self.assertEqual(self.tree(folder), ["env", "env/docker-compose.yml", "env/seed.sql", "scope.yml"])
        for name in ("scope.yml", "env/docker-compose.yml", "env/seed.sql"):
            self.assertEqual(stat.S_IMODE(os.stat(str(folder / name)).st_mode), 0o600, name)
        self.assertEqual(stat.S_IMODE(os.stat(str(folder / "env")).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(str(folder)).st_mode), 0o700)
        self.assertEqual((folder / "env/seed.sql").read_text(), "select 1;\n")
        everything = b"".join(p.read_bytes() for p in self.base.rglob("*") if p.is_file())
        self.assertNotIn(b"local-demo-value", everything)
        self.assertNotIn(b"dot-note-stays-home-demo", everything)
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"]["env_files"], 2)

    def test_push_state_refuses_any_other_env_like_file_in_the_env_folder_before_sending_anything(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        (env / "seed.sql").write_text("select 1;\n")
        (env / "pilot.env").write_text("DEMO_DB_PASSWORD=local-demo-value\n")
        for name in ("pilot.env.bak", "local.env", "Local.ENV", "prod.env.old", ".env", ".env.local", ".pilot.env.0123abcd.tmp", "a.b.env", "x.ENV.1"):
            with self.subTest(name):
                path = env / name
                path.write_text("DEMO_DB_PASSWORD=other-demo-value\n")
                done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--state")
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(name, done.stderr)
                self.assertNotIn("other-demo-value", done.stdout + done.stderr)
                self.assertEqual((self.pushes, self.spawns), ([], []))                       # nothing was sent
                self.assertFalse(self.base.exists())
                path.unlink()
        for name in ("environment.yml", "seed.sql", "compose.yml", "env.sql", "pilot.environment"):                   # names that only look close are sent
            (env / name).write_text("x\n")
        self.assertEqual(self.push_ok("--state")["state"][0], "scope.yml")


    def test_a_second_push_state_makes_the_remote_env_folder_match_the_local_one(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        (env / "seed.sql").write_text("select 1;\n")
        self.push_ok("--state")
        (env / "seed.sql").unlink()
        (env / "other.sql").write_text("select 2;\n")
        self.push_ok("--state")
        self.assertEqual(self.tree(self.base / "project/.deep-qa/env"), ["other.sql"])
        (env / "other.sql").unlink()
        self.assertEqual(self.push_ok("--state")["state"], ["scope.yml"])
        self.assertFalse((self.base / "project/.deep-qa/env").exists())

    def test_push_state_refuses_a_link_a_folder_an_odd_name_or_a_big_file_in_the_env_folder_and_sends_nothing(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        (env / "ok.yml").write_text("services: {}\n")
        outside = self.root / ".deep-qa/approvals/note.txt"
        outside.write_text("never leaves\n")
        cases = {"link": lambda: os.symlink(str(outside), str(env / "link.yml")),
                 "folder": lambda: (env / "sub").mkdir(),
                 "name": lambda: (env / "bad name.yml").write_text("x\n"),
                 "big": lambda: (env / "big.sql").write_bytes(b"x" * (remote.MAX_SCOPE_BYTES + 1)),
                 "fifo": lambda: os.mkfifo(str(env / "pipe"))}
        for label, make in cases.items():
            make()
            done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--state")
            self.assertEqual(done.returncode, 2, (label, done.stderr))
            self.assertNotIn("Traceback", done.stderr)
            self.assertEqual((self.pushes, self.spawns), ([], []), label)
            for path in sorted(env.iterdir()):
                if path.name != "ok.yml":
                    if path.is_dir() and not path.is_symlink():
                        path.rmdir()
                    else:
                        path.unlink()
        self.assertEqual(self.push_ok("--state")["state"], ["scope.yml", "env/ok.yml"])
        os.symlink(str(self.root / ".deep-qa/approvals"), str(env.parent / "env2"))
        shutil.rmtree(str(env))
        os.symlink(str(self.root / ".deep-qa/approvals"), str(env))                                 # the env folder itself is a link
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--state")
        self.assertEqual(done.returncode, 2, done.stderr)

    def test_push_state_sends_at_most_fifty_env_files(self):
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        for index in range(remote.MAX_ENV_FILES + 1):
            (env / ("f%03d.sql" % index)).write_text("x\n")
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--state")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.pushes, [])

    def test_push_without_state_never_sends_the_env_folder(self):
        state.init_state(self.root)
        env = self.root / ".deep-qa/env"
        env.mkdir()
        (env / "seed.sql").write_text("select 1;\n")
        self.push_ok()
        self.assertFalse((self.base / "project/.deep-qa").exists())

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


    # ---- a push over a running sandbox (plan 6, pilots lane remote, R2)

    RUNNING = "20261225-101010-abcd"

    def sandbox_up(self, count=2, run=None):
        """The machine answers the question `push` asks it (the containers that carry the run label, one line per run: the count and the run id, as `uniq -c` prints it)."""
        reply = "printf '%%7d %%s\\n' %d %s" % (count, shlex.quote(run or self.RUNNING)) if count else "true"
        self.spawn_hook = lambda command: reply if "deep-qa.run" in command else None

    def test_a_push_while_a_sandbox_runs_is_refused_before_anything_is_sent(self):
        self.push_ok()
        (self.root / "app.py").write_text("print('v2')\n")
        commit_all(self.root)
        before = self.tree(self.base)
        sent = len(self.pushes)
        self.sandbox_up(2)
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 4, done.stderr)
        for needle in ("sandbox of this lease is up", "2 container(s)", self.RUNNING, "bind mounts", "sandbox.py down", "--while-running"):
            self.assertIn(needle, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertEqual(len(self.pushes), sent, "nothing was sent")
        self.assertEqual(self.tree(self.base), before)
        self.assertEqual((self.base / "project/app.py").read_text(), "print('demo')\n")           # the copy that the running containers mount is as it was

    def test_a_push_with_no_container_up_is_unchanged_and_the_summary_keeps_its_key_set(self):
        self.sandbox_up(0)
        shown = self.push_ok()
        self.assertEqual(set(shown), {"lease", "project_sha", "plugin_sha", "bytes", "ignore_lines"})
        self.assertTrue(any("deep-qa.run" in spawn[-1] for spawn in self.spawns), "the machine was asked")
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertNotIn("sandbox_running", notes[-1]["detail"])

    def test_a_machine_whose_docker_does_not_answer_counts_as_no_container(self):
        self.spawn_hook = lambda command: "echo 'Cannot connect to the Docker daemon' >&2; exit 1" if "deep-qa.run" in command else None
        self.push_ok()
        self.assertTrue(self.base.joinpath("project/app.py").is_file())

    def test_while_running_pushes_anyway_and_says_how_many_containers_were_up(self):
        self.sandbox_up(3)
        shown = self.push_ok("--while-running")
        self.assertEqual(shown["sandbox_running"], 3)
        self.assertEqual(set(shown), {"lease", "project_sha", "plugin_sha", "bytes", "ignore_lines", "sandbox_running"})
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"]["sandbox_running"], 3)

    def test_the_container_question_is_not_asked_when_the_project_is_refused_first(self):
        (self.root / "untracked.txt").write_text("x\n")
        self.sandbox_up(2)
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.spawns, [])

    # ---- tracked env files travel with the project (N10, R6a and R6b)

    def test_a_push_names_the_tracked_env_files_and_leaves_the_examples_out_of_the_list(self):
        self.commit_files({".env.production": "DEBUG=1\n", ".env.example": "DEBUG=\n", "api/.env": "DEBUG=1\n", "api/prod.env": "DEBUG=1\n", "deploy.env.sample": "x=1\n",
                           "docs/env.md": "not an env file\n", ".envrc.dist": "x\n"})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown["env_files_in_copy"], [".env.production", "api/.env", "api/prod.env"])
        self.assertEqual(shown["env_files_in_copy_total"], 3)
        self.assertIn("the pushed copy holds 3 tracked env file(s): check that none carries a real value; values reach the machine through remote.py secrets", done.stderr)
        self.assertNotIn("DEBUG", done.stderr + done.stdout)                                      # names only, never a line of a file
        self.assertTrue((self.base / "project/.env.production").is_file())                        # a warning: the file still travels

    def test_a_project_without_a_tracked_env_file_keeps_the_exact_key_set_and_prints_no_warning(self):
        self.commit_files({".env.example": "DEBUG=\n", "config.sample.env.template": "x\n"})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(json.loads(done.stdout)), {"lease", "project_sha", "plugin_sha", "bytes", "ignore_lines"})
        self.assertNotIn("tracked env file", done.stderr)

    def test_the_env_file_list_is_cut_at_the_listing_cap_and_the_total_is_given(self):
        self.commit_files({"e%02d/.env" % index: "DEBUG=1\n" for index in range(remote.MAX_LISTED_IGNORE + 3)})
        shown = json.loads(self.remote("push", "--lease", LEASE, "--project", str(self.root)).stdout)
        self.assertEqual(len(shown["env_files_in_copy"]), remote.MAX_LISTED_IGNORE)
        self.assertEqual(shown["env_files_in_copy_total"], remote.MAX_LISTED_IGNORE + 3)

    def test_a_tracked_env_file_with_the_shape_of_a_live_credential_is_refused_and_nothing_is_sent(self):
        value = production_values()["stripe"]
        self.commit_files({"config.env": "STRIPE_KEY=%s\n" % value})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("refused: the tracked file config.env has the shape of a live credential (live Stripe key)", done.stderr)
        self.assertIn("--allow-env-file", done.stderr)
        self.assertIn("nothing was sent", done.stderr)
        self.assertEqual((self.pushes, self.spawns), ([], []))
        for text in (done.stdout, done.stderr):
            self.assertNotIn(value, text)
            self.assertNotIn(value[:12], text)
        self.assertFalse(self.base.exists())

    def test_every_env_like_file_is_read_for_the_shape_and_a_clean_one_beside_it_does_not_save_the_push(self):
        value = production_values()["github"]
        self.commit_files({".env": "DEBUG=1\n", "deep/dir/.env.local": "TOKEN=%s\n" % value})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("deep/dir/.env.local", done.stderr)
        self.assertNotIn(value, done.stderr)
        self.assertEqual(self.pushes, [])

    def test_allow_env_file_lets_the_named_file_through_and_only_that_one(self):
        value = production_values()["stripe"]
        self.commit_files({"config.env": "STRIPE_KEY=%s\n" % value, "other.env": "STRIPE_KEY=%s\n" % value})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--allow-env-file", "config.env")
        self.assertEqual(done.returncode, 2, done.stderr)                                          # the second file is not allowed
        self.assertIn("other.env", done.stderr)
        self.assertNotIn("config.env has the shape", done.stderr)
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--allow-env-file", "config.env", "--allow-env-file", "other.env")
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown["env_files_in_copy"], ["config.env", "other.env"])
        self.assertEqual(shown["env_files_allowed"], ["config.env", "other.env"])
        self.assertNotIn(value, done.stdout + done.stderr)
        self.assertTrue((self.base / "project/config.env").is_file())
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"]["env_files_allowed"], ["config.env", "other.env"])      # fw-remote: remote-machines-M2: the override of the refusal is in the audit trail too

    def test_an_allowed_name_that_is_not_in_the_copy_is_said_and_allows_nothing(self):
        value = production_values()["stripe"]
        self.commit_files({"config.env": "STRIPE_KEY=%s\n" % value})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--allow-env-file", "conf.env")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("config.env", done.stderr)
        self.assertEqual(self.pushes, [])
        again = self.remote("push", "--lease", LEASE, "--project", str(self.root), "--allow-env-file", "config.env", "--allow-env-file", "nope.env")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("nope.env", again.stderr)                                                    # a name that matched nothing is named, not silently dropped
        self.assertEqual(json.loads(again.stdout)["env_files_allowed"], ["config.env"])

    def test_a_tracked_env_file_over_one_mebibyte_is_listed_and_not_read(self):
        self.commit_files({"big.env": "A=1\n" + "x" * (1024 * 1024 + 10)})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["env_files_in_copy"], ["big.env"])

    def test_an_env_file_that_is_a_link_in_the_copy_is_not_read(self):
        self.commit_files({"real.txt": "x\n"}, links={".env": "real.txt"})
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("env_files_in_copy", json.loads(done.stdout))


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

    def test_a_git_error_other_than_not_tracked_stops_push(self):
        with mock.patch.object(remote, "_git", return_value=(128, b"", b"fatal: detected dubious ownership in repository")):
            with self.assertRaises(Stop) as caught:
                remote._plugin_is_checkout(self.plugin)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("git cannot tell whether the plugin is a checkout", caught.exception.message)
        self.assertIn("dubious ownership", caught.exception.message)
        for answer in ((1, b"", b"error: pathspec 'skills/deep-qa/scripts/remote.py' did not match any file(s) known to git"), (128, b"", b"fatal: not a git repository (or any of the parent directories): .git")):
            with mock.patch.object(remote, "_git", return_value=answer):
                self.assertFalse(remote._plugin_is_checkout(self.plugin), answer)
        with mock.patch.object(remote, "_git", return_value=(0, b"skills/deep-qa/scripts/remote.py\n", b"")):
            self.assertTrue(remote._plugin_is_checkout(self.plugin))

    def test_a_localized_git_still_reads_a_marketplace_copy_as_an_install(self):                          # plan 6 minors M2 fix round 1
        """A git with a translation catalog says `kein Git-Repository` for a folder in no repository. A stand-in `git` that does so unless it is asked for the C locale shows the call pins it."""
        bin_dir = Path(tempfile.mkdtemp(prefix="deepqa-fakegit-"))
        self.addCleanup(shutil.rmtree, str(bin_dir), True)
        fake = bin_dir / "git"
        fake.write_text('#!/bin/sh\nif [ "$LC_ALL" = C ] && [ -z "$LANGUAGE" ]; then echo "fatal: not a git repository (or any of the parent directories): .git" >&2\n'
                        'else echo "fatal: kein Git-Repository (oder irgendein Elternverzeichnis): .git" >&2; fi\nexit 128\n')
        fake.chmod(0o755)
        german = {"PATH": "%s:%s" % (bin_dir, os.environ["PATH"]), "LANG": "de_DE.UTF-8", "LANGUAGE": "de", "LC_ALL": "de_DE.UTF-8"}
        with mock.patch.dict(os.environ, german, clear=False):
            self.assertFalse(remote._plugin_is_checkout(self.plugin))
            self.assertEqual(remote._git_env()["LANG"], "de_DE.UTF-8")                                  # the other git calls keep the login's language
            code, _out, err = remote._git(self.plugin, "rev-parse", "HEAD")
            self.assertIn(b"kein Git-Repository", err)
            self.assertEqual(remote._git_env(True)["LC_ALL"], "C")
            self.assertNotIn("LANG", remote._git_env(True))

    def test_push_stops_with_exit_2_when_git_cannot_say_what_the_plugin_is(self):
        real = remote._git

        def refuse_ls_files(folder, *args, **kwargs):
            if args[:1] == ("ls-files",):
                return 128, b"", b"fatal: detected dubious ownership in repository"
            return real(folder, *args, **kwargs)

        with mock.patch.object(remote, "_git", refuse_ls_files):
            done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("git cannot tell whether the plugin is a checkout", done.stderr)
        self.assertEqual((self.pushes, self.spawns), ([], []))

    def test_a_fifo_in_a_plugin_without_git_is_refused(self):
        os.mkfifo(str(self.plugin / "skills/pipe"))
        done = self.remote("push", "--lease", LEASE, "--project", str(self.root))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.pushes, [])


class Secrets(RemoteBase):
    VALUE = "demo token with a $dollar, `ticks`, a ; semicolon and \\ backslash"                  # no single quote and no line break: the strict form of an env file holds it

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

    def test_exec_with_secrets_exports_only_names_that_pass_the_shared_list_and_names_each_skipped_one(self):       # fw-remote: sec-remote-machines-I2 (a secrets.env that an older version wrote)
        self.push_ok()
        self.base.mkdir(parents=True, exist_ok=True)
        text = ("HTTPS_PROXY=http://proxy.example.test:3128\nhttps_proxy=http://proxy.example.test:3128\nSSL_CERT_FILE=/tmp/ca.pem\nNODE_EXTRA_CA_CERTS=/tmp/ca.pem\nnpm_config_script_shell=/tmp/sh\n"
                "PIP_INDEX_URL=http://index.example.test\nXDG_CONFIG_HOME=/tmp/xdg\nCOMPOSE_FILE=/tmp/c.yml\nHOSTALIASES=/tmp/h\nREQUESTS_CA_BUNDLE=/tmp/b\n"
                "DEMO_TOKEN=abc\nQA_NOTE='two words'\nLANG=C.UTF-8\nTZ=UTC\n")
        (self.base / "secrets.env").write_text(text)
        script = 'for n in HTTPS_PROXY https_proxy SSL_CERT_FILE NODE_EXTRA_CA_CERTS npm_config_script_shell PIP_INDEX_URL XDG_CONFIG_HOME COMPOSE_FILE HOSTALIASES REQUESTS_CA_BUNDLE; do eval "v=\\${$n:-unset}"; printf "%s=%s;" "$n" "$v"; done; printf "|%s|%s|%s|%s" "$DEMO_TOKEN" "$QA_NOTE" "$LANG" "$TZ"'
        done = self.exec_("sh", "-c", script, with_secrets=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.rstrip("\n").split("|", 1)[1], "abc|two words|C.UTF-8|UTC")                          # the others, and the locale and the time zone, are exported
        for name in ("HTTPS_PROXY", "https_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "npm_config_script_shell", "PIP_INDEX_URL", "XDG_CONFIG_HOME", "COMPOSE_FILE", "HOSTALIASES", "REQUESTS_CA_BUNDLE"):
            self.assertIn("%s=unset;" % name, done.stdout)
            self.assertIn(name, done.stderr)                                                               # each skipped name is named, on standard error
        self.assertNotIn("proxy.example.test", done.stdout + done.stderr)                                  # never a value
        self.assertNotIn("DEMO_TOKEN", done.stderr)

    def test_exec_with_secrets_skips_a_line_that_is_no_assignment_and_runs_nothing_from_it(self):
        self.push_ok()
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "secrets.env").write_text("DEMO_TOKEN=abc\ntouch %s/marker-one\nBAD;touch %s/marker-two=1\n9X=1\nno_equals\n# a comment\n\nQA_AFTER=ok\n" % (self.home, self.home))
        done = self.exec_("sh", "-c", 'printf "%s|%s" "$DEMO_TOKEN" "$QA_AFTER"', with_secrets=True)
        self.assertEqual((done.returncode, done.stdout.rstrip("\n")), (0, "abc|ok"), done.stderr)
        self.assertEqual([p.name for p in self.home.iterdir() if p.name.startswith("marker")], [])
        self.assertIn("no NAME=value", done.stderr)

    def test_exec_with_secrets_still_needs_the_file_and_still_loads_a_plain_one(self):
        self.push_ok()
        self.assertEqual(self.exec_("true", with_secrets=True).returncode, 98)
        self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", "--yes", env={"DEMO_TOKEN": self.VALUE})
        done = self.exec_("sh", "-c", 'printf %s "$DEMO_TOKEN"', with_secrets=True)
        self.assertEqual((done.returncode, done.stdout.rstrip("\n"), done.stderr), (0, self.VALUE, ""))

    def test_secrets_refuse_a_value_the_strict_env_file_form_cannot_hold_before_anything_is_sent(self):
        for label, value in (("single quote", "demo with 'quote'"), ("only quotes", "'"), ("line break", "first\nsecond"), ("carriage return", "first\rsecond"), ("quoted pair", "'wrapped'")):
            for extra in ((), ("--yes",)):
                done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", *extra, env={"DEMO_TOKEN": value})
                self.assertEqual(done.returncode, 2, (label, extra, done.stderr))
                self.assertIn("DEMO_TOKEN", done.stderr)
                self.assertNotIn(value, done.stdout + done.stderr)
                self.assertEqual((self.spawns, self.pushes), ([], []), label)
        done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN,DEMO_OTHER", "--yes", env={"DEMO_TOKEN": "fine value", "DEMO_OTHER": "no ' good"})
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))                                              # one bad value: nothing of the others goes either

    def test_what_secrets_writes_the_strict_reader_reads_back(self):
        values = {"DEMO_A": "plain", "DEMO_B": "two words", "DEMO_C": "$dollar `ticks` \\ ; & | <>", "DEMO_E": "http://db:5432/demo?x=1&y=2", "DEMO_F": "a=b=c", "DEMO_G": '"double"'}
        done = self.remote("secrets", "--lease", LEASE, "--names", ",".join(values), "--yes", env=values)
        self.assertEqual(done.returncode, 0, done.stderr)
        text = (self.base / "secrets.env").read_text()
        self.assertEqual(envfile.parse(text, strict_quotes=True), values)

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
                   "renter": ("SCW_SECRET_KEY", "scw_access_key"),
                   "proxy": ("HTTPS_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "NO_PROXY", "no_proxy"),               # fw-remote: sec-remote-machines-I2 and M2
                   "trust store": ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"),
                   "package tool": ("npm_config_script_shell", "NPM_CONFIG_REGISTRY", "PIP_INDEX_URL", "pip_require_virtualenv"),
                   "folders and allocator": ("XDG_CONFIG_HOME", "XDG_DATA_DIRS", "MALLOC_CONF", "MALLOC_PERTURB_"),
                   "resolver and libc": ("HOSTALIASES", "LOCALDOMAIN", "RES_OPTIONS", "GCONV_PATH", "NLSPATH"),
                   "compose": ("COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "BUILDKIT_HOST", "BUILDX_BUILDER")}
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


class SecretsEnvFile(RemoteBase):
    """`remote.py secrets --env-file`: the values of a file of the project's `.deep-qa/env/`, in place of the command's environment."""

    def setUp(self):
        super().setUp()
        self.env_dir = self.root / ".deep-qa/env"
        self.env_dir.mkdir()
        self.file = self.env_dir / "pilot.env"

    def write(self, text, name="pilot.env"):
        path = self.env_dir / name
        path.write_text(text)
        return path

    def send(self, *extra, path=None, env=None):
        return self.remote("secrets", "--lease", LEASE, "--env-file", str(path or self.file), *extra, env=env)

    def test_the_values_come_from_the_file_and_never_from_argv_the_environment_or_the_output(self):
        self.write("# local values of a pilot's stack\n\nQA_DB_PASSWORD=plain-demo-one\nQA_NOTE='two words, a $dollar and `ticks`'\nQA_EMPTY=\nQA_URL=http://db:5432/demo\n")
        done = self.send("--yes", env={"QA_DB_PASSWORD": "from-the-environment"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["sent"], ["QA_DB_PASSWORD", "QA_NOTE", "QA_EMPTY", "QA_URL"])
        target = self.base / "secrets.env"
        self.assertEqual(stat.S_IMODE(os.stat(str(target)).st_mode), 0o600)
        self.assertEqual(self.tree(self.base), ["secrets.env"])
        for name, wanted in (("QA_DB_PASSWORD", "plain-demo-one"), ("QA_NOTE", "two words, a $dollar and `ticks`"), ("QA_EMPTY", ""), ("QA_URL", "http://db:5432/demo")):
            loaded = subprocess.run(["/bin/sh", "-c", '. "$0" && printf %s "$' + name + '"', str(target)], capture_output=True, text=True)
            self.assertEqual(loaded.stdout, wanted, name)
        for needle in ("plain-demo-one", "two words", "dollar", "ticks"):
            for argv in self.spawns:
                self.assertFalse([w for w in argv if needle in w], argv)
            self.assertNotIn(needle, done.stdout + done.stderr)
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "secrets", "lease": LEASE, "names": ["QA_DB_PASSWORD", "QA_NOTE", "QA_EMPTY", "QA_URL"]})
        self.assertNotIn(b"plain-demo-one", b"".join(p.read_bytes() for p in (self.root / ".deep-qa").rglob("*") if p.is_file() and p.name != "pilot.env"))

    def test_without_yes_it_prints_the_names_only_and_sends_nothing(self):
        self.write("QA_DB_PASSWORD=plain-demo-one\nQA_FLAG=on\n")
        done = self.send()
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(json.loads(done.stdout)["would_send"], ["QA_DB_PASSWORD", "QA_FLAG"])
        self.assertNotIn("plain-demo-one", done.stdout + done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_names_and_env_file_exclude_each_other_and_one_of_them_is_needed(self):
        self.write("QA_FLAG=on\n")
        both = self.remote("secrets", "--lease", LEASE, "--names", "QA_FLAG", "--env-file", str(self.file), "--yes", env={"QA_FLAG": "x"})
        neither = self.remote("secrets", "--lease", LEASE, "--yes")
        self.assertEqual((both.returncode, neither.returncode), (2, 2))
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_the_file_must_be_a_plain_file_directly_inside_the_env_folder_with_no_link_on_the_path(self):
        self.write("QA_FLAG=on\n")
        (self.env_dir / "sub").mkdir()
        (self.env_dir / "sub/deep.env").write_text("QA_FLAG=on\n")
        os.symlink(str(self.file), str(self.env_dir / "link.env"))
        elsewhere = self.root / "elsewhere.env"
        elsewhere.write_text("QA_FLAG=on\n")
        inside_state = self.root / ".deep-qa/scope.yml"
        inside_state.write_text(SCOPE)
        cases = {"outside the folder": elsewhere, "the scope": inside_state, "a subfolder": self.env_dir / "sub/deep.env", "a link": self.env_dir / "link.env",
                 "a folder": self.env_dir / "sub", "missing": self.env_dir / "gone.env", "dotted": self.env_dir / ".." / "scope.yml"}
        for label, path in cases.items():
            done = self.send("--yes", path=path)
            self.assertEqual(done.returncode, 2, (label, done.stderr))
            self.assertNotIn("Traceback", done.stderr)
        moved = self.root / "moved-env"
        shutil.move(str(self.env_dir), str(moved))
        os.symlink(str(moved), str(self.env_dir))                                                  # `.deep-qa/env` itself is a link: its files are not the project's own
        done = self.send("--yes")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))
        self.assertFalse((self.base / "secrets.env").exists())

    def test_the_same_names_are_refused_as_for_names(self):
        for name in ("DEEP_QA_ANYTHING", "SCW_SECRET_KEY", "PATH", "LD_PRELOAD", "GIT_DIR", "DOCKER_HOST", "SSH_AUTH_SOCK", "PYTHONPATH", "BASH_FUNC_x", lease.SSH_KEY_VAR,
                     "HTTPS_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HOSTALIASES", "XDG_CONFIG_HOME", "COMPOSE_FILE", "npm_config_script_shell", "PIP_INDEX_URL"):
            self.write("QA_FLAG=on\n%s=demo-value-that-must-not-be-echoed\n" % name)
            done = self.send("--yes")
            self.assertEqual(done.returncode, 2, (name, done.stderr))
            self.assertIn(name, done.stderr)
            self.assertNotIn("demo-value-that-must-not-be-echoed", done.stdout + done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_a_production_shaped_value_in_the_file_is_refused_by_name_and_never_echoed(self):
        for label, value in production_values().items():
            self.write("QA_FLAG=on\nQA_THING='%s'\n" % value)
            done = self.send("--yes")
            self.assertEqual(done.returncode, 2, (label, done.stderr))
            self.assertIn("QA_THING", done.stderr)
            self.assertNotIn(value, done.stdout + done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_a_file_may_name_more_than_fifty_variables_up_to_the_file_cap(self):
        self.write("".join("QA_VAR_%03d=v%d\n" % (i, i) for i in range(120)))
        done = self.send("--yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(json.loads(done.stdout)["sent"]), 120)
        self.write("".join("QA_VAR_%03d=v\n" % i for i in range(remote.MAX_ENV_FILE_NAMES)))
        self.assertEqual(self.send("--yes").returncode, 0)
        self.write("".join("QA_VAR_%03d=v\n" % i for i in range(remote.MAX_ENV_FILE_NAMES + 1)))
        self.assertEqual(self.send("--yes").returncode, 2)
        done = self.remote("secrets", "--lease", LEASE, "--names", ",".join("QA_N%02d" % i for i in range(remote.MAX_NAMES + 1)), "--yes", env={"QA_N%02d" % i: "x" for i in range(remote.MAX_NAMES + 1)})
        self.assertEqual(done.returncode, 2)                                                       # `--names` keeps its own, smaller cap
        self.write("QA_BIG=" + "x" * remote.MAX_ENV_FILE_BYTES + "\n")
        self.assertEqual(self.send("--yes").returncode, 2)

    def test_a_malformed_file_is_refused_without_quoting_its_lines(self):
        bad = {"no equals": "QA_FLAG=on\nthis-has-no-equals-DEMO-LINE\n", "bad name": "QA_FLAG=on\n9bad=DEMO-LINE\n", "twice": "QA_FLAG=on\nQA_FLAG=off\n", "empty": "# nothing\n\n",
               "not utf-8": None}
        for label, text in bad.items():
            if text is None:
                self.file.write_bytes(b"QA_FLAG=\xff\xfe\n")
            else:
                self.write(text)
            done = self.send("--yes")
            self.assertEqual(done.returncode, 2, (label, done.stderr))
            self.assertNotIn("DEMO-LINE", done.stdout + done.stderr)
            self.assertNotIn("Traceback", done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_the_file_pilot_env_writes_is_read_back_as_it_was_written(self):
        import pilot_env
        compose = self.root / "docker-compose.yml"
        compose.write_text("services:\n  db:\n    image: postgres:16\n    environment:\n      POSTGRES_PASSWORD: ${QA_DB_PASSWORD}\n  app:\n    image: demo-shop\n    environment:\n      DATABASE_URL: ${QA_DATABASE_URL:-postgres://demo:x@db:5432/shop}\n      GREETING: ${QA_GREETING:-hello world}\n")
        with contextlib.redirect_stdout(io.StringIO()):
            code = pilot_env.main(["--root", str(self.root), "--compose", str(compose)])
        self.assertEqual(code, 0)
        written = {}
        for line in self.file.read_text().splitlines():
            if line and not line.startswith("#"):
                name, _sep, value = line.partition("=")
                written[name] = value.strip("'")
        self.assertTrue(written)
        done = self.send("--yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sorted(json.loads(done.stdout)["sent"]), sorted(written))
        target = self.base / "secrets.env"
        for name, value in written.items():
            loaded = subprocess.run(["/bin/sh", "-c", '. "$0" && printf %s "$' + name + '"', str(target)], capture_output=True, text=True)
            self.assertEqual(loaded.stdout, value, name)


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
        self.assertEqual(done.stdout.splitlines()[1], "***")                                 # the masker never saw the dropped line: what follows it on the stream is hidden whole

    def test_an_escape_sequence_across_the_old_line_boundary_never_appears(self):
        self.role_scope()
        cut = remote.LINE_CAP - 3
        done = self.long_line("x" * cut + "\x1b]52;c;QUFBQUFBQQ==\x07" + "tail\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("QUFBQUFBQQ", done.stdout + done.stderr)
        self.assertNotRegex(done.stdout, "[\x00-\x08\x0b-\x1f\x7f-\x9f]")
        self.assertEqual(done.stdout.count("\n"), 1, done.stdout)

    def test_an_over_long_line_hides_the_rest_of_its_stream(self):                                                  # round 3, finding 4: the masker never sees a dropped line, so it cannot see what that line opened
        self.role_scope()
        text = "api_keys: [" + "x" * (remote.LINE_CAP + 10) + "\nk9k9k9k9\n  \"a\": [\"k9k9k9k8\"]\nplain k9k9k9k7\n\nk9k9k9k6\n"
        done = self.long_line(text)
        self.assertEqual(done.returncode, 0, done.stderr)
        for marker in ("k9k9k9k9", "k9k9k9k8", "k9k9k9k7", "k9k9k9k6", "xxxx"):
            self.assertNotIn(marker, done.stdout + done.stderr)
        self.assertIn("was dropped", done.stdout)
        self.assertEqual(done.stdout.splitlines()[1:], ["***", "  ***", "***", "", "***"], done.stdout)
        plain = self.long_line("y" * (remote.LINE_CAP + 10) + "\nk9k9k9k5\n")                                      # whatever that line was: nothing after it is read against a state that has not seen it
        self.assertNotIn("k9k9k9k5", plain.stdout)

    def test_an_over_long_line_on_standard_error_is_named_as_such(self):
        done = self.exec_("sh", "-c", "head -c %d /dev/zero | tr '\\0' z >&2; echo >&2; echo fine" % (remote.LINE_CAP * 3))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("stderr", done.stderr)
        self.assertNotIn("zzzz", done.stderr)
        self.assertEqual(done.stdout, "fine\n")

    def test_a_line_of_exactly_the_cap_is_dropped_and_the_marker_says_or_more(self):          # readline(LINE_CAP) returns such a line without its newline, so it cannot be told from a longer one
        done = self.long_line("e" * remote.LINE_CAP + "\nnext\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        first = done.stdout.splitlines()[0]
        self.assertIn("was dropped", first)
        self.assertIn("%d bytes or more" % remote.LINE_CAP, first)
        self.assertNotIn("longer than", first)
        self.assertNotIn("eeee", done.stdout)
        done = self.long_line("e" * (remote.LINE_CAP - 1) + "\nnext\n")                        # one byte less is printed whole
        self.assertEqual(done.stdout, "e" * (remote.LINE_CAP - 1) + "\nnext\n")

    def test_lines_up_to_the_cap_are_printed_whole(self):
        edge = "e" * (remote.LINE_CAP - 1)
        done = self.long_line(edge + "\nshort\nno newline at the end")
        self.assertEqual(done.stdout, edge + "\nshort\nno newline at the end\n")

    def test_exec_logs_the_command_name_and_the_exit_code_only(self):
        self.exec_("sh", "-c", "echo hidden-argument-text; exit 3")
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "exec", "lease": LEASE, "command": "sh", "words": 3, "secrets": False, "exit": 3})


class ExecTimeout(RemoteBase):
    """Plan 6, task 11 (A3-T5): `exec --timeout`. The machine runs the command under `timeout -k`, and the controller stops waiting a little later."""

    def setUp(self):
        super().setUp()
        self.push_ok()
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def timed(self, seconds, *command):
        return self.remote("exec", "--lease", LEASE, "--timeout", str(seconds), "--", *command)

    def exec_spawn(self):
        """The command line of the last `exec` ssh call (a cut command is followed by the call that ends what is left of it)."""
        return [spawn[-1] for spawn in self.spawns if "exec -- " in spawn[-1] and "/proc/" not in spawn[-1]][-1]

    def test_exec_wraps_the_command_in_timeout_and_a_cut_command_exits_124_with_the_marker(self):
        done = self.timed(1, "sleep", "5")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("[deep-qa: the command was stopped after 1 s]", done.stderr)
        self.assertIn("exec -- timeout -k 30 1 sleep 5", self.exec_spawn())
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual((notes[-1]["detail"]["exit"], notes[-1]["detail"]["cut"]), (124, True))

    def test_a_command_that_ignores_the_first_signal_is_still_stopped_and_reads_as_cut(self):
        with mock.patch.object(remote, "KILL_AFTER_S", 1):
            done = self.timed(1, "sh", "-c", "trap '' TERM; while :; do sleep 0.2; done")
        self.assertEqual(done.returncode, 124, done.stderr)                                # the machine's 137 (KILL was needed) is a cut command too
        self.assertIn("stopped after 1 s", done.stderr)
        self.assertIn("timeout -k 1 1 sh", self.exec_spawn())

    def test_a_command_that_ends_in_time_keeps_its_own_exit_code_and_no_marker(self):
        done = self.timed(30, "sh", "-c", "echo fine; exit 7")
        self.assertEqual((done.returncode, done.stdout), (7, "fine\n"))
        self.assertNotIn("stopped", done.stderr)
        quick = self.timed(30, "sh", "-c", "exit 124")                                    # a command's own 124 straight away is not a cut one
        self.assertEqual(quick.returncode, 124)
        self.assertNotIn("stopped", quick.stderr)

    def test_the_default_is_an_hour_and_zero_means_no_limit(self):                         # a changed default: before this, exec had no limit
        self.exec_("true")
        self.assertIn("exec -- timeout -k 30 3600 true", self.spawns[-1][-1])
        done = self.timed(0, "true")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.spawns[-1][-1].endswith("; exec -- true"), self.spawns[-1][-1])
        self.assertNotIn("timeout", self.spawns[-1][-1])

    def test_a_timeout_that_is_not_a_whole_number_of_seconds_is_refused(self):
        for bad in ("-1", "abc", "1.5", "", "604801", "99999999999999999999"):
            done = self.timed(bad, "true")
            self.assertEqual(done.returncode, 2, (bad, done.stderr))
        self.assertEqual(self.timed(604800, "true").returncode, 0)

    def test_the_controller_stops_waiting_after_the_limit_and_a_grace_and_says_so(self):
        self.spawn_hook = lambda command: "exec sleep 30" if "exec -- " in command else None          # a machine whose `timeout` never fires
        started = time.monotonic()
        with mock.patch.object(remote, "GRACE_S", 0.5):
            done = self.timed(1, "true")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("this side stopped waiting after", done.stderr)
        self.assertIn("the command may still be running on the machine", done.stderr)           # only this side stopped: the message must not claim that the command was stopped
        self.assertIn("its own --timeout (0 means never)", done.stderr)
        self.assertNotIn("the command was stopped", done.stderr)
        self.assertLess(time.monotonic() - started, 15)
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual((notes[-1]["detail"]["exit"], notes[-1]["detail"]["cut"]), (124, True))

    # ---- the command on the machine is reachable from this side (A1): every `exec` carries an id in its environment, and a command this side gave up on is ended by it

    def detached(self, drop_timeout=True):
        """A machine whose `timeout` never fires and whose ssh session is not the command: ending the local ssh process leaves the command running, as a real ssh does."""
        def hook(command):
            if "exec -- " not in command:
                return None
            return "(%s) & wait" % (command.replace("timeout -k 30 1 ", "") if drop_timeout else command)
        self.spawn_hook = hook

    def leftover(self, pattern):
        return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0

    def test_every_exec_command_carries_an_id_of_its_own_in_its_environment(self):
        first = self.exec_("sh", "-c", 'printf %s "$DEEP_QA_EXEC_ID"').stdout
        second = self.exec_("sh", "-c", 'printf %s "$DEEP_QA_EXEC_ID"').stdout
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertNotEqual(first, second)

    def test_a_command_this_side_gave_up_on_is_ended_on_the_machine(self):
        self.detached()
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.21"], capture_output=True)
        with mock.patch.object(remote, "GRACE_S", 0.5):
            done = self.timed(1, "sleep", "37.21")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("this side stopped waiting after", done.stderr)
        self.assertIn("ended", done.stderr)                                                     # the stop reached it: the message says so instead of "may still be running"
        self.assertNotIn("may still be running", done.stderr)
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.21") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.21"), "the command still runs on the machine")
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertGreaterEqual(notes[-1]["detail"]["ended"], 1)

    def test_a_process_that_left_the_commands_group_is_ended_when_the_timeout_cut_the_command(self):
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.22"], capture_output=True)
        done = self.timed(1, "sh", "-c", "setsid sleep 37.22 & sleep 30")                    # `timeout` ends the command's group; a process in a session of its own is not in it
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("stopped after 1 s", done.stderr)                                         # the machine's own `timeout` cut it: that message is true as it stands
        self.assertIn("left the command's process group", done.stderr)
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.22") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.22"))

    def test_a_tool_started_with_a_scrubbed_environment_is_ended_with_its_parent_when_this_side_gave_up(self):
        self.detached()
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.25"], capture_output=True)
        with mock.patch.object(remote, "GRACE_S", 0.5):
            done = self.timed(1, "sh", "-c", "env -i /bin/sleep 37.25 >/dev/null 2>&1 & wait")                  # a tool runner drops DEEP_QA_*: the sleep holds no id, its parent does; its output goes nowhere, so the test's own run does not wait for it
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("this side stopped waiting after", done.stderr)
        self.assertNotIn("may still be running", done.stderr)
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.25") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.25"), "the tool with the scrubbed environment still runs on the machine")

    def test_a_grandchild_with_a_scrubbed_environment_is_ended_when_the_reader_is_interrupted(self):
        self.detached()
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.26"], capture_output=True)
        real = remote.SPAWN

        class Interrupted:
            def __init__(self, proc):
                self._proc, self._first = proc, True

            def wait(self, timeout=None):
                if self._first:
                    self._first = False
                    time.sleep(0.8)
                    raise SystemExit(143)
                return self._proc.wait(timeout=timeout)

            def __getattr__(self, name):
                return getattr(self._proc, name)

        def spawn(argv, **kwargs):
            proc = real(argv, **kwargs)
            return Interrupted(proc) if "exec -- " in argv[-1] else proc

        with mock.patch.object(remote, "SPAWN", spawn):
            done = self.timed(0, "sh", "-c", "env -i sh -c '/bin/sleep 37.26 >/dev/null 2>&1 & wait' >/dev/null 2>&1 & wait")      # a tool that starts its own helper, both without an id: grandchildren of the command
        self.assertEqual(done.returncode, 143, done.stderr)
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.26") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.26"))

    def test_the_stop_counts_the_scrubbed_descendants_and_leaves_unrelated_processes_alone(self):
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.27"], capture_output=True)
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.28"], capture_output=True)
        parent = subprocess.Popen(["sh", "-c", "env -i /bin/sleep 37.27 & wait"], env={**os.environ, "DEEP_QA_EXEC_ID": "00112233445566ff"})
        self.addCleanup(parent.kill)
        unrelated = subprocess.Popen(["/bin/sleep", "37.28"], env={})
        self.addCleanup(unrelated.kill)
        deadline = time.monotonic() + 5
        while not self.leftover("sleep 37.27") and time.monotonic() < deadline:
            time.sleep(0.1)
        rec = lease.get_record(self.root, LEASE, need_server=True)
        self.assertEqual(remote._stop_exec(self.root, rec, self.environ, "00112233445566ff"), 2)     # the id-holder and its scrubbed child
        self.assertIsNotNone(parent.wait(timeout=10))
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.27") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.27"))
        self.assertIsNone(unrelated.poll())

    def test_a_command_that_ends_by_itself_costs_no_second_call(self):
        self.timed(30, "true")
        self.assertEqual(len([s for s in self.spawns if "/proc" in s[-1]]), 0)

    def test_an_interrupted_exec_ends_the_command_on_the_machine_before_it_leaves(self):
        self.detached()
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.23"], capture_output=True)
        real = remote.SPAWN

        class Interrupted:
            """The ssh process, whose first wait is the controller being told to stop (a caller's timeout: SIGTERM, which `cmdkit.unwind_on_signals` turns into `SystemExit(143)`)."""

            def __init__(self, proc):
                self._proc, self._first = proc, True

            def wait(self, timeout=None):
                if self._first:
                    self._first = False
                    time.sleep(0.8)                                                           # the command is up by now
                    raise SystemExit(143)
                return self._proc.wait(timeout=timeout)

            def __getattr__(self, name):
                return getattr(self._proc, name)

        def spawn(argv, **kwargs):
            proc = real(argv, **kwargs)
            return Interrupted(proc) if "exec -- " in argv[-1] else proc

        with mock.patch.object(remote, "SPAWN", spawn):
            done = self.timed(0, "sleep", "37.23")
        self.assertEqual(done.returncode, 143, done.stderr)
        deadline = time.monotonic() + 10
        while self.leftover("sleep 37.23") and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.leftover("sleep 37.23"))

    def test_the_stop_ends_only_the_commands_that_carry_its_id(self):
        self.addCleanup(subprocess.run, ["pkill", "-f", "sleep 37.24"], capture_output=True)
        other = subprocess.Popen(["sleep", "37.24"], env={**os.environ, "DEEP_QA_EXEC_ID": "0123456789abcdef"})
        self.addCleanup(other.kill)
        rec = lease.get_record(self.root, LEASE, need_server=True)
        self.assertEqual(remote._stop_exec(self.root, rec, self.environ, "fedcba9876543210"), 0)
        self.assertIsNone(other.poll())                                                         # another id: left alone
        self.assertEqual(remote._stop_exec(self.root, rec, self.environ, "0123456789abcdef"), 1)
        self.assertIsNotNone(other.wait(timeout=10))

    # ---- `exec` runs no shell (A2)

    def test_a_word_that_looks_like_shell_syntax_gets_one_note_and_nothing_else_changes(self):
        for word in ("dir/*", "a?b", "x>out", "<in", "a|b", "a;b"):
            done = self.exec_("printf", "<%s>", word)
            self.assertEqual(done.returncode, 0, (word, done.stderr))
            self.assertEqual(done.stdout, "<%s>\n" % word, word)                                # the word still reaches the program as it is
            self.assertEqual(done.stderr.count("exec runs no shell"), 1, (word, done.stderr))
            self.assertIn("sh -c '...'", done.stderr)
        both = self.exec_("printf", "%s%s", "a*", "b|c")
        self.assertEqual(both.stderr.count("exec runs no shell"), 1, "one note per call, however many words")
        after = self.exec_("printf", "%s%s", "-c", "x;y")                                       # a word that follows `-c` is a script for the program: no note, even for a program that is not a shell
        self.assertNotIn("exec runs no shell", after.stderr)
        late = self.exec_("sh", "-c", "true", "a*b")                                             # an argument of the script (`$0`, `$1`) is not a script
        self.assertEqual(late.stderr.count("exec runs no shell"), 1, late.stderr)

    def test_plain_words_and_a_shell_that_is_asked_to_run_a_script_get_no_note(self):
        for words in (("printf", "%s", "plain-word_1.2"), ("sh", "-c", "ls *.txt | wc -l; true"), ("bash", "-c", "echo a > /dev/null"), ("python3", "-c", "print(1); print(2)"),
                      ("sh", "-ec", "true; true"), ("sed", "-e", "s/a;b/c|d/", "/dev/null")):
            done = self.exec_(*words)
            self.assertNotIn("exec runs no shell", done.stderr, words)


class ExecNote(RemoteBase):
    """The note `the scope names ${NAME} but it is not set` is printed on the machine only when `--with-secrets` was given, and never by the controller."""
    SNIPPET = ("import os, sys; sys.path[:0] = [sys.argv[1] + '/skills/deep-qa/scripts', sys.argv[1] + '/skills/qa-guard/scripts']; "
               "import secrets_scrub; secrets_scrub.values_for(os.getcwd()); print('done')")
    SCOPE = SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n"

    def setUp(self):
        super().setUp()
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(self.SCOPE)
        self.push_ok("--state")
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def test_exec_prints_no_unset_note_without_secrets_and_one_note_with_secrets_when_a_name_is_unset(self):
        plain = self.exec_("python3", "-c", self.SNIPPET, "{PLUGIN}")
        self.assertEqual((plain.returncode, plain.stdout), (0, "done\n"), plain.stderr)
        self.assertEqual(plain.stderr, "", plain.stderr)                                    # not from the machine, and not from the controller either
        sent = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_OTHER", "--yes", env={"DEMO_OTHER": "plain-value-1"})
        self.assertEqual(sent.returncode, 0, sent.stderr)
        secrets_scrub.clear_cache()
        loaded = self.exec_("python3", "-c", self.SNIPPET, "{PLUGIN}", with_secrets=True)
        self.assertEqual((loaded.returncode, loaded.stdout), (0, "done\n"), loaded.stderr)
        lines = loaded.stderr.splitlines()
        self.assertEqual(lines, ["secrets_scrub: the scope names ${DEMO_ROLE_SECRET}, ${DEMO_ROLE_USER} but they are not set: their value is not hidden"])      # once, whole (the names are sorted)

    def test_a_name_that_is_set_on_the_lease_is_not_named(self):
        sent = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_ROLE_USER,DEMO_ROLE_SECRET", "--yes",
                           env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": "demo-role-secret-value-1234"})
        self.assertEqual(sent.returncode, 0, sent.stderr)
        secrets_scrub.clear_cache()
        loaded = self.exec_("python3", "-c", self.SNIPPET, "{PLUGIN}", with_secrets=True)
        self.assertEqual((loaded.returncode, loaded.stderr), (0, ""))

    def test_a_line_that_looks_like_the_note_but_names_anything_else_is_masked_as_before(self):
        done = self.exec_("sh", "-c", "echo 'secrets_scrub: the scope names ${X} but it is not set: password hunter2-demo-value is not hidden'")
        self.assertNotIn("hunter2-demo-value", done.stdout)


class ExecJson(RemoteBase):
    """Gaps 80 and 81 of the second pilot run: what a command prints is JSON after the scrub when it was JSON before."""
    DOC = FIXTURES / "remote/openapi-demo.json"

    def setUp(self):
        super().setUp()
        self.push_ok()

    def test_exec_output_of_a_json_document_with_sensitive_looking_keys_is_still_valid_json(self):
        (self.home / "served.json").write_bytes(self.DOC.read_bytes())
        done = self.exec_("cat", str(self.home / "served.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        original = json.loads(self.DOC.read_text())
        self.assertEqual(shown["security"], original["security"])                                   # `bearerAuth: []` holds nothing: it is kept
        self.assertEqual(shown["components"], {"securitySchemes": {"bearerAuth": {"type": "***", "scheme": "***"}}})          # everything under a secret-named key is hidden, over the lines of the document
        self.assertEqual(shown["x-limits"], original["x-limits"])                                   # numbers, true and null are kept
        self.assertEqual(shown["x-checks"], original["x-checks"])                                   # `check_name: status` is a check
        want = json.loads(self.DOC.read_text())
        want["components"]["securitySchemes"]["bearerAuth"] = {"type": "***", "scheme": "***"}
        want["info"]["description"] = "Every call needs the header Authorization: ***"
        want["paths"]["/notes/{id}"]["get"]["responses"]["200"]["content"]["application/json"]["example"]["api_key"] = "***"
        self.assertEqual(shown, want)                                                                  # the document the command printed: its two secrets and what is under `bearerAuth` are hidden
        self.assertNotIn("demo-bearer-value-abc123", done.stdout)
        self.assertNotIn("demo-key-value-1234", done.stdout)
        self.assertIn('"token_budget": 12000', done.stdout)

    def test_a_candidate_file_whose_routes_end_in_a_colon_is_valid_json_with_its_routes_and_hides_what_is_secret(self):    # gap 80: seen through `exec -- cat`, as the pilot saw it
        (self.home / "dast-zap.json").write_bytes((FIXTURES / "remote/candidates-colon.json").read_bytes())
        done = self.exec_("cat", str(self.home / "dast-zap.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        original = json.loads((FIXTURES / "remote/candidates-colon.json").read_text())
        self.assertEqual([c["route"] for c in shown["candidates"]], ["GET /api/session:", "GET /api/auth:"])
        for got, want in zip(shown["candidates"], original["candidates"]):                          # `session:|-` reads as a name and a value in text: the string is masked after the colon, and is still a string
            self.assertEqual(got["signature"].rstrip("*|-"), want["signature"].rstrip("|-"))
        self.assertEqual([c["location"] for c in shown["candidates"]], [c["location"] for c in original["candidates"]])
        self.assertEqual(shown["candidates"][0]["token_budget"], 12000)
        self.assertEqual(shown["candidates"][0]["evidence"], {"cookies": [{"name": "***", "value": "***"}]})        # a list of records under a secret-named key, over the lines of the document
        self.assertEqual(shown["candidates"][1]["api_keys"], ["***", "***"])
        for leaked in ("demo-cookie-value", "demo-key-aaaa", "demo-key-bbbb"):
            self.assertNotIn(leaked, done.stdout)

    def test_a_pretty_printed_list_of_secrets_is_hidden_line_by_line_and_the_lines_after_it_are_not(self):         # review of T5, Critical 2
        document = {"api_keys": ["sk-demo-aaaa1111", "sk-demo-bbbb2222"], "auth": {"token_list": ["tok-demo-1111"]}, "after": ["plain"], "token_budget": 7}
        (self.home / "doc.json").write_text(json.dumps(document, indent=2) + "\nplain tail\n" + json.dumps({"x": ["still-plain"]}) + "\n")
        done = self.exec_("cat", str(self.home / "doc.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("sk-demo", done.stdout)
        self.assertNotIn("tok-demo", done.stdout)
        head, tail = done.stdout.split("\nplain tail\n")
        self.assertEqual(json.loads(head), {"api_keys": ["***", "***"], "auth": {"token_list": ["***"]}, "after": ["plain"], "token_budget": 7})
        self.assertEqual(json.loads(tail), {"x": ["still-plain"]})

    PROBES = (
        ('tokens: [\n  "k1k1k1k1",\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        ('api_keys: [\n  "k1k1k1k1"\n]', ("k1k1",)),
        ('secret = {\n "user": "bobbob",\n "pw": "hunter2hunter2"\n}', ("bobbob", "hunter2")),
        ("session cookies: " + json.dumps([{"name": "sidsid", "value": "s3cr3tvalue"}], indent=2), ("sidsid", "s3cr3tvalue")),
        ('"api_keys": [ // secrets\n  "k1k1k1k1",\n  "k2k2k2k2"\n],', ("k1k1", "k2k2")),
        ('"api_keys": [ <- list\n  "k1k1k1k1"\n]', ("k1k1",)),
    )

    def test_a_text_line_that_opens_a_secret_named_bracket_hides_the_lines_after_it_under_exec(self):      # re-review of T5, C-A
        for index, (opener, secrets) in enumerate(self.PROBES):
            (self.home / "probe.txt").write_text(opener + "\nafter: plain line\n" + json.dumps({"x": "plain"}) + "\n")
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            for leaked in secrets:
                self.assertNotIn(leaked, done.stdout, index)
            self.assertTrue(done.stdout.endswith('\nafter: plain line\n{"x": "plain"}\n'), (index, done.stdout))

    OPENERS = (
        ('secret = {\n  color: #fff, list: [\n    "k1k1k1k1"\n  ]\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        ('secret = {\n  url: http://x, list: [\n    "k1k1k1k1"\n  ]\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        ('secret = {\n  it\'s: [\n    "k1k1k1k1"\n  ]\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        ('api_keys: [\n  it\'s here [\n  "k1k1k1k1"\n  ]\n  "k2k2k2k2"\n]', ("k1k1", "k2k2")),
        ('secret = {\n  /* keep */ list: [\n    "k1k1k1k1"\n  ]\n  "pw": "hunter2hunter2"\n}', ("k1k1", "hunter2")),
        ('api_keys: [\n  note "[x]" here\n  "k1k1k1k1"\n]', ("k1k1",)),
    )

    def test_an_opener_behind_a_comment_a_colour_a_url_or_an_apostrophe_still_opens_a_level_under_exec(self):      # re-review of T5 round 2
        for index, (document, secrets) in enumerate(self.OPENERS):
            (self.home / "probe.txt").write_text(document + "\n")
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            for leaked in secrets:
                self.assertNotIn(leaked, done.stdout, (index, done.stdout))

    CARRIED = (                                                                                          # re-review of T5 round 3: a quote left open on the line that opens a secret-named bracket
        ("api_keys: [ it's\n  foo ]\n  \"k2k2k2k2\"\n]", ("k2k2",)),
        ("secret = { don't\n  a: [\n  b ]\n  c ]\n  pw: hunter2hunter2\n}", ("hunter2",)),
        ('"api_keys": [ // we don\'t log\n  x ]\n  "k2k2k2k2"\n]', ("k2k2",)),
        ('secret = { "\n  x ]\n  pw: hunter2hunter2\n}', ("hunter2",)),
        ('secret = { "\n  y }\n  "pw": "hunter2hunter2"\n}', ("hunter2",)),
        ("tokens: [ // don't\n  x ]\n  \"k2k2k2k2\"\n]", ("k2k2",)),
        ("tokens: [ // don't\n]\n  pw: hunter2hunter2\n}", ("hunter2",)),
    )

    def test_an_open_quote_on_the_opener_line_is_carried_under_exec(self):
        for index, (document, secrets) in enumerate(self.CARRIED):
            (self.home / "probe.txt").write_text(document + "\nafter: plain line\n")
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            for leaked in secrets:
                self.assertNotIn(leaked, done.stdout, (index, done.stdout))

    def test_a_hidden_line_prints_one_mask_not_two_under_exec(self):
        for document, want in (("api_keys: [ it's\n  foo\n  bar baz\n  qux\n", "api_keys: ***\n  ***\n  ***\n  ***\n"),                 # the quote is carried from the opener line
                               ("api_keys: [\n  it's here\n  foo\n  bar baz\n", "api_keys: ***\n  ***\n  ***\n  ***\n")):               # the quote is carried from a hidden line
            (self.home / "probe.txt").write_text(document)
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.stdout, want)

    def test_a_continued_closing_line_hides_the_next_line_under_exec(self):
        for index, (document, tail) in enumerate((
                ("api_keys: [\n  \"a\"\n]\\\n  pw: hunter2hunter2\nplain\n", "plain\n"),
                ("api_keys: [\n  foo\n  x ] // done \\\n  pw: hunter2hunter2\nplain\n", "plain\n"),
                ("api_keys: [\n  foo\n]\\\n  a \\\n  pw: hunter2hunter2\nplain\n", "plain\n"),
                ("api_keys: [ x ]\\\n  pw: hunter2hunter2\nplain\n", "plain\n"),
                ("api_keys: [\n  foo\n]\\\\\n  visible: yes\nplain\n", "  visible: yes\nplain\n"))):
            (self.home / "probe.txt").write_text(document)
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn("hunter2hunter2", done.stdout, (index, done.stdout))
            self.assertTrue(done.stdout.endswith("\n" + tail), (index, done.stdout))

    T5C = (                                                                                              # T5c: `mask_text` hides each marker; two classes that printed it
        ("curl -sb \\\na=Zq9z\nplain\n", ("Zq9z",), "plain\n"), ("-sb Zq1z\\\nsid=abc\nplain\n", ("Zq1z", "sid=abc"), "plain\n"), ("curl -Lsb \\\na=Zq9z\nplain\n", ("Zq9z",), "plain\n"),
        ("db_auth_check: pass Zq1z\nplain\n", ("Zq1z",), "plain\n"), ("session_check: ok Zq1z\nplain\n", ("Zq1z",), "plain\n"), ("cookie_check: passed; Zq1z\nplain\n", ("Zq1z",), "plain\n"),
        ("my_auth: pass\\\nZq0z\nplain\n", ("Zq0z",), "plain\n"), ("object_level_authorization: passed\nplain\n", (), "object_level_authorization: passed\nplain\n"),
    )

    def test_a_grouped_cookie_flag_before_a_backslash_and_a_check_name_with_a_tail_are_hidden_under_exec(self):          # T5c, both classes
        for index, (document, markers, tail) in enumerate(self.T5C):
            for ending in ("\n", "\r\n"):
                text = document.replace("\n", ending)
                (self.home / "probe.txt").write_bytes(text.encode())
                done = self.exec_("cat", str(self.home / "probe.txt"))
                self.assertEqual(done.returncode, 0, done.stderr)
                for marker in markers:
                    if marker not in mask_text(text):                                                       # CRLF: the text masker keeps some of them, and so may the output
                        self.assertNotIn(marker, done.stdout, (index, ending, done.stdout))
                self.assertTrue(done.stdout.replace("\r", "").endswith(tail), (index, ending, done.stdout))

    def test_a_continued_line_outside_a_bracket_counts_its_own_openers_under_exec(self):
        for index, (document, secret) in enumerate((
                ('token=\\\n"api_keys": [\n  "k2k2k2k2"\n]\nplain\n', "k2k2k2k2"),
                ("TOKEN=\\\n'secret': {\n  \"pw\": \"hunter2hunter2\"\n}\nplain\n", "hunter2hunter2"),
                ("api_keys: [\n  \"a\"\n]\\\nsecret = {\n  pw: hunter2hunter2\n}\nplain\n", "hunter2hunter2"),
                ('api_keys: [\n]\\\napi_keys: [\n  "k2k2k2k2"\n]\nplain\n', "k2k2k2k2"))):
            (self.home / "probe.txt").write_text(document)
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn(secret, done.stdout, (index, done.stdout))                    # a continued line that opens a bracket hides what follows (fix round 2)

    def test_a_state_that_may_differ_from_the_base_hides_the_rest_of_the_output_under_exec(self):          # fix round 2 of T5b
        for index, (document, marker) in enumerate((
                ("{\ntoken: abc\\\n  it's\nsecret: [ ' ]\nhunter2hunter2\n", "hunter2hunter2"),
                ("TOKEN=\\\n{\n] \"\nsecret = { \"\n]]\nhunter2hunter2\n", "hunter2hunter2"),
                ("api_keys: [ Zq0x646Y\n] 'Zq1x871Y\napi_keys: [ it's ]Zq2x517Y\nname: Zq6x444Y\n", "Zq6x444Y"),
                ("secret = {\n  { \"pw\": \"Zq3x159Y\" }\n]  \"Zq4x921Y\nsecret = [ \" ]Zq7x711Y\n  pw: Zq8x508Y\n", "Zq8x508Y"),
                ("Authorization: Bearer abc123abc123\\\n#fff hunter2hunter2\n", "hunter2hunter2"))):
            (self.home / "probe.txt").write_text(document)
            done = self.exec_("cat", str(self.home / "probe.txt"))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn(marker, done.stdout, (index, done.stdout))

    def test_a_credential_that_swallows_the_closer_keeps_the_entry_open_under_exec(self):                          # round 3, finding 1
        document = "".join(line + "\n" for line in ("secret: [", "Bearer x]", "k9k9k9k9", "plain", "  \"a\": [\"k9k9k9k8\"]", "tail k9k9k9k7"))
        (self.home / "probe.txt").write_text(document)
        done = self.exec_("cat", str(self.home / "probe.txt"))
        self.assertEqual(done.returncode, 0, done.stderr)
        for marker in ("k9k9k9k9", "k9k9k9k8", "k9k9k9k7"):
            self.assertNotIn(marker, done.stdout)
        (self.home / "probe.txt").write_text("secret: [\n  -u user:pass]\nk9k9k9k9\n")
        self.assertNotIn("k9k9k9k9", self.exec_("cat", str(self.home / "probe.txt")).stdout)

    def test_a_line_that_ends_in_a_scheme_word_hides_the_first_token_of_the_next_line_under_exec(self):            # round 3, finding 3
        (self.home / "probe.txt").write_text("x: Bearer \n\n  k9k9k9k9 z\nk9k9k9k8\nsecret: [\nBasic\nk9k9k9k7]\nk9k9k9k6\n")
        done = self.exec_("cat", str(self.home / "probe.txt"))
        self.assertEqual(done.returncode, 0, done.stderr)
        for marker in ("k9k9k9k9", "k9k9k9k7", "k9k9k9k6"):
            self.assertNotIn(marker, done.stdout)

    def test_an_authorization_value_is_hidden_to_the_end_of_the_line_under_exec(self):                          # fix round 2 addendum of T5b
        document = ("Authorization: Bearer abcdef1234 = k9k9k9k9\nProxy-Authorization = Basic abcdef1234 k9k9k9k9\nAuthorization=Bearer = k9k9k9k9\n"
                    "authorization:Bearer abcdef1234 ; k9k9k9k9\nplain\n")
        (self.home / "probe.txt").write_text(document)
        done = self.exec_("cat", str(self.home / "probe.txt"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("k9k9k9k9", done.stdout, done.stdout)
        self.assertTrue(done.stdout.endswith("\nplain\n"), done.stdout)

    def test_a_known_number_inside_a_secret_named_array_keeps_the_array_open_under_exec(self):               # re-review of T5, M-A
        state.init_state(self.root)
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n")
        (self.home / "list.json").write_text('{\n  "token_list": [482913,\n    "k1k1k1k1"\n  ],\n  "note": "plain"\n}\n')
        done = self.exec_("cat", str(self.home / "list.json"), env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": "482913"})
        self.assertNotIn("482913", done.stdout)
        self.assertNotIn("k1k1", done.stdout)
        self.assertIn('"note": "plain"', done.stdout)

    def test_a_text_line_with_a_numeric_secret_is_still_masked(self):                                   # review of T5, Critical 3
        done = self.exec_("sh", "-c", "echo 'export TOKEN=12345678901234'; echo 'TOKEN_BUDGET=8000000'; echo '\"token_budget\": 8000000,'")
        self.assertEqual(done.stdout, 'export TOKEN=***\nTOKEN_BUDGET=***\n"token_budget": 8000000,\n')
        single = self.exec_("sh", "-c", "echo \"{'token': 12345678901234, 'x': 1}\"")
        self.assertEqual(single.stdout, "{'token': ***, 'x': 1}\n")

    def test_plan_show_stays_valid_json_when_a_budget_is_set(self):
        script = "{PLUGIN}/skills/deep-qa/scripts/state.py"
        self.assertEqual(self.exec_("python3", script, "init").returncode, 0)
        made = self.exec_("python3", script, "new-run", "--mode", "quick")
        self.assertEqual(made.returncode, 0, made.stderr)
        run_id = json.loads(made.stdout)["run_id"]
        done = self.exec_("python3", script, "plan", "show", "--run", run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        plan = json.loads(done.stdout)
        self.assertEqual(plan["run_id"], run_id)
        self.assertIsInstance(plan["token_budget"], int)
        self.assertGreater(plan["token_budget"], 0)

    def test_a_secret_value_inside_a_json_string_is_still_masked_and_the_line_stays_json(self):
        state.init_state(self.root)
        value = "demo-role-secret-value-1234"
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n")
        document = json.dumps({"note": "login with %s now" % value, "count": 3, "route": "/api/session:", "ok": True})
        (self.home / "line.json").write_text(document + "\n")
        done = self.exec_("cat", str(self.home / "line.json"), env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": value})
        self.assertNotIn(value, done.stdout)
        self.assertEqual(json.loads(done.stdout), {"note": "login with *** now", "count": 3, "route": "/api/session:", "ok": True})

    def test_a_line_over_the_cap_prints_the_marker_that_names_get(self):
        (self.home / "big.json").write_text(json.dumps({"rows": ["x" * 10] * 9000}))
        self.assertGreater((self.home / "big.json").stat().st_size, 100000)
        done = self.exec_("cat", str(self.home / "big.json"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("remote.py get", done.stdout)
        self.assertNotIn("xxxxxxxx", done.stdout)
        self.assertEqual(done.stdout.count("\n"), 1)


class ExecBrokenPipe(RemoteBase):
    def setUp(self):
        super().setUp()
        self.push_ok()

    def test_a_broken_pipe_on_standard_output_ends_quietly_with_141(self):
        class Closed(io.TextIOBase):
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        err = io.StringIO()
        started = time.monotonic()
        with mock.patch.dict(os.environ, self.environ), mock.patch.object(sys, "stdout", Closed()), mock.patch.object(sys, "stderr", err):
            code = remote.main(["--root", str(self.root), "exec", "--lease", LEASE, "--", "yes"])
        self.assertEqual(code, 141)
        self.assertEqual(err.getvalue(), "")                                                 # no traceback and no word
        self.assertLess(time.monotonic() - started, 20)                                      # `yes` never ends by itself: the command was stopped


class PutGet(RemoteBase):
    """`put` sends one small plain file into `.deep-qa/inputs/` of the remote project, and `get` brings one file of a run folder or of `inputs/` back: the two ways a document crosses."""

    def setUp(self):
        super().setUp()
        self.push_ok()
        self.project = self.base / "project"
        self.run = ".deep-qa/runs/%s" % self.run_id
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def put(self, local, name, env=None):
        return self.remote("put", "--lease", LEASE, "--file", str(local), "--to", name, env=env)

    def get(self, path, *extra):
        return self.remote("get", "--lease", LEASE, "--path", path, *extra)

    def landed(self):
        folder = self.project / ".deep-qa/inputs"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def files(self):
        folder = self.root / ".deep-qa/remote" / LEASE / "files"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    # ---- put

    def test_put_sends_a_small_plain_file_at_mode_0600_and_refuses_a_link_a_big_file_the_env_folder_and_a_secret_shape(self):
        source = self.root / "notes.json"
        body = b'{"openapi": "3.0.3", "token_budget": 5}\n'
        source.write_bytes(body)
        done = self.put(source, "notes.json")
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown, {"lease": LEASE, "path": ".deep-qa/inputs/notes.json", "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
        target = self.project / ".deep-qa/inputs/notes.json"
        self.assertEqual(target.read_bytes(), body)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
        self.assertFalse([w for argv in self.spawns for w in argv if "openapi" in w])                       # the content travelled on standard input, never in an argument
        notes = [e for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1]["detail"], {"remote": "put", "lease": LEASE, "name": "notes.json", "bytes": len(body)})
        source.write_bytes(b"{}\n")                                                                          # the same name again replaces the file
        self.assertEqual(self.put(source, "notes.json").returncode, 0)
        self.assertEqual(target.read_bytes(), b"{}\n")
        before = len(self.spawns)
        (self.root / "link.json").symlink_to(source)
        big = self.root / "big.bin"
        big.write_bytes(b"a" * (remote.MAX_PUT_BYTES + 1))
        exact = self.root / "exact.bin"
        exact.write_bytes(b"a" * remote.MAX_PUT_BYTES)
        env_file = self.root / ".deep-qa/env/pilot.txt"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("A=b\n")
        env_link = self.root / "viaenv.txt"
        env_link.symlink_to(env_file)
        stripe = production_values()["stripe"]
        secret = self.root / "secret.txt"
        secret.write_text("key=%s\n" % stripe)
        for local in (self.root / "link.json", big, env_file, env_link, secret, self.root, self.root / "missing.json"):
            refused = self.put(local, "x.json")
            self.assertEqual(refused.returncode, 2, (str(local), refused.stderr))
            self.assertNotIn(stripe, refused.stdout + refused.stderr)
        self.assertEqual(len(self.spawns), before)                                                           # every one of them was refused before anything was sent
        self.assertEqual(self.landed(), ["notes.json"])
        accepted = self.put(exact, "exact.bin")                                                              # one MiB exactly is allowed
        self.assertEqual(accepted.returncode, 0, accepted.stderr)

    def test_put_confines_the_file_to_the_project_under_test(self):                                    # fw-remote: sec-remote-machines-M1
        outside = Path(tempfile.mkdtemp(prefix="put-outside-"))
        self.addCleanup(shutil.rmtree, str(outside), True)
        (outside / "netrc").write_text("machine example.com login jane password demo-pass-0001\n")
        (outside / "plain.json").write_text("{}\n")
        inside = self.root / "specs"
        inside.mkdir()
        (inside / "spec.json").write_text("{}\n")
        before = len(self.spawns)
        for local in (outside / "netrc", outside / "plain.json"):
            refused = self.put(local, "x.json")
            self.assertEqual(refused.returncode, 2, (str(local), refused.stderr))
            self.assertIn("project under test", refused.stderr)
            self.assertNotIn("demo-pass-0001", refused.stdout + refused.stderr)
        (self.root / "viaparent.json").write_text("{}\n")
        refused = self.put(self.root / "specs" / ".." / ".." / outside.name / "plain.json", "x.json")      # a `..` that leaves the project
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertEqual(len(self.spawns), before)                                                           # refused before anything was sent
        self.assertEqual(self.put(inside / "spec.json", "spec.json").returncode, 0)                          # a file below a folder of the project is fine

    def test_put_refuses_a_path_with_a_git_component_anywhere(self):                                    # rr-lease L3: `.git/config` may hold a remote URL with a token
        git = self.root / ".git"
        git.mkdir(exist_ok=True)                                                                            # the project is a git work tree already
        with open(str(git / "config"), "a", encoding="utf-8") as handle:
            handle.write('[remote "origin"]\n\turl = https://jane:demo-pass-0001@example.com/repo.git\n')
        nested = self.root / "vendor" / "lib" / ".git"
        nested.mkdir(parents=True)
        (nested / "config").write_text("[core]\n\tbare = false\n")
        (self.root / "viagit").symlink_to(git)                                                              # a folder that is a link to .git: its target is what counts
        (self.root / ".gitignore").write_text("node_modules/\n")
        (self.root / ".github").mkdir()
        (self.root / ".github" / "ci.yml").write_text("name: demo\n")
        before = len(self.spawns)
        for local in (git / "config", nested / "config", self.root / "viagit" / "config", self.root / "vendor" / ".." / ".git" / "config"):
            refused = self.put(local, "x.json")
            self.assertEqual(refused.returncode, 2, (str(local), refused.stderr))
            self.assertIn(".git", refused.stderr)
            self.assertNotIn("demo-pass-0001", refused.stdout + refused.stderr)
        self.assertEqual(len(self.spawns), before)                                                           # refused before anything was sent
        for fine in (self.root / ".gitignore", self.root / ".github" / "ci.yml"):                            # a name that only starts with `.git` is no git folder
            self.assertEqual(self.put(fine, "ok.txt").returncode, 0, str(fine))

    def test_put_refuses_a_name_that_is_not_one_plain_file_name_and_text_that_holds_a_project_secret(self):
        source = self.root / "ok.txt"
        source.write_text("hello\n")
        for name in ("../x", "a/b", ".hidden", "", "x" * 101, "a b", "a\nb", "-x", "/abs", "..", "."):
            done = self.put(source, name)
            self.assertEqual(done.returncode, 2, (name, done.stderr))
        self.assertEqual(self.landed(), [])
        state.init_state(self.root)
        value = "demo-role-secret-value-1234"
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE + "roles:\n  - name: admin\n    username: ${DEMO_ROLE_USER}\n    secret: ${DEMO_ROLE_SECRET}\n")
        holds = self.root / "holds.txt"
        holds.write_text("the password is %s ok\n" % value)
        done = self.put(holds, "holds.txt", env={"DEMO_ROLE_USER": "demo-user-name", "DEMO_ROLE_SECRET": value})
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertNotIn(value, done.stdout + done.stderr)
        self.assertEqual(self.landed(), [])

    def test_put_refuses_a_name_that_is_a_folder_in_inputs(self):
        folder = self.project / ".deep-qa/inputs/dirname"
        folder.mkdir(parents=True)
        (folder / "inside.txt").write_text("kept\n")
        source = self.root / "ok.txt"
        source.write_text("hello\n")
        done = self.put(source, "dirname")
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("putting the file failed", done.stderr)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["inside.txt"])                           # nothing was moved into the folder, and no temp file is left
        self.assertEqual((folder / "inside.txt").read_text(), "kept\n")
        self.assertEqual(self.landed(), ["dirname"])

    def test_put_into_a_lease_that_is_deleted_is_refused(self):
        source = self.root / "ok.txt"
        source.write_text("hello\n")
        self.set_lease(deleted_at="2026-12-18T11:00:00Z")
        self.assertEqual(self.put(source, "ok.txt").returncode, 4)

    # ---- get

    def make(self, relative, data=b"{}\n"):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_get_fetches_only_under_runs_or_inputs_refuses_other_paths_links_and_big_files_and_keeps_json_unchanged(self):
        served = json.dumps({"token_budget": 12000, "api_key": "demo-key-value-1234", "route": "/api/session:"}, indent=1).encode()
        self.make(self.run + "/api/served.json", served)
        done = self.get(self.run + "/api/served.json")
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        target = self.root / ".deep-qa/remote" / LEASE / "files/served.json"
        self.assertEqual(shown, {"lease": LEASE, "path": ".deep-qa/remote/%s/files/served.json" % LEASE, "bytes": len(served), "sha256": hashlib.sha256(served).hexdigest()})
        self.assertEqual(target.read_bytes(), served)                                                        # the served bytes: not masked again, so the JSON is the document
        self.assertEqual(stat.S_IMODE(target.stat().st_mode) & 0o077, 0)
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
        again = self.get(self.run + "/api/served.json", "--out", "renamed.json")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.files(), ["renamed.json", "served.json"])
        self.make(".deep-qa/inputs/in.txt", b"input\n")
        self.assertEqual(self.get(".deep-qa/inputs/in.txt").returncode, 0)
        self.assertEqual((self.root / ".deep-qa/remote" / LEASE / "files/in.txt").read_bytes(), b"input\n")
        outside = self.make("app.txt", b"x")
        self.make(".deep-qa/scope.yml", b"x")
        self.make(".deep-qa/env/pilot.env", b"A=1\n")
        self.make(".deep-qa/approvals/grant", b"x")
        before = len(self.spawns)
        for path in ("app.py", ".deep-qa/scope.yml", ".deep-qa/env/pilot.env", ".deep-qa/approvals/grant", "../secrets.env", ".deep-qa/runs/%s/../../scope.yml" % self.run_id, "/etc/passwd",
                     self.run + "/../../scope.yml", ".deep-qa/runs", ".deep-qa/runs/", ".deep-qa/runs/not-a-run/x.json", ".deep-qa/inputs", ".deep-qa/inputs/", "", ".deep-qa/inputs//in.txt",
                     self.run + "/a b.json", self.run + "/-x", ".deep-qa/inputs/." , "x" * 3000):
            refused = self.get(path)
            self.assertEqual(refused.returncode, 2, (path, refused.stderr))
        self.assertEqual(len(self.spawns), before)                                                           # refused here, before the machine was asked
        self.assertEqual(self.files(), ["in.txt", "renamed.json", "served.json"])
        for out in ("../x", "a/b", ".h", "", "x" * 101, "a b"):
            self.assertEqual(self.get(self.run + "/api/served.json", "--out", out).returncode, 2, out)
        self.assertEqual(outside.read_bytes(), b"x")

    def test_get_refuses_any_path_with_a_secrets_folder_below_the_run_id_and_asks_the_machine_nothing(self):       # fw-remote: remote-machines-I1
        self.make(self.run + "/secrets/admin.token", b"demo-role-token-0001\n")
        self.make(self.run + "/web/secrets/deep/x.json", b"{}\n")
        self.make(self.run + "/secretsx/ok.json", b"{}\n")
        before = len(self.spawns)
        for path in (self.run + "/secrets/admin.token", self.run + "/secrets", self.run + "/web/secrets/deep/x.json", self.run + "/api/secrets/x.json"):
            refused = self.get(path)
            self.assertEqual(refused.returncode, 2, (path, refused.stderr))
            self.assertIn("secrets folder", refused.stderr)
            self.assertNotIn("demo-role-token-0001", refused.stdout + refused.stderr)
        self.assertEqual(len(self.spawns), before)                                                           # refused here, before the machine was asked
        self.assertEqual(self.files(), [])
        self.assertEqual(self.get(self.run + "/secretsx/ok.json").returncode, 0)                             # only the folder's name counts, not a name that starts with it

    def test_get_refuses_a_link_a_folder_a_missing_file_and_a_file_over_the_cap_on_the_machine(self):
        self.make(self.run + "/real/inner.json", b"{}\n")
        (self.home / "elsewhere.txt").write_text("outside the project\n")
        (self.project / self.run / "link.json").symlink_to(str(self.home / "elsewhere.txt"))
        (self.project / self.run / "linkdir").symlink_to("real")
        (self.project / ".deep-qa/inputs").mkdir(parents=True, exist_ok=True)
        for path in (self.run + "/link.json", self.run + "/linkdir/inner.json", self.run + "/real", self.run + "/missing.json", self.run + "/real/missing.json"):
            done = self.get(path)
            self.assertEqual(done.returncode, 4, (path, done.stderr))
        sparse = self.project / self.run / "sparse.bin"
        with open(str(sparse), "wb") as handle:
            handle.truncate(remote.MAX_GET_BYTES + 1)
        done = self.get(self.run + "/sparse.bin")
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("64 MiB", done.stderr)
        self.assertEqual(self.files(), [])                                                                   # nothing half-written is left behind
        folder = self.root / ".deep-qa/remote" / LEASE / "files"
        if folder.is_dir():
            self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(self.get(self.run + "/real/inner.json").returncode, 0)

    def test_get_refuses_to_follow_a_link_that_stands_where_the_saved_file_goes(self):
        self.make(self.run + "/a.json", b"{}\n")
        self.assertEqual(self.get(self.run + "/a.json").returncode, 0)
        target = self.root / ".deep-qa/remote" / LEASE / "files/a.json"
        victim = self.root / "victim.txt"
        victim.write_text("keep\n")
        target.unlink()
        target.symlink_to(victim)
        self.assertEqual(self.get(self.run + "/a.json").returncode, 0)                                       # the link itself is replaced by the file, never written through
        self.assertEqual(victim.read_text(), "keep\n")
        self.assertFalse(target.is_symlink())


class _LoginShellCase(unittest.TestCase):
    """The harness of the tests that run the real line `exec_command` builds under a login shell, in a temp home with two stub scanners on `PATH`. It has no tests of its own, so a class that inherits it
    runs only its own."""
    SHELL = "/bin/bash"

    def setUp(self):
        if not os.path.exists(self.SHELL):
            self.skipTest("no %s" % self.SHELL)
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
        return subprocess.run([self.SHELL, "-c", line], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def run_words(self, words):
        return self.run_line(remote.exec_command(LEASE, str(self.home), words, False))


class ExecOptions(_LoginShellCase):
    """What the remote login shell does with the command line `exec_command` builds. The fake machine of the other tests is `/bin/sh` (dash), which has no options for `exec`; bash has them
    (`exec -c nuclei` runs `nuclei` with an empty environment, `exec -l`, `exec -a NAME`, and a leading `--` ends them), and a leased machine's login shell is bash. So this runs the real line under bash."""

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

    def test_exec_leaves_a_variable_and_a_glob_in_one_word_as_text(self):                       # docs R2: the words a reader is told about in remote.md
        line = remote.exec_command(LEASE, str(self.home), ["sh", "-c", "ls $REMOTE_RUN/*.json"], False)
        self.assertTrue(line.endswith("exec -- sh -c 'ls $REMOTE_RUN/*.json'"), line)       # the whole word is in single quotes: the machine's shell expands nothing in it
        tail = line.split("exec -- ", 1)[1]
        self.assertEqual(shlex.split(tail), ["sh", "-c", "ls $REMOTE_RUN/*.json"])
        self.assertNotIn("*", tail.replace("'ls $REMOTE_RUN/*.json'", ""))                  # no bare `*` outside the quotes


class LoginShellThatIsNotBash(_LoginShellCase):
    """The documented limit: the remote login shell must be bash. Under dash `exec --` is not a form the shell knows, so the line fails closed instead of running a word as an option."""
    SHELL = "/bin/dash"

    def test_a_login_shell_that_is_not_bash_fails_closed(self):
        done = self.run_words(["nuclei", "-u", "x"])
        self.assertNotEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertFalse(self.marker.exists(), "the scanner stub ran under dash")


class SecretsPlaceholder(_LoginShellCase):
    """`{SECRETS}` in an `exec` word is the absolute path of the lease's `secrets.env`: a path, never a value; a missing file is exit 98 before the command starts."""

    def secrets_path(self):
        return self.home / "deep-qa-run" / LEASE / "secrets.env"

    def test_the_word_becomes_the_path_of_the_secrets_file_and_only_the_path(self):
        self.secrets_path().write_text("QA_DEMO_TOKEN='demo value'\n")
        line = remote.exec_command(LEASE, str(self.home), ["printf", "%s|", "--env-file={SECRETS}", "{SECRETS}"], False)
        self.assertNotIn("demo value", line)
        self.assertNotIn("set -a", line)                                                       # the file is not sourced: the command reads it itself
        done = self.run_line(line)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "--env-file=%s|%s|" % (self.secrets_path(), self.secrets_path()))

    def test_a_missing_secrets_file_is_exit_98_and_the_command_does_not_start(self):
        done = self.run_line(remote.exec_command(LEASE, str(self.home), ["nuclei", "{SECRETS}"], False))
        self.assertEqual(done.returncode, 98)
        self.assertFalse(self.marker.exists())

    def test_a_command_without_the_word_does_not_need_the_file(self):
        done = self.run_line(remote.exec_command(LEASE, str(self.home), ["printf", "ok"], False))
        self.assertEqual((done.returncode, done.stdout), (0, "ok"))

    def test_the_word_in_a_hostile_argument_is_still_one_quoted_word(self):
        self.secrets_path().write_text("A=b\n")
        done = self.run_line(remote.exec_command(LEASE, str(self.home), ["printf", "%s|", "{SECRETS};touch %s" % self.marker], False))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.marker.exists())


class LeaseVouched(RemoteBase):
    """fw-remote, sec-remote-machines-I3: `leases.json` lives in the project, where the app under test may write it, so the address and the login of the machine are the ones of the key file in the state home or nothing."""
    COMMANDS = (("push", "--project"), ("secrets", "--names"), ("exec", None), ("pull", "--run"), ("status", None), ("prepare-android", None), ("put", "--file"), ("get", "--path"), ("revoke-hop", "--run"))

    def argv(self, name):
        extra = {"push": ["--project", str(self.root)], "secrets": ["--names", "DEMO_TOKEN", "--yes"], "exec": ["--", "true"], "pull": ["--run", self.run_id], "status": [], "prepare-android": [],
                 "put": ["--file", str(self.root / "app.py"), "--to", "app.txt"], "get": ["--path", ".deep-qa/runs/%s/ledger.jsonl" % self.run_id], "revoke-hop": ["--run", self.run_id]}[name]
        return [name, "--lease", LEASE, *extra]

    def assertAllRefused(self, label):
        for name, _flag in self.COMMANDS:
            done = self.remote(*self.argv(name), env={"DEMO_TOKEN": "demo"})
            self.assertEqual(done.returncode, 4, (label, name, done.stdout, done.stderr))
            self.assertNotIn(self.rec["ip"], done.stdout + done.stderr)                    # the planted address is never printed
            self.assertNotIn("Traceback", done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []), "%s: nothing is started for a lease whose address is not vouched" % label)

    def test_a_planted_record_without_a_key_file_is_refused_by_every_command_that_talks_to_the_machine(self):
        self.vouched.unlink()
        self.assertAllRefused("no key file")
        self.assertIn("key file", self.remote(*self.argv("status")).stderr)

    def test_a_record_whose_address_or_login_is_not_the_key_files_is_refused(self):
        self.vouch(ip="198.51.100.5")                   # the state home says the machine is elsewhere than the record does
        self.assertAllRefused("another address")
        self.vouch(ssh_user="mallory")
        self.assertAllRefused("another login")
        self.vouch()
        self.assertEqual(self.remote(*self.argv("status")).returncode, 0)

    def test_a_key_file_without_an_address_is_refused_and_the_message_says_how_to_make_one(self):
        self.vouch(ip="")
        done = self.remote(*self.argv("status"))
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("address", done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))

    def test_a_key_file_written_for_a_lease_with_no_rescue_timer_vouches_for_it(self):
        """fw-remote round 1: the file as `lease.py create` leaves it when no rescue timer was armed (a short ttl, no systemd): the address arrives through `_publish_rescue_facts` all the same."""
        self.vouched.unlink()
        record = {**self.rec, "price_per_hour": 0.077, "fee": 0.0, "min_hours": 1, "trusted_id": False}
        self.assertNotIn("rescue_how", record)
        lease.write_env_file(self.root, {**record, "ip": None}, "scw-secret-demo", "project-demo", self.environ)       # the first write: the machine is still installing
        with self.assertRaises(Stop) as refused:
            remote._lease(self.root, LEASE, self.environ)
        self.assertEqual(refused.exception.code, 4)
        lease._publish_rescue_facts(self.root, record, {**self.environ, "SCW_SECRET_KEY": "scw-secret-demo"}, "project-demo")
        self.assertEqual(remote._lease(self.root, LEASE, self.environ)["ip"], self.rec["ip"])
        done = self.remote(*self.argv("status"))
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_matching_key_file_lets_a_command_through(self):
        done = self.remote(*self.argv("status"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.spawns)

    def test_a_key_file_with_the_wrong_mode_or_of_another_lease_is_refused(self):
        os.chmod(str(self.vouched), 0o644)
        self.assertAllRefused("mode")
        os.chmod(str(self.vouched), 0o600)
        text = self.vouched.read_text().replace("DEEP_QA_LEASE=%s\n" % LEASE, "DEEP_QA_LEASE=lease-9z9z9z9z\n")
        self.vouched.write_text(text)
        self.assertAllRefused("another lease")

    def test_the_secrets_consent_names_the_address_the_values_would_go_to(self):
        done = self.remote("secrets", "--lease", LEASE, "--names", "DEMO_TOKEN", env={"DEMO_TOKEN": "demo"})
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(json.loads(done.stdout)["address"], self.rec["ip"])
        self.assertIn(self.rec["ip"], done.stderr)
        self.assertEqual((self.spawns, self.pushes), ([], []))


class FwRemoteMinors(unittest.TestCase):
    """Fw-remote, the minors that are local: remote-machines-M1 (the code flags), M3 (the label of a running line)."""

    def test_only_dash_c_and_dash_e_open_a_script_word(self):                                          # remote-machines-M1
        self.assertIsNone(remote._shell_syntax_note(["sh", "-c", "ls *.py | wc -l"]))
        self.assertIsNone(remote._shell_syntax_note(["node", "-e", "a|b"]))
        self.assertIsNone(remote._shell_syntax_note(["sh", "-ec", "a;b"]))                                   # a cluster of only c and e is still the two documented flags
        for words in (["find", ".", "-name", "*.py"], ["find", "-type", "*"], ["grep", "-ince", "a|b"], ["tool", "-pipe", "a;b"], ["sh", "-lc", "a;b"]):
            self.assertIsNotNone(remote._shell_syntax_note(words), words)

    def test_a_running_line_with_a_long_or_empty_label_still_counts(self):                              # remote-machines-M3
        for line, expected in (("      2 " + "x" * 300, 2), ("      3", 3), ("      1 demo-run", 1)):
            match = remote._RUNNING_LINE_RE.fullmatch(line.rstrip())
            self.assertIsNotNone(match, line)
            self.assertEqual(int(match.group(1)), expected)
        self.assertIsNone(remote._RUNNING_LINE_RE.fullmatch("not a count"))


class Lease(RemoteBase):
    COMMANDS = (("push", "--project"), ("secrets", "--names"), ("exec", None), ("pull", "--run"), ("status", None), ("prepare-android", None))

    def argv(self, name, lease_id):
        extra = {"push": ["--project", str(self.root)], "secrets": ["--names", "DEMO_TOKEN", "--yes"], "exec": ["--", "true"], "pull": ["--run", self.run_id], "status": [], "prepare-android": []}[name]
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


@unittest.skipIf(shutil.which("bash") is None, "bash is needed")
class LibrariesScript(unittest.TestCase):
    """`assets/lease/prepare-linux.sh` on a fake machine: stand-ins for `sudo`, `apt-get`, `dpkg-query`, `getent`, `groupadd`, `usermod` and `df` that keep their state in a temp folder and log every call."""
    SCRIPT = PLUGIN / "skills/deep-qa/assets/lease/prepare-linux.sh"
    FREE_OK_KB = 40 * 1024 * 1024

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.bin, self.state, self.home = self.folder / "bin", self.folder / "state", self.folder / "home"
        for folder in (self.bin, self.state, self.home):
            folder.mkdir()
        self.log = self.folder / "calls.log"
        self.log.write_text("")
        fakes = {
            "sudo": 'if [ "$1" = "-n" ]; then shift; fi\nexec "$@"\n',
            "apt-get": 'echo "apt-get $*" >> "$FAKE_LOG"\nif [ "$1" = "install" ]; then for w in "$@"; do case "$w" in -*|install) ;; *) echo "$w" >> "$FAKE_STATE/installed";; esac; done; fi\n',
            "dpkg-query": 'for w in "$@"; do pkg="$w"; done\nif grep -qx "$pkg" "$FAKE_STATE/installed" 2>/dev/null; then printf "install ok installed"; else printf "unknown ok not-installed"; exit 1; fi\n',
            "getent": 'if [ -f "$FAKE_STATE/group" ]; then echo "kvm:x:993:$(paste -sd, "$FAKE_STATE/members" 2>/dev/null)"; else exit 2; fi\n',
            "groupadd": 'echo "groupadd $*" >> "$FAKE_LOG"\n: > "$FAKE_STATE/group"\n',
            "usermod": 'echo "usermod $*" >> "$FAKE_LOG"\nfor w in "$@"; do user="$w"; done\necho "$user" >> "$FAKE_STATE/members"\n',
            "df": 'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"\necho "/dev/demo 999999999 1 ${FAKE_FREE_KB} 1% /"\n',
        }
        for name, body in fakes.items():
            path = self.bin / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)

    def run_script(self, free_kb=None):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_LOG": str(self.log), "FAKE_STATE": str(self.state),
               "FAKE_FREE_KB": str(self.FREE_OK_KB * 3 if free_kb is None else free_kb), "LANG": "C"}
        return subprocess.run(["bash", str(self.SCRIPT)], env=env, capture_output=True, text=True, cwd=str(self.folder))

    def calls(self):
        return [line for line in self.log.read_text().splitlines() if line]

    def test_the_libraries_script_is_idempotent_when_run_twice(self):
        first = self.run_script()
        self.assertEqual(first.returncode, 0, first.stderr)
        calls = self.calls()
        self.assertEqual([c.split()[0] for c in calls], ["apt-get", "apt-get", "groupadd", "usermod"], calls)
        self.assertEqual(calls[0], "apt-get update -qq")
        install = calls[1].split()
        for package in ("libx11-xcb1", "libxcb-cursor0", "libasound2t64", "libgl1", "libegl1", "unzip", "python3-venv"):
            self.assertIn(package, install)
        self.assertTrue(calls[3].startswith("usermod -aG kvm "), calls[3])
        who = subprocess.run(["id", "-un"], capture_output=True, text=True, timeout=30).stdout.strip()
        self.assertEqual(calls[3], "usermod -aG kvm %s" % who)                                       # the login the membership test looked at, by name
        source = self.SCRIPT.read_text(encoding="utf-8")
        self.assertIn('sudo -n usermod -aG kvm "$login"', source)                                    # addendum 7: one name, read once, used in the test and in the add
        self.assertEqual(source.count("$(id -un)"), 1)
        self.log.write_text("")
        second = self.run_script()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.calls(), [], "a second run changes nothing: no apt-get, no groupadd, no usermod")

    def test_a_package_that_is_missing_is_the_only_one_installed_on_a_rerun(self):
        self.assertEqual(self.run_script().returncode, 0)
        lines = (self.state / "installed").read_text().splitlines()
        (self.state / "installed").write_text("\n".join(line for line in lines if line != "libnss3") + "\n")
        self.log.write_text("")
        self.assertEqual(self.run_script().returncode, 0)
        calls = self.calls()
        self.assertEqual([c.split()[:2] for c in calls], [["apt-get", "update"], ["apt-get", "install"]], calls)
        self.assertEqual(calls[1].split()[-1], "libnss3")
        self.assertNotIn("libgl1", calls[1].split())

    def test_the_libraries_script_stops_on_a_small_disk_before_installing_anything(self):
        done = self.run_script(free_kb=self.FREE_OK_KB - 1)
        self.assertEqual(done.returncode, 20, done.stderr)
        self.assertIn("40 GB", done.stderr)
        self.assertIn("free", done.stderr)
        self.assertEqual(self.calls(), [], "no package, no group")
        self.assertEqual(self.run_script(free_kb=self.FREE_OK_KB).returncode, 0)                      # exactly the floor is enough

    def test_remote_py_and_the_script_ask_for_the_same_floor(self):
        self.assertEqual(remote.MIN_FREE_GB, 40)
        self.assertIn("MIN_FREE_GB=40", self.SCRIPT.read_text(encoding="utf-8"))


class FakeProc:
    """What `remote.SPAWN` returns for one ssh call of the fake machine."""

    def __init__(self, code, out=b"", err=b""):
        self.returncode, self._out, self._err = code, out, err

    def communicate(self, data=None, timeout=None):
        return self._out, self._err

    def kill(self):
        pass

    def wait(self, timeout=None):
        return self.returncode


class PrepareAndroid(RemoteBase):
    """`remote.py prepare-android`: a fake machine that records every ssh command and answers by step. Step B (the virtualization check) can run for real against a fake `/proc/cpuinfo`, a fake `/dev/kvm`
    and a floor the test sets. No ssh process starts and nothing is installed."""
    LOCK = lease.load_lock()
    LOCK_ORDER = lease.prepare_tools(LOCK, "android")                                   # a bare machine: the containers of the lock run on the agent's machine
    TOOLS = lease.prepare_tools(LOCK, "android", docker_host=True)                       # a Docker host runs them itself: the image tools come last
    SDK_SHA = LOCK["tools"]["android-sdk"]["licence_sha256"]
    ADDRESS, LOGIN = "203.0.113.9", "ubuntu"
    FIXTURES = FIXTURES / "android"

    def setUp(self):
        super().setUp()
        self.set_lease(android=True, licence_plan_shown=True, licence_sha256=self.SDK_SHA)
        self.commands = []
        self.replies = {}                                   # step key -> (code, stdout, stderr)
        self.real_kvm_check = False
        self.real_emulator_look = False
        self.device_file = self.home / "fake-kvm"
        self.device_file.write_text("")
        patchers = [mock.patch.object(remote, "SPAWN", self.machine), mock.patch.object(remote, "KVM_DEVICE", str(self.device_file)),
                    mock.patch.object(remote, "CPUINFO_PATH", str(self.FIXTURES / "cpuinfo-vmx.txt")),
                    mock.patch.object(lease, "OPENER", self.no_cloud), mock.patch.object(lease, "RUNNER", self.no_cloud)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("delete_lease", "delete_or_shout"):
            patcher = mock.patch.object(lease, name, self.no_cloud)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def no_cloud(*_args, **_kwargs):
        raise AssertionError("prepare-android reached the provider or tried to delete the machine")

    def step_of(self, command):
        words = shlex.split(command)
        if command.startswith("test -f"):
            return "check"
        if "provision.py" in command:
            return "install:" + words[words.index("--tool") + 1]
        if "prepare-linux.sh" in command:
            return "libraries"
        if "device.json" in command:
            return "emulator"
        if "device.py" in command:
            return "preflight"
        return "kvm"

    def machine(self, argv, **kwargs):
        self.spawns.append(list(argv))
        command = argv[-1]
        self.commands.append(command)
        key = self.step_of(command)
        if key in self.replies:
            code, out, err = self.replies[key]
            return FakeProc(code, out, err)
        if key == "emulator" and self.real_emulator_look:
            done = subprocess.run(["/bin/bash", "-c", command], cwd=str(self.home), env=self.remote_env(), capture_output=True)
            return FakeProc(done.returncode, done.stdout, done.stderr)
        if key == "kvm" and self.real_kvm_check:
            done = subprocess.run(["/bin/bash", "-c", command], cwd=str(self.home), env=self.remote_env(), capture_output=True)
            return FakeProc(done.returncode, done.stdout, done.stderr)
        return FakeProc(0, b"ok\n" if key == "preflight" else b"", b"")

    def run_prepare(self, *extra):
        return self.remote("prepare-android", "--lease", LEASE, *extra)

    def written_text(self):
        text = []
        for path in (self.root / ".deep-qa" / "runs").rglob("*"):                         # the run's own files; the lease record holds the address by design
            if path.is_file():
                text.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(text)

    def notes(self):
        return [e["detail"] for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]

    def test_prepare_android_refuses_a_lease_without_android_true_or_with_a_stale_licence_hash_and_runs_nothing(self):
        for changes, needle in (({"android": None}, "--with-android"), ({"android": False}, "--with-android"), ({"android": "yes"}, "--with-android"),
                                ({"licence_plan_shown": None}, "licence"), ({"licence_plan_shown": False}, "licence"), ({"licence_sha256": None}, "licence"),
                                ({"licence_sha256": "0" * 64}, "licence"), ({"licence_sha256": ""}, "licence")):
            self.set_lease(android=True, licence_plan_shown=True, licence_sha256=self.SDK_SHA)
            self.set_lease(**changes)
            done = self.run_prepare()
            self.assertEqual(done.returncode, 4, (changes, done.stderr))
            self.assertIn(needle, done.stderr, changes)
            self.assertEqual(done.stdout, "")
            self.assertEqual((self.spawns, self.commands, self.pushes), ([], [], []), "nothing is run: %s" % (changes,))
        self.assertEqual(self.notes(), [])

    def test_prepare_android_refuses_before_any_step_when_the_plugin_is_not_on_the_machine(self):
        self.replies["check"] = (1, b"", b"")
        done = self.run_prepare()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("push", done.stderr)
        self.assertEqual(len(self.commands), 1, "only the look for the plugin ran")
        self.assertIn("test -f", self.commands[0])
        self.assertNotIn("prepare-linux.sh --", self.commands[0])
        self.assertEqual(done.stdout, "")

    def test_prepare_android_does_not_blame_the_plugin_when_ssh_itself_fails(self):
        self.replies["check"] = (255, b"", ("ssh: connect to host %s port 22: Connection refused" % self.ADDRESS).encode())
        done = self.run_prepare()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertNotIn(self.ADDRESS, done.stderr)
        self.assertNotIn("push first", done.stderr)
        self.assertEqual(len(self.commands), 1)

    def test_prepare_android_runs_the_libraries_script_then_the_kvm_check_in_a_new_session_then_each_pinned_tool_in_lock_order_then_the_preflight(self):
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.commands), 1 + 1 + 1 + len(self.TOOLS) + 1 + 1)
        check, libraries, kvm_check, *installs, emulator_look, preflight = self.commands
        built = lease.ssh_argv(self.rec, self.environ, "x", self.root)
        for argv in self.spawns:                                                         # every call is the lease's own ssh line, one process each: step B is a new session
            self.assertEqual(argv[:-1], built[:-1])
        self.assertEqual(len(self.spawns), len(set(map(id, self.spawns))))
        plugin = "deep-qa-run/%s/plugin" % LEASE
        self.assertEqual(shlex.split(libraries), ["timeout", "-k", "30", "1800", "bash", plugin + "/skills/deep-qa/assets/lease/prepare-linux.sh"])
        words = shlex.split(kvm_check)
        self.assertEqual(words[:6], ["timeout", "-k", "30", "120", "bash", "-c"])
        for needle in (str(self.device_file), "vmx", "svm", "df"):
            self.assertIn(needle, words[6])
        self.assertEqual([shlex.split(c) for c in installs],
                         [["timeout", "-k", "30", "3600", "python3", "-B", plugin + "/skills/deep-qa/scripts/provision.py", "install", "--tool", tool, "--yes"] for tool in self.TOOLS])
        self.assertEqual(self.TOOLS, ["mitmproxy2swagger", "android-sdk", "temurin-jdk", "node", "maestro", "jadx", "mobsfscan", "mitmproxy", "pnpm-10", "pnpm-11", "yarn", "mobsf"])
        self.assertEqual(self.TOOLS[:-1], self.LOCK_ORDER)                                  # the image tool comes after every tool of the lock's order
        self.assertEqual(shlex.split(emulator_look)[:6], ["timeout", "-k", "30", "60", "python3", "-c"])                 # one look at the emulator's own record, before the preflight
        self.assertEqual(shlex.split(emulator_look)[-1], "deep-qa-run/%s/project/.deep-qa/runs/*/device.json" % LEASE)
        self.assertEqual(shlex.split(preflight), ["timeout", "-k", "30", "600", "python3", "-B", plugin + "/skills/mobile-qa/scripts/device.py", "--root", "deep-qa-run/%s/project" % LEASE,
                                              "preflight", "--backend", "local-kvm"])
        for command in self.commands[1:]:
            self.assertEqual(shlex.split(command)[0], "timeout", command)                # every step runs under `timeout`
        self.assertEqual([c for c in self.commands if "--yes" in shlex.split(c)], installs, "--yes only on the installs: the licence was agreed at create")
        shown = json.loads(done.stdout)
        self.assertEqual(shown, {"schema": "deep-qa/remote-android-prepared@1", "lease": LEASE, "tools": self.TOOLS, "kvm": "rw", "accel": "ok"})
        self.assertEqual(self.rec["deleted_at"], None)

    def test_the_kvm_check_passes_with_either_the_vmx_or_the_svm_flag(self):
        self.real_kvm_check = True
        for name in ("cpuinfo-vmx.txt", "cpuinfo-svm.txt"):
            with mock.patch.object(remote, "CPUINFO_PATH", str(self.FIXTURES / name)):
                self.commands.clear()
                done = self.run_prepare()
                self.assertEqual(done.returncode, 0, (name, done.stderr))

    def test_no_virtualization_flag_stops_before_the_first_install_and_says_to_pick_another_offer(self):
        self.real_kvm_check = True
        with mock.patch.object(remote, "CPUINFO_PATH", str(self.FIXTURES / "cpuinfo-no-virtualization.txt")):
            done = self.run_prepare()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("this machine has no usable virtualization", done.stderr)
        self.assertIn("delete it and pick another offer", done.stderr)
        self.assertIn("`vmx`/`svm`", done.stderr)
        self.assertFalse([c for c in self.commands[1:] if "provision.py" in c or "device.py" in c], "no download and no preflight")
        self.assertEqual(len(self.commands), 3)                                           # the look, the libraries, the check
        self.assertEqual(self.rec["deleted_at"], None)
        self.real_kvm_check = True
        self.commands.clear()
        with mock.patch.object(remote, "KVM_DEVICE", str(self.home / "no-such-device")):    # a flag, but no usable /dev/kvm
            done = self.run_prepare()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("this machine has no usable virtualization", done.stderr)
        self.assertIn("no-such-device", done.stderr)                                       # the machine's device path, which the test pointed at a missing file
        self.assertFalse([c for c in self.commands[1:] if "provision.py" in c])

    def test_low_free_disk_stops_before_the_first_install(self):
        self.real_kvm_check = True
        with mock.patch.object(remote, "MIN_FREE_GB", 10 ** 9):
            done = self.run_prepare()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("free disk", done.stderr)
        self.assertIn("%d GB" % 10 ** 9, done.stderr)
        self.assertNotIn("virtualization", done.stderr)
        self.assertFalse([c for c in self.commands[1:] if "provision.py" in c or "device.py" in c])
        self.assertEqual(self.rec["deleted_at"], None)

    def test_a_failed_step_names_the_step_exits_4_and_does_not_delete_the_machine(self):
        every = 3 + len(self.TOOLS) + 2                    # the look, the libraries, the machine check, each install, the look at the emulator's record, the preflight
        cases = (("libraries", 20, "the libraries script", 2), ("kvm", 11, "the machine check", 3), ("install:temurin-jdk", 1, "installing temurin-jdk", 3 + self.TOOLS.index("temurin-jdk") + 1), ("preflight", 4, "the preflight", every))
        for key, code, name, ran in cases:
            self.commands.clear()
            self.replies = {key: (code, b"", b"demo failure line\n")}
            done = self.run_prepare()
            self.assertEqual(done.returncode, 4, (key, done.stderr))
            self.assertIn(name, done.stderr, key)
            self.assertIn("failed", done.stderr)
            self.assertIn("not deleted", done.stderr)
            self.assertIn("lease.py delete", done.stderr)
            self.assertEqual(done.stdout, "")
            self.assertEqual(len(self.commands), ran, (key, self.commands))                  # nothing after the failed step ran
            self.assertEqual(lease.get_record(self.root, LEASE, need_server=True)["deleted_at"], None)
            self.assertEqual(self.notes()[-1], {"remote": "prepare-android", "lease": LEASE, "failed": name})
        self.replies = {"libraries": (255, b"", ("ssh: connect to host %s port 22: Connection timed out" % self.ADDRESS).encode())}
        done = self.run_prepare()
        self.assertEqual(done.returncode, 4)
        self.assertNotIn(self.ADDRESS, done.stderr)

    def test_the_summary_and_the_ledger_note_hold_names_only(self):
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.notes()[-1], {"remote": "prepare-android", "lease": LEASE, "tools": self.TOOLS, "kvm": "rw", "accel": "ok"})
        self.replies = {"install:maestro": (1, b"", ("E: failed on %s as %s@%s\n" % (self.ADDRESS, self.LOGIN, self.ADDRESS)).encode())}
        failed = self.run_prepare()
        self.assertEqual(failed.returncode, 4)
        self.assertEqual(self.notes()[-1], {"remote": "prepare-android", "lease": LEASE, "failed": "installing maestro"})
        for text in (done.stdout, done.stderr, failed.stdout, failed.stderr, self.written_text()):
            for needle in (self.ADDRESS, self.LOGIN, KEY, "srv-1"):
                self.assertNotIn(needle, text, needle)

    def test_the_summary_is_valid_json_when_a_name_ends_in_a_colon(self):             # the text masker turns `"GET /session:"` + `]` into `"GET /session:"***`
        tools = ["android-sdk", "GET /session:"]
        with mock.patch.object(lease, "prepare_tools", lambda lock, surface, **kwargs: tools):
            done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["tools"], tools)
        text_masked = secrets_scrub.scrub(json.dumps({"tools": tools}, indent=2), self.root)
        with self.assertRaises(ValueError):
            json.loads(text_masked)
        self.assertEqual(self.notes()[-1]["tools"], tools)

    def test_a_docker_host_installs_the_image_tools_the_mobile_steps_use_later_and_a_bare_machine_does_not(self):
        self.assertNotIn("mobsf", self.LOCK_ORDER)                                          # `lease.py prepare --surface android`: the containers run on the agent's machine
        self.assertNotIn("mobsf", lease.prepare_tools(self.LOCK, "android"))
        self.assertEqual(lease.prepare_tools(self.LOCK, "android", docker_host=False), self.LOCK_ORDER)
        self.assertEqual(self.TOOLS[-1], "mobsf")
        for skipped in lease.PREPARE_SKIP:
            self.assertNotIn(skipped, self.TOOLS)
        docker_tools = [name for name, entry in self.LOCK["tools"].items() if entry.get("source") == "docker" and "android" in entry.get("surfaces", []) and name not in lease.PREPARE_SKIP]
        self.assertEqual(self.TOOLS[len(self.LOCK_ORDER):], docker_tools)
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        installed = [shlex.split(c)[shlex.split(c).index("--tool") + 1] for c in self.commands if "provision.py" in c and c.startswith("timeout")]
        self.assertEqual(installed, self.TOOLS)
        self.assertEqual(json.loads(done.stdout)["tools"], self.TOOLS)                      # the summary and the ledger note name the same tools
        self.assertEqual(self.notes()[-1]["tools"], self.TOOLS)

    # ---- a second prepare-android while the emulator is up (A3)

    def test_a_second_prepare_while_the_emulator_is_up_skips_the_preflight_and_says_so(self):
        self.replies["emulator"] = (0, b"emulator-up\n", b"")
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse([c for c in self.commands if "device.py" in c and c.startswith("timeout")], "the preflight expects a machine with no emulator: it did not run")
        self.assertIn("the emulator on this machine is up", done.stderr)
        self.assertIn("preflight was skipped", done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown, {"schema": "deep-qa/remote-android-prepared@1", "lease": LEASE, "tools": self.TOOLS, "kvm": "rw", "accel": "ok", "preflight": "skipped"})
        self.assertEqual(self.notes()[-1], {"remote": "prepare-android", "lease": LEASE, "tools": self.TOOLS, "kvm": "rw", "accel": "ok", "preflight": "skipped"})

    def test_a_machine_with_no_emulator_runs_the_preflight_and_the_summary_has_no_new_key(self):
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue([c for c in self.commands if "device.py" in c])
        self.assertNotIn("preflight", json.loads(done.stdout))
        self.assertNotIn("skipped", done.stderr)

    def test_a_failing_look_at_the_emulator_is_not_an_emulator_that_is_up(self):
        self.replies["emulator"] = (255, b"", b"ssh: connect to host: Connection refused\n")
        done = self.run_prepare()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue([c for c in self.commands if "device.py" in c])

    def test_the_look_reads_the_record_and_asks_whether_its_emulator_still_runs(self):
        self.real_emulator_look = True
        runs = self.base / "project" / ".deep-qa" / "runs"
        record = runs / "20261225-101010-abcd" / "device.json"
        record.parent.mkdir(parents=True)
        sleeper = subprocess.Popen(["sleep", "37.31"])
        self.addCleanup(sleeper.kill)
        self.addCleanup(sleeper.wait)
        gone = subprocess.Popen(["true"])
        gone.wait()
        for pid, backend, up in ((sleeper.pid, "local-kvm", True), (gone.pid, "local-kvm", False), (sleeper.pid, "mac-ssh", False), (0, "local-kvm", False), (None, "local-kvm", False)):
            self.commands.clear()
            record.write_text(json.dumps({"backend": backend, "serial": "emulator-5554", "emulator_pid": pid}))
            done = self.run_prepare()
            self.assertEqual(done.returncode, 0, (pid, backend, done.stderr))
            self.assertEqual(any("device.py" in c and c.startswith("timeout") for c in self.commands), not up, (pid, backend))
        record.write_text("not json")                                                          # a damaged record is no proof
        self.commands.clear()
        self.assertEqual(self.run_prepare().returncode, 0)
        self.assertTrue([c for c in self.commands if "device.py" in c])
        record.unlink()
        self.commands.clear()
        self.assertEqual(self.run_prepare().returncode, 0)
        self.assertTrue([c for c in self.commands if "device.py" in c])

    def test_the_command_has_no_consent_flag_and_is_a_plain_subcommand(self):
        parsed = remote.build_parser().parse_args(["prepare-android", "--lease", LEASE])
        self.assertEqual(parsed.func, remote.cmd_prepare_android)
        self.assertFalse(hasattr(parsed, "yes"), "consent is `lease.py create --yes`, which showed the licence and the price")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            remote.build_parser().parse_args(["prepare-android", "--lease", LEASE, "--yes"])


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

    def test_pull_accepts_a_tar_that_exits_1_when_a_file_changed_as_it_was_read_and_the_archive_is_whole(self):       # fw-remote: remote-machines-I2
        run, _folder = self.make_remote_run()
        whole = self.home / "whole.tar"
        with tarfile.open(str(whole), "w") as archive:
            archive.add(str(self.base / "project/.deep-qa/runs" / run), arcname=run)
        self.spawn_hook = lambda command: "cat %s; echo 'tar: %s/ledger.jsonl: file changed as we read it' >&2; exit 1" % (whole, run) if "tar -cf -" in command else None
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual((shown["complete"], shown["ledger"]["ok"]), (True, True))
        self.assertEqual((self.pulled(run) / "report.md").read_text(), "# report\n")

    def test_pull_marks_the_copy_incomplete_when_a_tar_exit_1_leaves_a_ledger_that_does_not_verify(self):
        run, folder = self.make_remote_run()
        (folder / "ledger.jsonl").write_text((folder / "ledger.jsonl").read_text().replace('"quick"', '"deep"', 1))
        whole = self.home / "whole.tar"
        with tarfile.open(str(whole), "w") as archive:
            archive.add(str(folder), arcname=run)
        self.spawn_hook = lambda command: "cat %s; exit 1" % whole if "tar -cf -" in command else None
        done = self.pull(run)
        self.assertEqual(done.returncode, 5, done.stderr)                                                  # the incomplete-copy marking stays
        self.assertTrue((self.pulled(run) / "incomplete.json").exists())

    def test_pull_still_refuses_a_tar_that_exits_2_or_more_and_a_tar_exit_1_with_a_cut_archive(self):
        run, _folder = self.make_remote_run()
        whole = self.home / "whole.tar"
        with tarfile.open(str(whole), "w") as archive:
            archive.add(str(self.base / "project/.deep-qa/runs" / run), arcname=run)
        for code in (2, 3, 127, 255):
            self.spawn_hook = lambda command, code=code: "cat %s; exit %d" % (whole, code) if "tar -cf -" in command else None
            done = self.pull(run)
            self.assertEqual(done.returncode, 4, (code, done.stderr))
            self.assertIn("exit %d" % code, done.stderr)
            self.assertFalse(self.pulled(run).exists(), code)
        cut = self.home / "cut.tar"
        cut.write_bytes(whole.read_bytes()[:700])                                                          # a half-written archive, whatever the exit code says
        self.spawn_hook = lambda command: "cat %s; exit 1" % cut if "tar -cf -" in command else None
        done = self.pull(run)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(self.pulled(run).exists())

    def test_pull_says_left_out_unknown_when_the_listing_of_what_it_leaves_out_failed(self):          # fw-remote: remote-machines-M4
        run, _folder = self.make_remote_run()
        clean = json.loads(self.pull(run).stdout)
        self.assertNotIn("left_out_unknown", clean)                                                        # a listing that worked says nothing more
        shutil.rmtree(str(self.pulled(run)))
        self.spawn_hook = lambda command: "echo 'find: permission denied' >&2; echo deep-qa-left-out-status=1" if "find " in command and "left-out-status" in command else None
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertTrue(shown["left_out_unknown"])
        self.assertEqual((shown["left_out"], shown["left_out_total"]), ([], 0))
        self.assertIn("left_out_unknown", done.stderr)
        self.spawn_hook = lambda command: "true" if "find " in command and "left-out-status" in command else None      # an answer without the status line is unknown too
        shutil.rmtree(str(self.pulled(run)))
        self.assertTrue(json.loads(self.pull(run).stdout)["left_out_unknown"])

    def test_pull_of_a_run_when_the_runs_folder_is_missing_names_the_folder_not_a_tar_exit(self):
        run, _folder = self.make_remote_run()
        shutil.rmtree(str(self.base / "project/.deep-qa/runs"))
        done = self.pull(run)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("not on the machine", done.stderr)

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

    # ---- the numbered pull and the age of the newest earlier copy (plan 6, task 11, A3-T6)

    def numbered(self, run):
        return self.remote("pull", "--lease", LEASE, "--run", run, "--numbered")

    def test_numbered_pull_never_overwrites_and_numbers_the_copies(self):
        run, folder = self.make_remote_run()
        first = self.numbered(run)
        self.assertEqual(first.returncode, 0, first.stderr)
        (folder / "evidence/later.txt").write_text("written after the first copy\n")
        second = self.numbered(run)
        self.assertEqual(second.returncode, 0, second.stderr)
        (folder / "report.md").write_text("# report, longer\n")
        third = self.numbered(run)
        self.assertEqual(third.returncode, 0, third.stderr)
        shown = [json.loads(done.stdout) for done in (first, second, third)]
        base = ".deep-qa/remote/%s/runs/" % LEASE
        self.assertEqual([s["dir"] for s in shown], [base + run, base + run + ".2", base + run + ".3"])      # the summary names the folder
        self.assertEqual([(s["run"], s["complete"], s["ledger"]["ok"]) for s in shown], [(run, True, True)] * 3)   # each copy has its own verdict
        parent = self.pulled(run).parent
        self.assertEqual(sorted(os.listdir(str(parent))), [run, run + ".2", run + ".3"])                   # no staging folder is left
        for name in (run, run + ".2", run + ".3"):
            self.assertTrue(ledger.verify(parent / name / "ledger.jsonl").ok, name)
            self.assertEqual(stat.S_IMODE(os.stat(str(parent / name)).st_mode), 0o700, name)
        self.assertFalse((parent / run / "evidence/later.txt").exists())                                   # the first copy is as it was: never overwritten
        self.assertEqual((parent / (run + ".2") / "evidence/later.txt").read_text(), "written after the first copy\n")
        self.assertEqual((parent / run / "report.md").read_text(), "# report\n")
        self.assertEqual((parent / (run + ".2") / "report.md").read_text(), "# report\n")
        self.assertEqual((parent / (run + ".3") / "report.md").read_text(), "# report, longer\n")
        notes = [e["detail"] for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note" and e["detail"].get("remote") == "pull"]
        self.assertEqual([n["complete"] for n in notes], [True, True, True])

    def test_a_numbered_pull_goes_on_after_the_highest_number_even_when_a_copy_was_moved_away(self):
        run, _folder = self.make_remote_run()
        self.assertEqual(self.numbered(run).returncode, 0)
        self.assertEqual(self.numbered(run).returncode, 0)
        parent = self.pulled(run).parent
        shutil.move(str(parent / run), str(self.home / "moved-away"))
        done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["dir"], ".deep-qa/remote/%s/runs/%s.3" % (LEASE, run))     # a number is not used twice
        self.assertEqual(sorted(os.listdir(str(parent))), [run + ".2", run + ".3"])

    def test_a_numbered_pull_leaves_a_name_of_its_own_alone(self):
        run, _folder = self.make_remote_run()
        parent = self.pulled(run).parent
        parent.mkdir(parents=True)
        (parent / (run + ".notes")).mkdir()
        (parent / (run + ".2x")).mkdir()
        done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))       # only `<run>` and `<run>.<number>` count as copies

    def test_a_plain_pull_still_refuses_an_existing_copy(self):
        run, _folder = self.make_remote_run()
        self.assertEqual(self.numbered(run).returncode, 0)
        count = len(self.spawns)
        done = self.pull(run)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("never overwritten", done.stderr)
        self.assertIn("--numbered", done.stderr)                                                           # the refusal says how to take one more copy
        self.assertEqual(sorted(os.listdir(str(self.pulled(run).parent))), [run])                          # no `.2` was made by a plain pull
        self.assertEqual(len(self.spawns), count)

    def test_a_numbered_pull_that_fails_leaves_no_copy_and_no_number_used(self):
        run, _folder = self.make_remote_run()
        self.assertEqual(self.numbered(run).returncode, 0)
        path = self.home / "crafted.tar"
        path.write_bytes(self.archive_of([(run + "/", tarfile.DIRTYPE, None), (run + "/../escape.txt", tarfile.REGTYPE, b"bad")], run))
        self.spawn_hook = lambda command: "cat %s" % path if "tar -cf -" in command else None
        done = self.numbered(run)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertEqual(os.listdir(str(self.pulled(run).parent)), [run])
        self.spawn_hook = None
        self.assertEqual(json.loads(self.numbered(run).stdout)["dir"], ".deep-qa/remote/%s/runs/%s.2" % (LEASE, run))

    def test_a_numbered_pull_asks_the_machine_for_exactly_what_a_plain_pull_asks(self):
        """Every copy is built by the one archive code path, so what a plain pull leaves out at the source (the derived folders, and whatever is added to that list) is left out of `<run>.2` too."""
        run, folder = self.make_remote_run()
        self.web_project(folder)
        seen = []
        self.spawn_hook = lambda command: seen.append(command.replace(self.base.as_posix(), "BASE")) or None
        self.assertEqual(self.pull(run).returncode, 0)
        plain = list(seen)
        del seen[:]
        shutil.rmtree(str(self.pulled(run)))
        self.assertEqual(self.numbered(run).returncode, 0)
        self.assertEqual(seen, plain)
        self.assertTrue(any("tar -cf -" in command and "--exclude=node_modules" in command for command in seen))
        seen.clear()
        done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(seen, plain)                                                                       # the second copy too
        self.assertFalse(os.path.lexists(str(self.pulled(run).parent / (run + ".2") / "web/project/node_modules")))

    def test_every_numbered_copy_leaves_the_runs_secrets_folder_out(self):                           # plan 6, B5 with T6: the role tokens of a login never reach `<run>`, `<run>.2` or a later copy
        run, folder = self.make_remote_run()
        (folder / "secrets").mkdir()
        os.chmod(str(folder / "secrets"), 0o700)
        (folder / "secrets/role-tokens.env").write_text("QA_ALICE_TOKEN=stored-jwt-value-0002\n")
        (folder / "evidence/secrets").mkdir()                                                       # a folder that merely has the name elsewhere is a result
        (folder / "evidence/secrets/note.txt").write_text("kept\n")
        parent = self.pulled(run).parent
        for name in (run, run + ".2", run + ".3"):
            done = self.numbered(run)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["left_out"], ["secrets"])
            copy = parent / name
            self.assertTrue(copy.is_dir(), name)
            self.assertFalse(os.path.lexists(str(copy / "secrets")), name)
            self.assertEqual((copy / "evidence/secrets/note.txt").read_text(), "kept\n")
            self.assertNotIn("stored-jwt-value-0002", "".join(p.read_text() for p in copy.rglob("*") if p.is_file()))
            self.assertNotIn("stored-jwt-value-0002", done.stdout + done.stderr)

    def test_a_numbered_pull_moves_on_when_another_pull_took_its_number_meanwhile(self):
        run, _folder = self.make_remote_run()
        self.assertEqual(self.numbered(run).returncode, 0)
        parent = self.pulled(run).parent

        def other_pull(command):
            if "tar -cf -" in command and not (parent / (run + ".2")).exists():
                (parent / (run + ".2")).mkdir()
                (parent / (run + ".2") / "theirs.txt").write_text("another pull\n")
            return None

        self.spawn_hook = other_pull
        done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["dir"], ".deep-qa/remote/%s/runs/%s.3" % (LEASE, run))
        self.assertEqual((parent / (run + ".2") / "theirs.txt").read_text(), "another pull\n")                # their copy is untouched
        self.assertEqual(sorted(os.listdir(str(parent))), [run, run + ".2", run + ".3"])

    def break_ledger(self, folder):
        """The remote ledger with one entry changed after it was chained (what a pull of a live run may read as a torn tail); returns the text that puts it right."""
        text = (folder / "ledger.jsonl").read_text()
        (folder / "ledger.jsonl").write_text(text.replace('"quick"', '"deep"', 1))
        return text

    def test_a_copy_that_failed_verification_is_not_the_earlier_copy_a_loop_counts_on(self):
        run, folder = self.make_remote_run()
        parent = self.pulled(run).parent
        self.assertEqual(self.numbered(run).returncode, 0)                                                  # <run>: complete
        os.utime(str(parent / run), (time.time() - 3600, time.time() - 3600))
        good = self.break_ledger(folder)
        torn = self.numbered(run)
        self.assertEqual(torn.returncode, 5, torn.stderr)                                                   # <run>.2: kept, marked incomplete, and the newest by time
        self.assertTrue((parent / (run + ".2") / "incomplete.json").is_file())
        self.assertEqual(json.loads(torn.stdout)["earlier_copy"]["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))
        (folder / "ledger.jsonl").write_text(good)
        third = json.loads(self.numbered(run).stdout)                                                       # <run>.3
        self.assertEqual(third["dir"], ".deep-qa/remote/%s/runs/%s.3" % (LEASE, run))
        self.assertEqual(third["earlier_copy"]["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))          # the complete copy, not the newer incomplete one
        self.assertTrue(3500 <= third["earlier_copy"]["age_seconds"] <= 3800, third["earlier_copy"])
        self.assertTrue(third["earlier_copy"]["complete"])
        self.assertEqual(third["earlier_incomplete"], 1)                                                    # and the summary says one copy is not to be trusted

    def test_when_every_earlier_copy_failed_verification_there_is_no_earlier_copy(self):
        run, folder = self.make_remote_run()
        self.break_ledger(folder)
        self.assertEqual(self.numbered(run).returncode, 5)
        again = self.numbered(run)
        self.assertEqual(again.returncode, 5)
        shown = json.loads(again.stdout)
        self.assertIsNone(shown["earlier_copy"])
        self.assertEqual(shown["earlier_incomplete"], 1)

    def test_the_ledger_note_of_a_pull_names_the_copy(self):
        run, _folder = self.make_remote_run()
        for _ in range(2):
            self.assertEqual(self.numbered(run).returncode, 0)
        notes = [e["detail"] for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note" and e["detail"].get("remote") == "pull"]
        self.assertEqual([(n["dir"], n["copy"]) for n in notes],
                         [(".deep-qa/remote/%s/runs/%s" % (LEASE, run), 1), (".deep-qa/remote/%s/runs/%s.2" % (LEASE, run), 2)])

    def test_a_staging_folder_of_a_pull_in_progress_is_not_a_copy(self):
        run, _folder = self.make_remote_run()
        parent = self.pulled(run).parent
        parent.mkdir(parents=True)
        (parent / (".pull-%s-abc123" % run)).mkdir()                                                        # another pull's staging folder, the newest folder there
        (parent / (".pull-%s-abc123" % run) / "run").mkdir()
        first = json.loads(self.numbered(run).stdout)
        self.assertEqual((first["dir"], first["earlier_copy"]), (".deep-qa/remote/%s/runs/%s" % (LEASE, run), None))
        second = json.loads(self.numbered(run).stdout)
        self.assertEqual(second["dir"], ".deep-qa/remote/%s/runs/%s.2" % (LEASE, run))
        self.assertEqual(second["earlier_copy"]["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))
        self.assertTrue((parent / (".pull-%s-abc123" % run)).is_dir())                                       # and it is left alone

    def test_the_last_free_number_is_bounded_and_a_longer_number_is_not_a_copy(self):
        run, _folder = self.make_remote_run()
        parent = self.pulled(run).parent
        parent.mkdir(parents=True)
        (parent / (run + ".1000000")).mkdir()                                                               # beyond the grammar: no copy, no number taken
        done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))
        (parent / (run + ".999999")).mkdir()
        count = len(self.spawns)
        done = self.numbered(run)
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("no free copy number", done.stderr)
        self.assertEqual(len(self.spawns), count)                                                           # refused before the machine was asked for anything

    def test_remote_and_pilot_share_one_copy_grammar(self):
        import pilot
        self.assertEqual(remote.MAX_COPY_NUMBER, pilot.MAX_COPY_NUMBER)
        run = self.run_id
        parent = self.home / "copies"
        parent.mkdir()
        names = [run, run + ".2", run + ".999999", run + ".1", run + ".02", run + ".1000000", run + ".notes", ".pull-" + run + "-x", "other"]
        for name in names:
            (parent / name).mkdir()
        self.assertEqual([name for _number, name in remote._copies_of(parent, run)], [run, run + ".2", run + ".999999"])
        self.assertEqual([pilot.copy_parts(name) for name in (run, run + ".2", run + ".999999")], [(run, 1), (run, 2), (run, 999999)])

    def test_pull_prints_the_age_of_the_newest_earlier_copy(self):
        run, _folder = self.make_remote_run()
        first = json.loads(self.numbered(run).stdout)
        self.assertIsNone(first["earlier_copy"])                                                           # nothing earlier: said, not left out
        parent = self.pulled(run).parent
        old = time.time() - 7200
        os.utime(str(parent / run), (old, old))
        second = json.loads(self.numbered(run).stdout)
        self.assertEqual(second["earlier_copy"]["dir"], ".deep-qa/remote/%s/runs/%s" % (LEASE, run))
        self.assertTrue(7195 <= second["earlier_copy"]["age_seconds"] <= 7400, second["earlier_copy"])
        third = json.loads(self.numbered(run).stdout)                                                      # the newest copy is the one that counts, not the oldest
        self.assertEqual(third["earlier_copy"]["dir"], ".deep-qa/remote/%s/runs/%s.2" % (LEASE, run))
        self.assertTrue(0 <= third["earlier_copy"]["age_seconds"] <= 120, third["earlier_copy"])
        self.assertIsInstance(third["earlier_copy"]["age_seconds"], int)

    def test_a_utime_that_fails_leaves_the_verdict_alone_and_the_summary_says_the_age_comes_from_the_run(self):        # T6 minor: the silent `except OSError: pass`
        run, _folder = self.make_remote_run()
        plain = json.loads(self.numbered(run).stdout)
        self.assertNotIn("dated_by", plain)                                                                 # a pull that dated its copy says nothing
        run, _folder = self.make_remote_run()
        with mock.patch.object(remote.os, "utime", side_effect=OSError(1, "demo: not permitted")):
            done = self.numbered(run)
        self.assertEqual(done.returncode, 0, done.stderr)                                                   # the same exit as a pull that could date its copy
        shown = json.loads(done.stdout)
        self.assertEqual((shown["complete"], shown["ledger"]["ok"]), (True, True))                          # and the same verdict
        self.assertEqual(shown["dated_by"], "run")
        self.assertIn("could not be set", done.stderr)

    def test_copies_of_counts_a_plain_file_named_like_a_copy_and_the_earlier_copy_does_not(self):          # T6 minor
        run = self.run_id
        parent = self.home / "copies-files"
        parent.mkdir()
        (parent / run).write_text("a file, not a copy\n")
        (parent / (run + ".3")).write_text("another\n")
        self.assertEqual([name for _number, name in remote._copies_of(parent, run)], [run, run + ".3"])    # the name is taken whatever it is: no number is used twice
        self.assertEqual(remote._numbered_destination(parent, run), parent / (run + ".4"))
        self.assertEqual(remote._earlier_copies(self.root, parent, run), (None, 0))                         # but a file is no earlier copy: it has no age to report

    def test_a_pulled_copy_is_dated_by_the_pull_not_by_the_run_on_the_machine(self):
        run, folder = self.make_remote_run()
        old = time.time() - 86400
        for path in [folder] + list(folder.rglob("*")):
            os.utime(str(path), (old, old))
        self.assertEqual(self.numbered(run).returncode, 0)
        second = json.loads(self.numbered(run).stdout)
        self.assertLessEqual(second["earlier_copy"]["age_seconds"], 120, second["earlier_copy"])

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

    def test_the_pull_command_leaves_out_only_the_derived_folders_by_name_and_the_runs_secrets_folder_by_path(self):       # plan 6, B5
        command = remote._pull_command(LEASE, self.run_id)
        self.assertIn("tar -cf - --exclude=node_modules --exclude=%s/secrets --warning=no-file-changed -- %s" % (self.run_id, self.run_id), command)
        self.assertIn("|| exit 97;", command)                                                              # a missing runs folder is its own exit code, never tar's 1
        self.assertEqual(remote.DERIVED_FOLDERS, ("node_modules",))
        self.assertEqual(remote.SECRET_FOLDERS, ("secrets",))

    def test_pull_leaves_the_secrets_folder_out_and_report_and_publish_never_name_it(self):            # plan 6, B5: the run-time role tokens never leave the machine they were made on
        run, folder = self.make_remote_run()
        (folder / "secrets").mkdir()
        os.chmod(str(folder / "secrets"), 0o700)
        (folder / "secrets/role-tokens.env").write_text("QA_ALICE_TOKEN=stored-jwt-value-0001\n")
        (folder / "evidence/secrets").mkdir()                                       # a folder that merely has the name elsewhere is a result, not the store
        (folder / "evidence/secrets/note.txt").write_text("kept\n")
        done = self.pull(run)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        pulled = self.pulled(run)
        self.assertFalse(os.path.lexists(str(pulled / "secrets")))
        self.assertEqual((pulled / "evidence/secrets/note.txt").read_text(), "kept\n")
        self.assertEqual(shown["left_out"], ["secrets"])                            # named, as the derived folders are
        self.assertNotIn("stored-jwt-value-0001", "".join(p.read_text() for p in pulled.rglob("*") if p.is_file()))
        self.assertNotIn("stored-jwt-value-0001", done.stdout + done.stderr)
        # the report and the sandbox publisher read named files, never the run folder as a whole: the store is not among them
        import report
        import publish
        for module in (report, publish):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("role-tokens", source)
            self.assertNotIn("rglob(", source)

    def test_the_hop_scripts_leave_authorized_keys_at_0600_and_replace_a_symlink_by_a_file(self):          # addendum 11: what leases.md and ios-mac.md say
        marker = "deepqa-hop-20261220-000000-aaaa-lease"
        line = remote.hop_line("AAAAdemo", [41001], marker)                                  # the line authorize-hop really writes, built by the module itself
        self.assertIn("permitopen=", line)
        for label, script, data in (("authorize", remote._HOP_AUTHORIZE_SCRIPT, line + "\n"), ("revoke", remote._HOP_REVOKE_SCRIPT, "")):
            with self.subTest(label):
                home = Path(tempfile.mkdtemp(prefix="deep-qa-hop-home-"))
                self.addCleanup(shutil.rmtree, str(home), True)
                (home / ".ssh").mkdir()
                elsewhere = home / "keys-elsewhere"
                elsewhere.write_text("ssh-ed25519 AAAAother other\n%s\n" % line.replace("AAAAdemo", "AAAAold"))
                os.chmod(str(elsewhere), 0o644)
                os.symlink(str(elsewhere), str(home / ".ssh/authorized_keys"))
                done = subprocess.run(["/bin/bash", "-c", script, "_", marker], input=data, capture_output=True, text=True, timeout=60, cwd="/",
                                      env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin"})
                self.assertEqual(done.returncode, 0, done.stderr)
                target = home / ".ssh/authorized_keys"
                self.assertFalse(target.is_symlink())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertIn("ssh-ed25519 AAAAother other", target.read_text())                              # every other line stays
                self.assertEqual(sum(1 for text in target.read_text().splitlines() if text.endswith(marker)), 1 if label == "authorize" else 0)
                self.assertIn("AAAAold", elsewhere.read_text())                                                # the file the link pointed at is not rewritten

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


class Rescue(RemoteBase):
    """Plan 6, task 11, A3-T6 part 3 (ruling D2): `remote.py rescue`, the command of the rescue timer. It reads the deadline's key file in the state home (no project), copies every run folder of the machine
    into `<state home>/deep-qa/rescue/<lease>/` through the very code of `pull`, and stops at its cap. The fake machine is the same local shell as above; the state home is a folder of its own."""

    make_remote_run = Pull.make_remote_run
    archive_of = Pull.archive_of
    SECRET = "SCW-SECRET-DEMO-0042"

    def setUp(self):
        super().setUp()
        self.state_home = Path(tempfile.mkdtemp(prefix="rescue-state-"))
        self.addCleanup(shutil.rmtree, str(self.state_home), True)
        self.elsewhere = Path(tempfile.mkdtemp(prefix="rescue-cwd-"))                          # the unit starts in a folder that is no project
        self.addCleanup(shutil.rmtree, str(self.elsewhere), True)
        self.key_path = self.elsewhere / KEY                                                   # the ssh key file's path (never read: ssh is the fake), not in the project
        self.state_environ = {"XDG_STATE_HOME": str(self.state_home), "DEEP_QA_SSH_KEY": str(self.key_path), "HOME": str(self.state_home)}
        self.write_key_file()

    def write_key_file(self, **changes):
        record = {"id": LEASE, "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "name": "deepqa-%s-abcd" % self.run_id, "server_id": "srv-1",
                  "price_per_hour": 0.077, "fee": 0.0, "created_at": "2026-12-18T10:00:00Z", "deadline_at": lease.iso(time.time() + 3600), "min_hours": 1, "trusted_id": False,
                  "ip": self.rec["ip"], "ssh_user": self.rec["ssh_user"]}
        record.update(changes)
        self.key_file = lease.write_env_file(self.root, record, self.SECRET, "project-demo", self.state_environ)
        return self.key_file

    def rescue(self, *extra, lease_id=LEASE, key_file=None, env=None):
        merged = {**self.state_environ, **(env or {})}
        return run_main(remote, "rescue", "--lease", lease_id, "--env-file", str(key_file or self.key_file), *extra, cwd=self.elsewhere, env=merged)

    def rescued(self, run=None):
        base = self.state_home / "deep-qa" / "rescue" / LEASE
        return base / run if run else base

    def another_run(self, run):
        """A second run folder on the machine: a copy of the first (the ledger chain does not name its folder)."""
        source = self.base / "project/.deep-qa/runs" / self.run_of_first
        shutil.copytree(str(source), str(source.parent / run))

    def two_runs(self):
        first, folder = self.make_remote_run()
        self.run_of_first = first
        other = "20261219-120000-beef"
        self.another_run(other)
        return first, other, folder

    def test_rescue_copies_every_run_folder_into_the_state_home_and_not_into_the_project(self):
        first, other, _folder = self.two_runs()
        before = self.tree(self.root)
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual(shown["schema"], "deep-qa/remote-rescue@1")
        self.assertEqual(sorted(r["run"] for r in shown["runs"]), sorted([first, other]))
        self.assertTrue(all(r["complete"] for r in shown["runs"]), shown)
        for run in (first, other):
            copy = self.rescued(run)
            self.assertTrue(ledger.verify(copy / "ledger.jsonl").ok, run)
            self.assertEqual((copy / "report.md").read_text(), "# report\n")
            self.assertEqual(stat.S_IMODE(os.stat(str(copy)).st_mode), 0o700, run)
            self.assertEqual(stat.S_IMODE(os.stat(str(copy / "report.md")).st_mode), 0o600, run)
            self.assertEqual(stat.S_IMODE(os.stat(str(copy / "evidence")).st_mode), 0o700, run)
        for level in (self.rescued(), self.rescued().parent, self.rescued().parent.parent):    # rescue/<lease>, rescue, deep-qa: ours, private
            self.assertEqual(stat.S_IMODE(os.stat(str(level)).st_mode), 0o700, str(level))
        self.assertEqual(sorted(os.listdir(str(self.rescued()))), sorted([first, other]))        # no staging folder is left
        self.assertEqual(self.tree(self.root), before)                                          # nothing, not even a folder, was made in the project
        self.assertFalse((self.root / ".deep-qa/remote").exists())
        self.assertEqual(os.listdir(str(self.elsewhere)), [])                                   # and none in the folder the unit started in
        for run in shown["runs"]:
            self.assertEqual(run["dir"], "deep-qa/rescue/%s/%s" % (LEASE, run["run"]))          # relative to the state home: the summary names no host and no absolute path

    def test_a_rescue_copy_leaves_the_runs_secrets_folder_out(self):
        first, folder = self.make_remote_run()
        (folder / "secrets").mkdir()
        os.chmod(str(folder / "secrets"), 0o700)
        (folder / "secrets/role-tokens.env").write_text("QA_ALICE_TOKEN=stored-jwt-value-0003\n")
        (folder / "evidence/secrets").mkdir()                                                   # a folder that merely has the name elsewhere is a result
        (folder / "evidence/secrets/note.txt").write_text("kept\n")
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)
        copy = self.rescued(first)
        self.assertFalse(os.path.lexists(str(copy / "secrets")))
        self.assertEqual((copy / "evidence/secrets/note.txt").read_text(), "kept\n")
        self.assertEqual(json.loads(done.stdout)["runs"][0]["left_out"], ["secrets"])
        self.assertNotIn("stored-jwt-value-0003", "".join(p.read_text() for p in self.rescued().rglob("*") if p.is_file()))
        self.assertNotIn("stored-jwt-value-0003", done.stdout + done.stderr)
        self.assertTrue((folder / "secrets/role-tokens.env").is_file())                         # the machine's own file is untouched

    def test_rescue_uses_the_same_remote_commands_as_a_plain_pull(self):
        first, _folder = self.make_remote_run()
        count = len(self.spawns)
        self.assertEqual(self.pull_of(first).returncode, 0)
        pulled = [a[-1] for a in self.spawns[count:]]
        count = len(self.spawns)
        self.assertEqual(self.rescue().returncode, 0)
        rescued = [a[-1] for a in self.spawns[count:]]
        for command in pulled:                                                                  # the exclusion lists and the archive command are `pull`'s, word for word
            self.assertIn(command, rescued)

    def pull_of(self, run):
        return self.remote("pull", "--lease", LEASE, "--run", run)

    def test_rescue_reaches_the_machine_only_with_the_key_files_facts_and_a_pinned_host_key(self):
        self.make_remote_run()
        self.spawns.clear()
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.spawns)
        for argv in self.spawns:
            self.assertEqual(argv[0], "ssh")
            self.assertEqual(argv[argv.index("-i") + 1], str(self.key_path))
            self.assertEqual(argv[argv.index("-l") + 1], self.rec["ssh_user"])
            self.assertEqual(argv[argv.index("--") + 1], self.rec["ip"])
            self.assertIn("UserKnownHostsFile=%s" % self.key_file.with_name(LEASE + ".known_hosts"), argv)
            self.assertEqual(argv[1:3], ["-F", os.devnull])
            joined = " ".join(argv)
            self.assertNotIn(str(self.root), joined)                                           # the project is no part of it
            self.assertNotIn(self.SECRET, joined)                                              # and neither is the key of the deadline
        self.assertNotIn(self.SECRET, done.stdout + done.stderr)
        self.assertNotIn(self.rec["ip"], done.stdout + done.stderr)

    def test_rescue_stops_at_its_cap_and_leaves_the_deletion_deadline_untouched(self):
        self.assertEqual((remote.RESCUE_CAP_S, lease.RESCUE_CAP_S), (600, 600))                 # the hard cap is ten minutes, and the timer's unit says the same
        first, other, _folder = self.two_runs()
        self.spawn_hook = lambda command: "exec sleep 30" if "tar -cf -" in command else None  # a pull that never ends
        begun = time.monotonic()
        key_before = self.key_file.read_bytes()
        records_before = (self.root / ".deep-qa/leases.json").read_bytes() if (self.root / ".deep-qa/leases.json").exists() else None
        manager_calls = []
        with mock.patch.object(remote, "RESCUE_CAP_S", 2.0), mock.patch.object(lease, "RUNNER", lambda *a, **k: manager_calls.append(a) or (0, "", "")), \
                mock.patch.object(lease, "PUSH", lambda *a, **k: manager_calls.append(a) or (0, "")):
            done = self.rescue()
        self.assertEqual(manager_calls, [])                                                    # the rescue never calls the timer manager, the cloud or a delete: the deadline's unit is not its business
        self.assertEqual(self.key_file.read_bytes(), key_before)                               # and the key file the deadline reads is not changed
        if records_before is not None:
            self.assertEqual((self.root / ".deep-qa/leases.json").read_bytes(), records_before)
        self.assertLess(time.monotonic() - begun, 20)                                           # cut by the cap, not by the 30 seconds of the fake
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("cap", done.stderr)
        shown = json.loads(done.stdout)
        self.assertEqual([r["run"] for r in shown["runs"] if r.get("complete")], [])
        self.assertTrue(shown["cut"])
        self.assertEqual(os.listdir(str(self.rescued())), [])                                    # no half copy and no staging folder
        self.assertTrue((self.base / "project/.deep-qa/runs" / first / "ledger.jsonl").is_file())      # the machine's folders are only read

    def test_rescue_refuses_an_archive_that_does_not_unpack_safely(self):
        first, other, _folder = self.two_runs()
        outside = self.state_home / "escaped.txt"
        crafted = self.home / "crafted.tar"
        crafted.write_bytes(self.archive_of([(other + "/", tarfile.DIRTYPE, None), (other + "/ok.txt", tarfile.REGTYPE, b"fine"), (other + "/../../../escaped.txt", tarfile.REGTYPE, b"bad")], other))
        self.spawn_hook = lambda command: "cat %s" % crafted if "tar -cf -" in command and command.rstrip().endswith(other) else None
        done = self.rescue()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertFalse(outside.exists())
        self.assertFalse(self.rescued(other).exists())
        self.assertEqual(os.listdir(str(self.rescued())), [first])                                # the other run is copied: one bad folder does not cost the rest
        shown = json.loads(done.stdout)
        failed, = [r for r in shown["runs"] if r["run"] == other]
        self.assertFalse(failed["copied"])
        self.assertIn("refused", failed["error"])

    def test_a_second_rescue_never_overwrites_the_first(self):
        first, _folder = self.make_remote_run()
        self.assertEqual(self.rescue().returncode, 0)
        (self.rescued(first) / "mine.txt").write_text("keep me\n")
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sorted(os.listdir(str(self.rescued()))), [first, first + ".2"])
        self.assertEqual((self.rescued(first) / "mine.txt").read_text(), "keep me\n")

    def test_a_copy_whose_ledger_does_not_verify_is_kept_and_marked(self):
        first, folder = self.make_remote_run()
        (folder / "ledger.jsonl").write_text((folder / "ledger.jsonl").read_text().replace('"quick"', '"deep"', 1))
        done = self.rescue()
        self.assertEqual(done.returncode, 5, done.stderr)                                       # a torn ledger of a live run: better a marked copy than none
        self.assertTrue((self.rescued(first) / "incomplete.json").is_file())
        self.assertFalse(json.loads(done.stdout)["runs"][0]["complete"])

    def test_rescue_does_nothing_for_a_lease_that_is_gone_or_past_its_deadline(self):
        self.make_remote_run()
        self.spawns.clear()
        self.key_file.unlink()
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)                                        # the key file went with the machine: nothing to do, and no ssh
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.rescued().exists())
        self.write_key_file(deadline_at=lease.iso(time.time() - 5))
        done = self.rescue()
        self.assertEqual(done.returncode, 0, done.stderr)                                        # past the deadline the machine is being deleted: the rescue never starts a copy then
        self.assertEqual(self.spawns, [])
        self.assertIn("deadline", json.loads(done.stdout)["skipped"])

    def test_rescue_needs_the_facts_the_key_file_of_an_older_lease_lacks(self):
        self.make_remote_run()
        self.spawns.clear()
        text = self.key_file.read_text()
        self.key_file.write_text("".join(l + "\n" for l in text.splitlines() if not l.startswith(("DEEP_QA_LEASE_ADDRESS", "DEEP_QA_LEASE_LOGIN", "DEEP_QA_LEASE_SSH_KEY"))))
        os.chmod(str(self.key_file), 0o600)
        done = self.rescue()
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertEqual(self.spawns, [])
        self.assertIn("address", done.stderr)

    def test_rescue_refuses_a_key_file_that_is_not_the_leases_own_or_not_private(self):
        self.make_remote_run()
        self.spawns.clear()
        stray = self.root / (LEASE + ".env")
        stray.write_text(self.key_file.read_text())
        os.chmod(str(stray), 0o600)
        self.assertEqual(self.rescue(key_file=stray).returncode, 2)                              # a file in the project is not the key file
        self.assertEqual(self.rescue(lease_id="lease-ffffffff").returncode, 2)                    # a lease id the file is not named for
        os.chmod(str(self.key_file), 0o644)
        done = self.rescue()
        self.assertEqual(done.returncode, 5, done.stderr)                                        # it holds the key: not mode 0600, not read
        self.assertEqual(self.spawns, [])

    def test_rescue_refuses_a_state_home_that_is_inside_the_project_the_key_file_names(self):
        first, _folder = self.make_remote_run()
        self.spawns.clear()
        text = self.key_file.read_text()
        inside = Path(tempfile.mkdtemp(prefix="rescue-project-"))
        self.addCleanup(shutil.rmtree, str(inside), True)
        home = inside / "state"
        shutil.copytree(str(self.state_home), str(home))
        lines = [("DEEP_QA_LEASE_ROOT=%s" % os.fsencode(str(inside)).hex()) if l.startswith("DEEP_QA_LEASE_ROOT=") else l for l in text.splitlines()]
        key = home / "deep-qa/leases" / self.key_file.parent.name / (LEASE + ".env")
        key.write_text("\n".join(lines) + "\n")
        os.chmod(str(key), 0o600)
        done = self.rescue(key_file=key, env={"XDG_STATE_HOME": str(home)})
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("project", done.stderr)
        self.assertEqual(self.spawns, [])
        self.assertFalse((home / "deep-qa/rescue").exists())

    def test_the_rescue_subcommand_needs_no_project_and_the_real_script_runs_it(self):
        self.key_file.unlink()
        env = {**self.state_environ, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        done = run_py(Path(remote.__file__), "rescue", "--lease", LEASE, "--env-file", str(self.key_file), cwd=self.elsewhere, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.listdir(str(self.elsewhere)), [])                                    # no `.deep-qa` was made where the unit started
        self.assertTrue(json.loads(done.stdout)["skipped"].startswith("no key file"))


class Hop(RemoteBase):
    """plan 6, B7: `remote.py authorize-hop` and `revoke-hop` put one restricted, marker-tagged line into the login's `authorized_keys` of a Docker host and take it out again. The remote shell is a local bash in a
    temp home folder, so the script that edits the file runs for real; the sandbox's ports are read by the plugin's own `sandbox.py ports` from a planted `env.json`."""
    HOP = FIXTURES / "hop"
    RUN = "20261220-101500-abcd"
    OTHER_RUN = "20261220-111500-ef01"
    MARKER = "deepqa-hop-%s-%s" % (RUN, LEASE)
    PORTS = {"web": {"3000": 41001}, "api": {"8080": 41002}}

    def setUp(self):
        super().setUp()
        shutil.copytree(str(self.plugin_repo), str(self.base / "plugin"), ignore=shutil.ignore_patterns(".git"))
        for run in (self.RUN, self.OTHER_RUN):
            self.plant_sandbox(run, self.PORTS)
        self.keys = self.home / ".ssh" / "authorized_keys"
        self.keys.parent.mkdir(mode=0o700)
        self.keys.write_text((self.HOP / "controller_authorized_keys").read_text())
        os.chmod(str(self.keys), 0o600)
        self.controller_line = (self.HOP / "controller_authorized_keys").read_text()

    def plant_sandbox(self, run, services):
        import sandbox
        folder = self.base / "project" / ".deep-qa" / "runs" / run
        folder.mkdir(parents=True, exist_ok=True)
        env = {"schema": sandbox.ENV_SCHEMA, "project": "demo", "compose_files": [], "services": services, "seeds": [], "forwarder": None, "network": None}
        (folder / "env.json").write_text(json.dumps(env))

    def key_text(self, name="hop_ed25519.pub"):
        return (self.HOP / name).read_text()

    def key_blob(self, name="hop_ed25519.pub"):
        return self.key_text(name).split()[1]

    def authorize(self, stdin, ports="41001,41002", run=None, lease_id=LEASE):
        return self.with_stdin("authorize-hop", lease_id, self.RUN if run is None else run, ports, stdin)

    def with_stdin(self, command, lease_id, run, ports, stdin):
        merged = dict(self.environ)
        merged.update(GIT_ENV)
        args = ["--root", str(self.root), command, "--lease", lease_id, "--run", run]
        if ports is not None:
            args += ["--ports", ports]
        return run_main(remote, *args, cwd=self.root, env=merged, stdin=stdin)

    def revoke(self, run=None, lease_id=LEASE):
        return self.with_stdin("revoke-hop", lease_id, run or self.RUN, None, "")

    def lines(self):
        return self.keys.read_text().splitlines()

    def restricted(self, key, ports=("41001", "41002"), marker=None):
        opens = ",".join('permitopen="127.0.0.1:%s"' % p for p in ports)
        return 'restrict,port-forwarding,%s,command="/bin/false" ssh-ed25519 %s %s' % (opens, key, marker or self.MARKER)

    def test_authorize_hop_appends_one_restricted_line_with_one_permitopen_per_port_and_the_marker_and_keeps_the_controllers_own_line(self):
        done = self.authorize(self.key_text())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.lines(), [self.controller_line.strip(), self.restricted(self.key_blob())])
        self.assertEqual(self.keys.read_text(), self.controller_line + self.restricted(self.key_blob()) + "\n")       # the controller's bytes first and unchanged
        self.assertEqual(stat.S_IMODE(os.stat(str(self.keys)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(str(self.keys.parent)).st_mode), 0o700)
        shown = json.loads(done.stdout)
        self.assertEqual(shown, {"schema": "deep-qa/remote-hop@1", "action": "authorize", "lease": LEASE, "run": self.RUN, "ports": [41001, 41002], "marker": self.MARKER, "replaced": False})
        self.assertNotIn(self.key_blob(), done.stdout + done.stderr)                          # only the marker names the line: the key is not echoed
        notes = [e["detail"] for e in ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl") if e["event"] == "note"]
        self.assertEqual(notes[-1], {"remote": "authorize-hop", "lease": LEASE, "run": self.RUN, "ports": [41001, 41002], "replaced": False})
        for argv in self.spawns:
            self.assertNotIn(self.key_blob(), " ".join(argv))                                 # the key travels on standard input, never in an argument
        self.assertFalse([w for argv in self.spawns for w in argv if w in ("-L", "-R", "-D")])

    def test_a_key_with_a_comment_or_a_trailing_newline_is_taken_as_its_type_and_blob_only(self):
        for text in (self.key_text("hop_ed25519_no_comment.pub"), self.key_text().rstrip("\n"), self.key_text() + "\n"):
            self.keys.write_text(self.controller_line)
            done = self.authorize(text)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.lines()[1], self.restricted(self.key_blob()))

    def test_authorize_hop_refuses_an_rsa_key_a_key_with_options_two_lines_and_a_port_the_run_does_not_publish(self):
        before = self.keys.read_bytes()
        blob = self.key_blob()
        for what, text in (("rsa", self.key_text("rsa.pub")), ("options", self.key_text("with_options.pub")), ("two lines", self.key_text("two_lines.pub")), ("empty", ""),
                           ("a comment with a space", "ssh-ed25519 %s two words\n" % blob), ("a blob of another type", "ssh-ed25519 %s\n" % self.key_blob("rsa.pub")),
                           ("a short blob", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5\n"), ("options in front", 'restrict ssh-ed25519 %s\n' % blob), ("a NUL", "ssh-ed25519 %s\x00\n" % blob),
                           ("a blank line first", "\n" + self.key_text()), ("a carriage return", "ssh-ed25519 %s\r\n\r\n" % blob)):
            self.spawns.clear()
            done = self.authorize(text)
            self.assertEqual(done.returncode, 2, "%s: %s" % (what, done.stderr))
            self.assertEqual(self.spawns, [], what)                                           # a key that is refused costs no ssh call
            self.assertEqual(self.keys.read_bytes(), before, what)
        for ports in ("41003", "41001,41003", "22", "3000"):                                    # 3000 is the container's own port: only the published host port counts
            done = self.authorize(self.key_text(), ports=ports)
            self.assertEqual(done.returncode, 2, "%s: %s" % (ports, done.stderr))
            self.assertIn("not published", done.stderr)
            self.assertEqual(self.keys.read_bytes(), before, ports)
        self.assertEqual(self.authorize(self.key_text()).returncode, 0)

    def test_authorize_hop_refuses_bad_ports_a_bad_run_and_a_lease_that_is_not_usable(self):
        before = self.keys.read_bytes()
        for ports in ("", "abc", "0", "65536", "41001,,41002", "41001,41001", "-1", " 41001", ",".join(str(40000 + n) for n in range(17))):
            self.spawns.clear()
            done = self.authorize(self.key_text(), ports=ports)
            self.assertEqual(done.returncode, 2, "%r: %s" % (ports, done.stderr))
            self.assertEqual(self.spawns, [], ports)
        for run in ("x", "../x", self.RUN + "/..", ""):
            done = self.authorize(self.key_text(), run=run)
            self.assertEqual(done.returncode, 2, run)
        self.assertEqual(self.authorize(self.key_text(), lease_id="lease-unknown").returncode, 2)
        self.set_lease(deleted_at="2026-12-20T10:00:00Z")
        self.assertEqual(self.authorize(self.key_text()).returncode, 4)
        self.assertEqual(self.keys.read_bytes(), before)

    def test_a_run_without_a_sandbox_or_with_no_published_port_is_a_failure_that_changes_nothing(self):
        before = self.keys.read_bytes()
        done = self.authorize(self.key_text(), run="20261220-121500-0000")                      # no such run on the machine
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertEqual(self.keys.read_bytes(), before)
        self.plant_sandbox(self.RUN, {})
        done = self.authorize(self.key_text())
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("publishes no port", done.stderr)
        self.assertEqual(self.keys.read_bytes(), before)

    def test_authorize_hop_replaces_an_older_line_with_the_same_marker(self):
        self.assertEqual(self.authorize(self.key_text("hop_ed25519.pub")).returncode, 0)
        other = self.authorize(self.key_text(), run=self.OTHER_RUN)                          # another run's line stays
        self.assertEqual(other.returncode, 0, other.stderr)
        newer = (self.HOP / "hop_ed25519.pub").read_text().replace(self.key_blob(), self.key_blob("hop_ed25519.pub")[:-4] + "ABCD")
        done = self.authorize(newer, ports="41002")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(json.loads(done.stdout)["replaced"])
        other_marker = "deepqa-hop-%s-%s" % (self.OTHER_RUN, LEASE)
        self.assertEqual(self.lines(), [self.controller_line.strip(), self.restricted(self.key_blob(), marker=other_marker), self.restricted(newer.split()[1], ports=("41002",))])
        self.assertEqual(len([l for l in self.lines() if l.endswith(" " + self.MARKER)]), 1)

    def test_revoke_hop_removes_the_marker_line_only_and_nothing_else(self):
        self.authorize(self.key_text())
        self.authorize(self.key_text(), run=self.OTHER_RUN)
        self.keys.write_text(self.keys.read_text() + "# a comment that is not ours\n\nssh-ed25519 %s deepqa-hop-note\n" % self.key_blob())
        kept = [l for l in self.keys.read_text().split("\n") if not l.endswith(" " + self.MARKER)]
        done = self.revoke()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"schema": "deep-qa/remote-hop@1", "action": "revoke", "lease": LEASE, "run": self.RUN, "marker": self.MARKER, "removed": True})
        self.assertEqual(self.keys.read_text().split("\n"), kept)
        self.assertEqual(stat.S_IMODE(os.stat(str(self.keys)).st_mode), 0o600)
        self.assertEqual(self.controller_line.strip(), self.lines()[0])
        again = self.revoke()                                                                # a second revoke finds nothing and is no failure
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertFalse(json.loads(again.stdout)["removed"])
        self.assertEqual(self.keys.read_text().split("\n"), kept)
        self.assertFalse([p for p in self.keys.parent.iterdir() if p.name != "authorized_keys"])        # no temporary file is left

    def test_revoke_hop_without_an_authorized_keys_file_creates_none(self):
        self.keys.unlink()
        self.keys.parent.rmdir()
        done = self.revoke()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(json.loads(done.stdout)["removed"])
        self.assertFalse((self.home / ".ssh").exists())

    def test_a_failed_ssh_call_names_the_step_and_never_the_address_or_the_login(self):
        before = self.keys.read_bytes()
        self.spawn_hook = lambda command: "echo 'ubuntu@203.0.113.9: Permission denied (publickey).' >&2; exit 255"
        for call in (lambda: self.authorize(self.key_text()), self.revoke):
            done = call()
            self.assertEqual(done.returncode, 4, done.stderr)
            for text in (done.stdout, done.stderr):
                self.assertNotIn("203.0.113.9", text)
                self.assertNotIn("ubuntu", text)
        self.assertEqual(self.keys.read_bytes(), before)

    def test_the_commands_are_plain_subcommands_of_the_script(self):
        parser = remote.build_parser()
        self.assertEqual(parser.parse_args(["authorize-hop", "--lease", "L1", "--run", self.RUN, "--ports", "1,2"]).command_name, "authorize-hop")
        self.assertEqual(parser.parse_args(["revoke-hop", "--lease", "L1", "--run", self.RUN]).command_name, "revoke-hop")
        for attr in ("yes", "names", "key", "key_file"):
            self.assertFalse(hasattr(parser.parse_args(["authorize-hop", "--lease", "L1", "--run", self.RUN, "--ports", "1"]), attr), attr)      # the key comes on standard input, not from an option


class Process(RemoteBase):
    def test_the_script_is_a_command_with_the_documented_subcommands(self):
        done = run_py(DEEPQA / "remote.py", "--help", cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        for word in ("push", "secrets", "exec", "put", "get", "pull", "status"):
            self.assertIn(word, done.stdout)
        failed = run_py(DEEPQA / "remote.py", "--root", str(self.root), "status", "--lease", "lease-unknown", cwd=self.root)
        self.assertEqual(failed.returncode, 2, failed.stderr)


class NumberedPullDocs(unittest.TestCase):
    """The documented last pull of a run with a periodic copy must be one that works (a plain pull of an existing copy exits 2)."""

    def test_the_final_pull_of_the_scenario_after_the_loop_is_numbered(self):
        text = (PLUGIN / "skills/examples/references/scenarios/remote-run.md").read_text(encoding="utf-8")
        section = text[text.index("## 5. RS5"):text.index("## 6. RS6")]
        self.assertIn("/loop 30m", section)
        commands = [line for line in section.splitlines() if "remote.py\" pull" in line and line.startswith("$")]
        self.assertTrue(commands)
        for line in commands:
            self.assertIn("--numbered", line)                                                              # after the loop, a plain pull would exit 2
        self.assertIn("already exists", section)

    def pull_lines(self, section):
        return [line for line in section.splitlines() if "remote.py\"" in line and " pull " in line and "--lease" in line]

    def test_the_orchestrators_rs5_pulls_numbered_and_says_how_to_find_the_copy(self):
        text = (PLUGIN / "skills/deep-qa/SKILL.md").read_text(encoding="utf-8")
        section = text[text.index("### RS5."):text.index("### RS6.")]
        flat = " ".join(section.split())
        commands = self.pull_lines(section)
        self.assertTrue(commands)
        for line in commands:
            self.assertIn("--numbered", line)                                                              # after the loop's first copy a plain pull exits 2
        for words in ("/loop 30m", "exits 2", "a pull that is repeated after a failure is `--numbered` too", "the folder the summary names (`dir`)", "plain `pull`", "[remote](references/remote.md)"):
            self.assertIn(words, flat)

    def test_the_pilot_protocol_pulls_numbered_and_reads_the_copy_its_summary_names(self):
        text = (PLUGIN / "skills/deep-qa/references/pilots.md").read_text(encoding="utf-8")
        flat = " ".join(text.split())
        step = flat[flat.index("**Pull.**"):flat.index("**Compare.**")]
        for words in ("--numbered", "A pull that is repeated after a failure is `--numbered` too", "the folder the summary names (`dir`)", "`$PULLED`", "newest complete copy", "no periodic copy"):
            self.assertIn(words, step)
        block = text.split("```bash\n", 1)[1].split("```", 1)[0]
        commands = self.pull_lines(block)
        self.assertEqual(len(commands), 1)
        self.assertIn("--numbered", commands[0])
        readers = [line for line in block.splitlines() if "pilot.py\" --root" in line]
        self.assertEqual(len(readers), 3)                                                                  # compare, calibrate and audit read the copy the summary names, never the first one
        for line in readers:
            self.assertIn('"$PULLED', line)
            self.assertNotIn("runs/$REMOTE_RUN", line)
        self.assertIn("`$PULLED` is", flat)

    def test_the_reference_says_what_the_last_pull_is_and_what_the_age_is(self):
        text = (PLUGIN / "skills/deep-qa/references/remote.md").read_text(encoding="utf-8")
        for words in ("The last pull of such a run is `--numbered` too", "does not let this pull be skipped", "`earlier_incomplete`", "refuse (exit 2) a copy that holds `incomplete.json`"):
            self.assertIn(words, text)
        self.assertNotIn("can skip the next one", text)
        for line in self.pull_lines(text.split("```bash\n", 1)[1].split("```", 1)[0]):               # the sequence of commands at the top: its pull is the final one
            self.assertIn("--numbered", line)


class RescueDocs(unittest.TestCase):
    """What the docs say about the rescue timer is what the code does: the commands parse, the numbers are the constants, and the ns/KVM note and the copies' place are written down."""

    def read(self, name):
        return " ".join((PLUGIN / name).read_text(encoding="utf-8").split())

    def test_remote_md_documents_the_command_its_exits_and_where_a_copy_is_found(self):
        flat = self.read("skills/deep-qa/references/remote.md")
        section = flat[flat.index("## `rescue`"):flat.index("## One lease for the server half and Android")]
        for words in ("needs **no project**", "deep-qa/rescue/<lease>/<run>", "mode 0700", "It is `pull`", "secrets/` folder", "never overwrites the first", "`<run>.2`", "600 seconds", "RuntimeMaxSec",
                      "never in the last minute", "Exit codes", "move it into the project by hand", "armed only for a Docker host", "never removed automatically"):
            self.assertIn(words, section)
        self.assertIn("--env-file", build_rescue_example(self))
        parsed = remote.build_parser().parse_args(["rescue", "--lease", LEASE, "--env-file", "/state/deep-qa/leases/" + "a" * 32 + "/" + LEASE + ".env"])
        self.assertEqual((parsed.command_name, parsed.lease), ("rescue", LEASE))
        self.assertEqual((remote.RESCUE_CAP_S, lease.RESCUE_LEAD_S // 60, lease.RESCUE_MIN_LEASE_S // 60), (600, 20, 40))

    def test_leases_md_documents_the_timer_the_three_lines_and_the_other_leases(self):
        flat = self.read("skills/deep-qa/references/leases.md")
        section = flat[flat.index("### The rescue timer"):flat.index("What each survives:")]
        for words in ("`deepqa-rescue-<lease id>`", "20 minutes before the deletion deadline", "RuntimeMaxSec=600", "never waits for the rescue", "less than 40 minutes", "DEEP_QA_LEASE_ADDRESS", "DEEP_QA_LEASE_LOGIN",
                      "DEEP_QA_LEASE_SSH_KEY", "never its content", "<lease>.known_hosts", "deep-qa/rescue/<lease id>/<run>", "only when it is empty", "never removed automatically",
                      "remove it by hand", "Namespace lease", "behave exactly as before"):
            self.assertIn(words, section)

    def test_the_scenario_and_the_readme_name_the_rescue_and_its_limit(self):
        self.assertIn("rescue timer", self.read("skills/examples/references/scenarios/remote-run.md"))
        self.assertIn("still loses the last 20 minutes", self.read("README.md"))


def build_rescue_example(test):
    text = (PLUGIN / "skills/deep-qa/references/remote.md").read_text(encoding="utf-8")
    lines = [line for line in text.split("```bash\n", 1)[1].split("```", 1)[0].splitlines() if 'remote.py" rescue' in line]
    test.assertEqual(len(lines), 1)
    return lines[0]


if __name__ == "__main__":
    unittest.main()
