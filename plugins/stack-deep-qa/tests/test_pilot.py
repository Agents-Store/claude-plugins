"""Plan 6, task 10: `pilot.py` (`audit`, `calibrate`, `compare`: importers) and `pilot_env.py` (the local values of a pilot's stack: writes one private file, not an importer).

Everything here is demo data: the project is `demo-shop`, the hosts are `example.com` names and loopback, and every value shaped like a live credential is built from fragments at run time,
so no file of the tests holds a whole one."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import importkit
import ledger
import paths
import pilot
import pilot_env
import secrets_scrub
import state
import tools

RUN = "20261220-101500-abcd"
START = 1766225700                      # the epoch second of the first entry of the demo ledgers
LEASE = "metal-0123abcd"


def live_values():
    """Values shaped like a live credential, built from fragments (the one test of `secrets_scrub.production_shaped` says they are)."""
    return {"stripe": "".join(("sk_", "live_", "A1b2C3d4E5f6G7h8I9j0K1l2")), "github": "".join(("ghp", "_", "a1B2c3D4e5" * 4)),
            "telegram": "".join(("123456789", ":", "AAH", "x1y2z3" * 6))}


SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: 20
targets:
  - id: shop-local
    kind: url
    match: http://127.0.0.1:3000
    env: local
    classes: [observe, mutate, active-scan]
  - id: shop-live
    kind: url
    match: https://shop.example.com
    env: production
    classes: [observe]
  - id: shop-stage
    kind: url
    match: https://staging.example.com
    env: staging
    classes: [observe, mutate]
"""

COMPOSE = """services:
  app:
    image: demo-shop:dev
    environment:
      DATABASE_URL: ${DATABASE_URL}
      JWT_SECRET: ${JWT_SECRET}
      STRIPE_SECRET_KEY: ${STRIPE_SECRET_KEY:-}
      REDIS_URL: ${REDIS_URL:-redis://localhostPORT_R}
      NODE_ENV: ${NODE_ENV:-development}
      SEND_UPDATES: ${SEND_UPDATES:-true}
      FROM_DOT_ENV_ONLY: ${FROM_DOT_ENV_ONLY:-}
  db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
  cache:
    image: redis:7
""".replace("PORT_R", ":" + "6379")   # no host and port in one literal

ENV_EXAMPLE = """# demo values
DATABASE_URL=postgres://demo:changeme@localhostPORT_D/demo
JWT_SECRET=changeme
STRIPE_SECRET_KEY=
OPENAI_API_KEY=
POSTGRES_PASSWORD=changeme
""".replace("PORT_D", ":" + "5432")

DOT_ENV_SENTINEL = "dot-env-sentinel-value-17"


def call(*argv, env=None):
    """`pilot.main(argv)` in this process: `(exit code, stdout, stderr)`."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with mock.patch.dict(os.environ, env or {}):
            code = pilot.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def call_env(*argv, env=None):
    """`pilot_env.main(argv)` in this process: `(exit code, stdout, stderr)`."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with mock.patch.dict(os.environ, env or {}):
            code = pilot_env.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def read_env_file(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, _sep, value = line.partition("=")
            values[name] = value
    return values


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        (self.root / ".deep-qa").joinpath("scope.yml").write_text(SCOPE, encoding="utf-8")
        self.clock = START
        guard = secrets_scrub.active(self.root)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    @property
    def ledger_path(self):
        return self.run_dir / "ledger.jsonl"

    def add(self, event, at=0, **fields):
        """One ledger entry, `at` seconds after the start of the demo run."""
        return ledger.append(self.ledger_path, event, fields, clock=lambda: START + at)

    def plan(self):
        (self.run_dir / "plan.json").write_text(json.dumps({"schema": state.SCHEMA, "run_id": RUN, "mode": "quick", "token_budget": 2000000, "tasks": []}), encoding="utf-8")

    def confirmed(self, text=SCOPE, at=1):
        import hashlib
        return self.add("scope.confirmed", at, scope_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), answer="yes")

    def start(self, target_id, cls, at, surface="web", **extra):
        return self.add("action.start", at, target_id=target_id, surface=surface, flow="f1", argv=["demo-tool", "--note", "ARGV-TEXT-MARK"], **{"class": cls}, **extra)

    def end(self, started, seconds, at):
        return self.add("action.end", at, start_seq=started["seq"], exit_code=0, duration_s=seconds)


class EnvTests(Base):
    def project(self, compose=COMPOSE, example=ENV_EXAMPLE):
        (self.root / "docker-compose.yml").write_text(compose, encoding="utf-8")
        if example is not None:
            (self.root / ".env.example").write_text(example, encoding="utf-8")
        (self.root / ".env").write_text("FROM_DOT_ENV_ONLY=%s\nJWT_SECRET=%s\n" % (DOT_ENV_SENTINEL, DOT_ENV_SENTINEL), encoding="utf-8")
        (self.root / ".env.local").write_text("FROM_DOT_ENV_ONLY=%s\n" % DOT_ENV_SENTINEL, encoding="utf-8")

    def env(self, *extra, environ=None):
        return call_env("--root", str(self.root), "--compose", str(self.root / "docker-compose.yml"), *extra, env=environ)

    @property
    def target(self):
        return self.root / ".deep-qa/env/pilot.env"

    def test_env_never_writes_a_production_shaped_value(self):
        self.project()
        for label, value in live_values().items():
            self.assertTrue(secrets_scrub.production_shaped(value), label)
            # a default of `.env.example`
            (self.root / ".env.example").write_text(ENV_EXAMPLE.replace("STRIPE_SECRET_KEY=\n", "STRIPE_SECRET_KEY=%s\n" % value), encoding="utf-8")
            code, out, err = self.env()
            self.assertEqual(code, 4, (label, err))
            self.assertIn("STRIPE_SECRET_KEY", err)
            self.assertNotIn(value, out + err)                                              # the refusal names the variable, never the value
            self.assertFalse(self.target.exists(), label)
            # the third-party default of a name `env` would leave empty is a refusal too: a live key in a template is a leak the owner must see
            (self.root / ".env.example").write_text(ENV_EXAMPLE, encoding="utf-8")
            # a value of `--set`
            code, out, err = self.env("--set", "SEND_UPDATES=%s" % value)
            self.assertEqual(code, 4, (label, err))
            self.assertIn("SEND_UPDATES", err)
            self.assertNotIn(value, out + err)
            self.assertFalse(self.target.exists(), label)
            # a value `env` would take from the process environment (a plain name)
            code, out, err = self.env("--from-env", "NODE_ENV", environ={"NODE_ENV": value})          # fw-remote: the environment is read for a name only when `--from-env` names it
            self.assertEqual(code, 4, (label, err))
            self.assertIn("NODE_ENV", err)
            self.assertNotIn(value, out + err)
            self.assertFalse(self.target.exists(), label)
        # a live key in the environment under a name `env` leaves empty is not taken, so it is not a refusal
        code, out, err = self.env(environ={"STRIPE_SECRET_KEY": live_values()["stripe"]})
        self.assertEqual(code, 0, err)
        self.assertNotIn(live_values()["stripe"], self.target.read_text(encoding="utf-8"))
        for value in read_env_file(self.target).values():
            self.assertFalse(secrets_scrub.production_shaped(value))

    def test_env_writes_local_values_in_a_private_file_and_prints_names_only(self):
        self.project()
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(os.stat(str(self.target)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(str(self.root / ".deep-qa/env")).st_mode), 0o700)
        values = read_env_file(self.target)
        self.assertEqual(set(values), {"DATABASE_URL", "JWT_SECRET", "STRIPE_SECRET_KEY", "REDIS_URL", "NODE_ENV", "SEND_UPDATES", "FROM_DOT_ENV_ONLY", "POSTGRES_PASSWORD"})        # OPENAI_API_KEY is in the example only: Compose does not read it, so it is not written
        self.assertGreaterEqual(len(values["JWT_SECRET"]), 43)                                 # secrets.token_urlsafe(32)
        self.assertNotEqual(values["JWT_SECRET"], "changeme")
        self.assertGreaterEqual(len(values["POSTGRES_PASSWORD"]), 43)
        self.assertEqual(values["STRIPE_SECRET_KEY"], "")                                       # third-party keys stay empty
        self.assertEqual(values["DATABASE_URL"], "postgres://demo:%s@db:5432/demo" % values["POSTGRES_PASSWORD"])      # the service name, the database's own generated password
        self.assertEqual(values["REDIS_URL"], "redis://cache:6379")
        self.assertEqual((values["NODE_ENV"], values["SEND_UPDATES"]), ("development", "true"))
        # names only: not one value on standard output or error, and the report lists every name once under what was done to it
        for value in values.values():
            if value:
                self.assertNotIn(value, out + err)
        report = json.loads(out)
        self.assertEqual(report["file"], ".deep-qa/env/pilot.env")
        self.assertEqual(sorted(report["generated"]), ["JWT_SECRET", "POSTGRES_PASSWORD"])
        self.assertEqual(sorted(report["third_party_empty"]), ["STRIPE_SECRET_KEY"])
        self.assertEqual(sorted(report["urls"]), ["DATABASE_URL", "REDIS_URL"])
        self.assertIn("NODE_ENV", report["defaults"])
        listed = [name for key in ("generated", "generated_explicit", "shaped", "third_party_empty", "urls", "defaults", "set", "from_environment", "empty") for name in report[key]]
        self.assertEqual(sorted(listed), sorted(values))

    def test_env_never_reads_the_projects_own_dot_env_files(self):
        self.project()
        opened = []
        real_open = os.open

        def spy(path, *args, **kwargs):
            opened.append(os.path.basename(str(path)))
            return real_open(path, *args, **kwargs)

        with mock.patch("os.open", spy), mock.patch("builtins.open", wraps=open) as plain:
            code, out, err = self.env()
            opened += [os.path.basename(str(call_.args[0])) for call_ in plain.call_args_list if call_.args]
        self.assertEqual(code, 0, err)
        self.assertEqual([name for name in opened if name in (".env", ".env.local")], [])
        self.assertNotIn(DOT_ENV_SENTINEL, self.target.read_text(encoding="utf-8"))
        self.assertEqual(read_env_file(self.target)["FROM_DOT_ENV_ONLY"], "")
        self.assertIn(".env.example", opened)

    def test_env_refuses_to_overwrite_without_force_and_set_overrides_a_default(self):
        self.project()
        self.assertEqual(self.env()[0], 0)
        first = self.target.read_text(encoding="utf-8")
        code, out, err = self.env()
        self.assertEqual(code, 4, err)
        self.assertIn("--force", err)
        self.assertEqual(self.target.read_text(encoding="utf-8"), first)
        code, out, err = self.env("--force", "--set", "SEND_UPDATES=false")
        self.assertEqual(code, 0, err)
        again = read_env_file(self.target)
        self.assertEqual(again["SEND_UPDATES"], "false")
        self.assertNotEqual(self.target.read_text(encoding="utf-8"), first)                    # new generated values
        self.assertEqual(stat.S_IMODE(os.stat(str(self.target)).st_mode), 0o600)
        self.assertIn("SEND_UPDATES", json.loads(out)["set"])

    def test_env_refuses_a_state_folder_that_is_a_link_and_a_compose_file_that_is_not_plain(self):
        self.project()
        outside = make_project(self, {})
        os.symlink(str(outside), str(self.root / ".deep-qa/env"))
        code, out, err = self.env()
        self.assertEqual(code, 5, err)
        self.assertEqual(list(outside.iterdir()), [])
        os.unlink(str(self.root / ".deep-qa/env"))
        os.symlink(str(self.root / "docker-compose.yml"), str(self.root / "linked.yml"))
        code, out, err = call_env("--root", str(self.root), "--compose", str(self.root / "linked.yml"))
        self.assertEqual(code, 2, err)
        code, out, err = call_env("--root", str(self.root), "--compose", str(outside / "docker-compose.yml"))
        self.assertEqual(code, 2, err)


    def test_env_refuses_a_set_name_that_holds_a_sensitive_stem_of_the_guard_and_takes_a_switch(self):
        self.project()
        for name in ("API_TOKEN", "JWT_SECRET", "DB_PASSWORD", "SSH_KEY", "AUTH_MODE", "COOKIE_NAME", "SESSION_LENGTH", "Passwd_X"):
            code, out, err = self.env("--set", "%s=plain-switch-value" % name)
            self.assertEqual(code, 4, (name, err))
            self.assertIn(name, err)
            self.assertNotIn("plain-switch-value", out + err)
            self.assertFalse(self.target.exists(), name)
        code, out, err = self.env("--set", "SEND_UPDATES=false", "--set", "FEATURE_X=on")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(json.loads(out)["set"]), ["FEATURE_X", "SEND_UPDATES"])
        self.assertEqual(self.env("--set", "NOEQUALS")[0], 2)
        self.assertEqual(self.env("--set", "9bad=1")[0], 2)

    def test_env_has_no_other_target_and_never_reaches_the_scope_an_approval_or_a_ledger(self):
        self.project()
        approvals = self.root / ".deep-qa/approvals"
        approvals.mkdir(exist_ok=True)
        approval = approvals / "ap-0001.json"
        approval.write_text('{"id": "ap-0001"}', encoding="utf-8")
        self.add("run.start", 0, mode="quick")
        protected = {self.root / ".deep-qa/scope.yml": None, approval: None, self.ledger_path: None}
        for path in protected:
            protected[path] = path.read_bytes()
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        for path in protected:
            for flag in ("--out", "--output", "--target", "--dest", "--file"):
                code, out, err = self.env(flag, str(path))                                  # there is no such option: the parser refuses it
                self.assertEqual(code, 2, (flag, err))
                code, out, err = self.env("--force", flag + "=" + str(path))
                self.assertEqual(code, 2, (flag, err))
        # a pilot.env that is a link to each of them: neither a first write nor `--force` opens the target
        for path in protected:
            link = self.target
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(str(path), str(link))
            for extra, wanted in (((), 4), (("--force",), 5)):
                code, out, err = self.env(*extra)
                self.assertEqual(code, wanted, (path.name, extra, err))
                self.assertTrue(link.is_symlink(), (path.name, extra))                      # the link stayed a link and nothing was written through it
            link.unlink()
        # a link that points nowhere is not created through either
        os.symlink(str(self.root / ".deep-qa/not-there.yml"), str(self.target))
        for extra in ((), ("--force",)):
            self.assertIn(self.env(*extra)[0], (4, 5))
        self.assertFalse((self.root / ".deep-qa/not-there.yml").exists())
        self.target.unlink()
        for path, content in protected.items():
            self.assertEqual(path.read_bytes(), content, path.name)
        self.assertEqual([p for p in sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")) if p not in before and "pilot.env" not in p and p != ".deep-qa/env"], [])
        # the only thing a good run writes is `.deep-qa/env/pilot.env`
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        written = [p for p in sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")) if p not in before]
        self.assertEqual(written, [".deep-qa/env", ".deep-qa/env/pilot.env"])

    def test_env_refuses_a_deep_qa_folder_or_an_env_folder_that_is_a_link_and_a_file_in_place_of_the_folder(self):
        self.project()
        outside = make_project(self, {})
        before = sorted(p.name for p in outside.rglob("*"))
        # the env folder is a link
        os.symlink(str(outside), str(self.root / ".deep-qa/env"))
        for extra in ((), ("--force",)):
            code, out, err = self.env(*extra)
            self.assertEqual(code, 5, err)
        os.unlink(str(self.root / ".deep-qa/env"))
        # the env folder is a file
        (self.root / ".deep-qa/env").write_text("not a folder", encoding="utf-8")
        self.assertEqual(self.env()[0], 5)
        os.unlink(str(self.root / ".deep-qa/env"))
        # `.deep-qa` itself is a link: the project is one whose state folder went somewhere else
        other = make_project(self, {})
        (other / "docker-compose.yml").write_text(COMPOSE, encoding="utf-8")
        shutil.rmtree(str(other / ".deep-qa"), ignore_errors=True)
        os.symlink(str(outside / ".deep-qa"), str(other / ".deep-qa"))
        (outside / ".deep-qa").mkdir(exist_ok=True)
        for extra in ((), ("--force",)):
            code, out, err = call_env("--root", str(other), "--compose", str(other / "docker-compose.yml"), *extra)
            self.assertEqual(code, 5, err)
        self.assertEqual(list((outside / ".deep-qa").iterdir()), [])
        self.assertEqual(sorted(p.name for p in outside.rglob("*")), sorted(before + [".deep-qa"]) if ".deep-qa" not in before else before)
        # a pilot.env that is a folder
        (self.root / ".deep-qa/env").mkdir()
        self.target.mkdir()
        self.assertEqual(self.env("--force")[0], 5)
        self.assertEqual(self.env()[0], 4)

    def test_env_without_a_state_folder_makes_nothing_and_exits_2(self):
        self.project()
        shutil.rmtree(str(self.root / ".deep-qa"))
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        code, out, err = self.env()
        self.assertEqual(code, 2, err)
        self.assertIn("state.py init", err)
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), before)          # no .deep-qa, no approvals/, cache/, runs/ or .gitignore
        self.assertFalse((self.root / ".deep-qa").exists())

    def test_env_makes_the_env_folder_only_and_leaves_the_other_state_folders_alone(self):
        self.project()
        before = sorted(str(p.relative_to(self.root)) for p in (self.root / ".deep-qa").rglob("*"))
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        after = sorted(str(p.relative_to(self.root)) for p in (self.root / ".deep-qa").rglob("*"))
        self.assertEqual([p for p in after if p not in before], [".deep-qa/env", ".deep-qa/env/pilot.env"])
        header = " ".join(self.target.read_text(encoding="utf-8").splitlines()[:2])
        self.assertIn("never committed", header)
        self.assertIn("remote.py secrets --env-file", header)
        self.assertIn("sandbox.py up --env-file", header)
        self.assertNotIn("never commit or copy", header)

    def test_env_reads_a_compose_file_only_and_never_an_env_file(self):
        self.project()
        (self.root / "compose.txt").write_text(COMPOSE, encoding="utf-8")
        for name in (".env", ".env.production", ".ENV.local", ".env.yml", "compose.txt", "compose"):
            path = self.root / name
            if not path.exists():
                path.write_text(COMPOSE, encoding="utf-8")
            code, out, err = call_env("--root", str(self.root), "--compose", str(path))
            self.assertEqual(code, 2, (name, err))
            self.assertFalse(self.target.exists(), name)
        for name in ("docker-compose.yml", "compose.yaml"):
            (self.root / name).write_text(COMPOSE, encoding="utf-8")
            self.assertEqual(call_env("--root", str(self.root), "--compose", str(self.root / name), "--force")[0], 0, name)
        self.assertNotIn(DOT_ENV_SENTINEL, self.target.read_text(encoding="utf-8"))

    def test_env_help_says_switches_only_and_that_compose_is_read_as_text(self):
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            with self.assertRaises(SystemExit):
                pilot_env.build_parser().parse_args(["--help"])
        text = " ".join(shown.getvalue().split())
        for phrase in ("switches only", "include, extends and env_file are not followed", "never reads the project's own .env files", "--force"):
            self.assertIn(phrase, text, phrase)
        for word in ("--out", "--seed"):
            self.assertNotIn(word, text)


class EnvOptionTests(Base):
    """`--generate` and `--shape`, and which names `pilot_env.py` writes (plan 6, task 11, A1-6)."""
    project = EnvTests.project
    env = EnvTests.env
    target = EnvTests.target

    def test_only_names_that_compose_reads_or_an_option_gives_are_written(self):
        self.project(example=ENV_EXAMPLE + "ONLY_IN_EXAMPLE=x\nPUBLIC_URL=https://example.test\n")
        self.assertEqual(self.env()[0], 0)
        written = read_env_file(self.target)
        self.assertNotIn("ONLY_IN_EXAMPLE", written)
        self.assertNotIn("PUBLIC_URL", written)
        self.assertNotIn("OPENAI_API_KEY", written)
        self.assertIn("JWT_SECRET", written)
        # a name that an option gives is written even when neither Compose nor the example has it; the example's default still serves a Compose name
        self.assertEqual(self.env("--force", "--set", "EXTRA_SWITCH=on")[0], 0)
        self.assertEqual(read_env_file(self.target)["EXTRA_SWITCH"], "on")

    def test_the_sensitive_stems_are_the_guards_public_table_and_a_stem_matches(self):
        import masking
        self.assertIs(pilot_env.SENSITIVE_NAME_RE, masking.SENSITIVE_NAME_RE)
        self.assertIsNotNone(pilot_env.SENSITIVE_NAME_RE.search("passw"))                              # a stem alone is a match, as in `ADMIN_PASSWD` or `PASSWORD`
        self.assertIsNotNone(pilot_env.SENSITIVE_NAME_RE.search("db_passwd"))
        self.assertIsNone(pilot_env.SENSITIVE_NAME_RE.search("SEND_UPDATES"))

    def test_a_write_that_fails_leaves_no_file_and_no_temporary_one_and_a_second_run_succeeds(self):
        self.project()
        real = os.fchmod

        def failing(fd, mode):
            if mode == 0o600:                                                                       # the handle's mode, after the folder's 0700
                raise OSError("disk full")
            return real(fd, mode)

        with mock.patch.object(pilot_env.os, "fchmod", side_effect=failing):
            code, out, err = self.env()
        self.assertEqual(code, 5, err)                                                              # an OSError is exit 5 of `cmdkit.run_main`
        self.assertFalse(self.target.exists())
        self.assertEqual([entry.name for entry in self.target.parent.iterdir()], [])                  # no `.pilot.env.*.tmp` either
        code, out, err = self.env()                                                                 # no `--force` needed: nothing stands there
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.assertEqual([entry.name for entry in self.target.parent.iterdir()], ["pilot.env"])

    def test_an_existing_file_is_still_refused_without_force_and_left_untouched(self):
        self.project()
        self.assertEqual(self.env()[0], 0)
        before = self.target.read_bytes()
        code, out, err = self.env("--set", "SEND_UPDATES=false")
        self.assertEqual(code, 4, err)
        self.assertIn("exists", err)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual([entry.name for entry in self.target.parent.iterdir()], ["pilot.env"])

    def test_a_hash_inside_a_block_scalar_is_script_text_and_a_comment_after_it_is_still_a_comment(self):
        compose = ("services:\n  app:\n    image: demo-shop:dev\n    command: |\n      echo ${IN_BLOCK} # not a comment\n      # ${HASH_LINE_IN_BLOCK}\n\n      echo $BARE_IN_BLOCK\n"
                   "    # comment ${AFTER_BLOCK}\n    environment:\n      KEPT: ${KEPT_NAME:-x}  # was ${TRAILING_COMMENT}\n"
                   "    healthcheck:\n      test: >-   # a comment on the opener ${OPENER_COMMENT}\n        curl ${FOLDED_IN_BLOCK} # folded text\n"
                   "  # comment ${LAST_COMMENT}\n  tool:\n    image: busybox\n    command: echo a |\n    # ${AFTER_PLAIN_PIPE}\n")
        defaults, names = pilot_env.compose_names(compose)
        for name in ("IN_BLOCK", "HASH_LINE_IN_BLOCK", "BARE_IN_BLOCK", "KEPT_NAME", "FOLDED_IN_BLOCK"):
            self.assertIn(name, names)
        for name in ("AFTER_BLOCK", "TRAILING_COMMENT", "OPENER_COMMENT", "LAST_COMMENT", "AFTER_PLAIN_PIPE"):
            self.assertNotIn(name, names)                                                           # a `|` that ends a plain value opens no block
        self.assertEqual(defaults["KEPT_NAME"], "x")

    def test_the_siblings_of_a_list_item_that_opens_a_block_scalar_are_not_block_text(self):         # LEDGER:X11: the block belongs to the item's key, not to its dash
        item = ("services:\n  app:\n    image: demo-shop:dev\n    steps:\n      - command: |\n          echo ${REAL} # kept: script text\n"
                "        other: 1  # ${SIBLING_TRAIL}\n        # ${SIBLING_COMMENT}\n      - name: second\n        # ${NEXT_ITEM_COMMENT}\n")
        defaults, names = pilot_env.compose_names(item)
        self.assertEqual(names, ["REAL"])
        folded = item.replace("- command: |", "- command: >-")                                          # the folded form, the same
        self.assertEqual(pilot_env.compose_names(folded)[1], ["REAL"])
        plain_key = ("services:\n  app:\n    image: demo-shop:dev\n    command: |\n      echo ${REAL} # kept\n    other: 1  # ${SIBLING_TRAIL}\n    # ${SIBLING_COMMENT}\n")
        self.assertEqual(pilot_env.compose_names(plain_key)[1], ["REAL"])                              # `key: |` keeps its result
        dash_only = ("services:\n  app:\n    image: demo-shop:dev\n    command:\n      - |\n        echo ${REAL} # kept\n      - echo b  # ${SIBLING_TRAIL}\n    # ${SIBLING_COMMENT}\n")
        self.assertEqual(pilot_env.compose_names(dash_only)[1], ["REAL"])                              # `command:` followed by `- |` keeps its result
        deeper = item.replace("        other: 1", "          other: 1")                                  # a line deeper than the key is block text again
        self.assertIn("SIBLING_TRAIL", pilot_env.compose_names(deeper)[1])

    def test_a_reference_in_a_compose_comment_is_no_variable(self):                                    # addendum 9
        commented = COMPOSE.replace("      NODE_ENV: ${NODE_ENV:-development}\n",
                                    "      # DEBUG_FLAG: ${COMMENTED_ONLY_NAME}\n      NODE_ENV: ${NODE_ENV:-development}  # was ${ALSO_COMMENTED_NAME:-x}\n"
                                    "      QUOTED_HASH: \"a #b ${QUOTED_HASH_NAME:-kept}\"\n")
        defaults, names = pilot_env.compose_names(commented)
        self.assertNotIn("COMMENTED_ONLY_NAME", names)
        self.assertNotIn("ALSO_COMMENTED_NAME", names)
        self.assertIn("NODE_ENV", names)                                                                 # the real reference on a line that also has a comment stays
        self.assertEqual(defaults["NODE_ENV"], "development")
        self.assertIn("QUOTED_HASH_NAME", names)                                                         # a # inside a quoted value starts no comment
        self.assertIn("JWT_SECRET", names)
        self.project(compose=commented)
        self.assertEqual(self.env()[0], 0)
        written = read_env_file(self.target)
        self.assertNotIn("COMMENTED_ONLY_NAME", written)
        self.assertNotIn("ALSO_COMMENTED_NAME", written)
        self.assertIn("NODE_ENV", written)

    def test_a_live_looking_default_of_a_name_that_is_not_written_is_not_a_refusal(self):
        value = live_values()["stripe"]
        self.project(example=ENV_EXAMPLE + "UNUSED_KEY=%s\n" % value)
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        self.assertNotIn(value, self.target.read_text(encoding="utf-8"))

    def test_generate_gives_a_fresh_secret_to_any_name_and_reports_it_apart(self):
        self.project()
        code, out, err = self.env("--generate", "NODE_ENV", "--generate", "SEND_UPDATES", "--generate", "SESSION_SALT")
        self.assertEqual(code, 0, err)
        values = read_env_file(self.target)
        for name in ("NODE_ENV", "SEND_UPDATES", "SESSION_SALT"):
            self.assertGreaterEqual(len(values[name]), 43, name)
            self.assertNotIn(values[name], out + err)
        report = json.loads(out)
        self.assertEqual(sorted(report["generated_explicit"]), ["NODE_ENV", "SEND_UPDATES", "SESSION_SALT"])
        self.assertNotIn("NODE_ENV", report["defaults"])
        self.assertEqual(report["shaped"], [])
        self.assertEqual(sorted(report["generated"]), ["JWT_SECRET", "POSTGRES_PASSWORD"])

    def test_generate_wins_over_third_party_and_url_heuristics(self):
        self.project()
        code, out, err = self.env("--generate", "STRIPE_SECRET_KEY", "--generate", "REDIS_URL")
        self.assertEqual(code, 0, err)
        values = read_env_file(self.target)
        self.assertGreaterEqual(len(values["STRIPE_SECRET_KEY"]), 43)
        self.assertGreaterEqual(len(values["REDIS_URL"]), 43)
        self.assertNotIn("STRIPE_SECRET_KEY", json.loads(out)["third_party_empty"])

    def test_shape_draws_from_the_alphabet_with_the_length_and_prefix_and_is_allowed_for_sensitive_names(self):
        self.project()
        code, out, err = self.env("--shape", "JWT_SECRET=hex:32", "--shape", "SESSION_SALT=base32:24:app_", "--shape", "PIN_CODE=digits:6", "--shape", "API_KEY=base62:40", "--shape", "COOKIE_SECRET=urlsafe:64:x-")
        self.assertEqual(code, 0, err)
        values = read_env_file(self.target)
        self.assertRegex(values["JWT_SECRET"], r"\A[0-9a-f]{32}\Z")
        self.assertRegex(values["SESSION_SALT"], r"\Aapp_[A-Z2-7]{24}\Z")
        self.assertRegex(values["PIN_CODE"], r"\A[0-9]{6}\Z")
        self.assertRegex(values["API_KEY"], r"\A[A-Za-z0-9]{40}\Z")
        self.assertRegex(values["COOKIE_SECRET"], r"\Ax-[A-Za-z0-9_-]{64}\Z")
        report = json.loads(out)
        self.assertEqual(sorted(report["shaped"]), ["API_KEY", "COOKIE_SECRET", "JWT_SECRET", "PIN_CODE", "SESSION_SALT"])
        self.assertNotIn("JWT_SECRET", report["generated"])
        for value in values.values():
            if value:
                self.assertNotIn(value, out + err)
        self.assertEqual(self.env("--set", "JWT_SECRET=x", "--force")[0], 4)           # --set keeps refusing a sensitive name

    def test_shape_values_differ_between_runs(self):
        self.project()
        self.assertEqual(self.env("--shape", "JWT_SECRET=hex:32")[0], 0)
        first = read_env_file(self.target)["JWT_SECRET"]
        self.assertEqual(self.env("--shape", "JWT_SECRET=hex:32", "--force")[0], 0)
        self.assertNotEqual(first, read_env_file(self.target)["JWT_SECRET"])

    def test_bad_specs_and_a_name_in_two_options_exit_2_and_write_nothing(self):
        self.project()
        for args in (("--shape", "X"), ("--shape", "X=hex"), ("--shape", "X=hex:abc"), ("--shape", "X=octal:12"), ("--shape", "X=hex:5"), ("--shape", "X=hex:257"), ("--shape", "X=hex:8:%s" % ("p" * 17)),
                     ("--shape", "X=hex:8:a b"), ("--shape", "X=hex:8:a:b"), ("--shape", "1X=hex:8"), ("--generate", "1X"), ("--generate", "A-B"), ("--shape", "X=HEX:8"),
                     ("--generate", "X", "--generate", "X"), ("--generate", "X", "--shape", "X=hex:8"), ("--shape", "X=hex:8", "--shape", "X=hex:9"), ("--set", "X=1", "--generate", "X"),
                     ("--set", "X=1", "--shape", "X=hex:8")):
            code, out, err = self.env(*args)
            self.assertEqual(code, 2, (args, err))
            self.assertFalse(self.target.exists(), args)

    def test_a_name_in_two_options_is_exit_2_in_every_combination_a_sensitive_set_included(self):
        self.project()
        for args in (("--set", "JWT_SECRET=x", "--generate", "JWT_SECRET"), ("--set", "SESSION_SALT=x", "--shape", "SESSION_SALT=hex:8"), ("--set", "SEND_UPDATES=x", "--generate", "SEND_UPDATES"),
                     ("--generate", "JWT_SECRET", "--shape", "JWT_SECRET=hex:8"), ("--set", "A_TOKEN=1", "--set", "A_TOKEN=2"), ("--set", "SEND_UPDATES=1", "--set", "SEND_UPDATES=2"),
                     ("--shape", "JWT_SECRET=hex:8", "--set", "JWT_SECRET=x", "--generate", "JWT_SECRET")):
            code, out, err = self.env(*args)
            self.assertEqual(code, 2, (args, err))
            self.assertFalse(self.target.exists(), args)
        self.assertEqual(self.env("--set", "JWT_SECRET=x")[0], 4)                       # one option alone keeps its own refusal

    def test_a_live_shaped_default_or_environment_value_of_a_generated_or_shaped_name_is_no_refusal(self):
        stripe = live_values()["stripe"]
        for option in (("--generate", "STRIPE_SECRET_KEY"), ("--shape", "STRIPE_SECRET_KEY=hex:24")):
            with self.subTest(option):
                self.project(example=ENV_EXAMPLE.replace("STRIPE_SECRET_KEY=\n", "STRIPE_SECRET_KEY=%s\n" % stripe))      # the example's default is live-shaped, and Compose's own is empty
                code, out, err = self.env("--force", *option) if self.target.exists() else self.env(*option)
                self.assertEqual(code, 0, err)
                self.assertNotIn(stripe, self.target.read_text(encoding="utf-8") + out + err)
        self.project()
        compose = (self.root / "docker-compose.yml").read_text(encoding="utf-8").replace("${NODE_ENV:-development}", "${NODE_ENV:-%s}" % stripe)
        (self.root / "docker-compose.yml").write_text(compose, encoding="utf-8")
        self.assertEqual(self.env("--force", "--shape", "NODE_ENV=digits:6")[0], 0)                                    # a live-shaped default of Compose
        self.assertEqual(self.env("--force", "--generate", "NODE_ENV")[0], 0)
        self.assertEqual(self.env("--force")[0], 4)                                                                    # not overridden: still a refusal
        for option in (("--generate", "NODE_ENV"), ("--shape", "NODE_ENV=digits:6")):
            code, out, err = self.env("--force", *option, environ={"NODE_ENV": stripe})                                # a live-shaped value of the environment
            self.assertEqual(code, 0, (option, err))
            self.assertNotIn(stripe, self.target.read_text(encoding="utf-8"))
        self.assertEqual(self.env("--force", environ={"NODE_ENV": stripe})[0], 4)

    def test_a_shape_that_always_looks_like_a_live_credential_is_redrawn_then_refused(self):
        self.project()
        draws = []

        def always_live(value):
            draws.append(value)
            return True
        with mock.patch.object(secrets_scrub, "production_shaped", always_live):
            code, out, err = self.env("--shape", "PIN_CODE=digits:6")
        self.assertEqual(code, 2, err)
        self.assertEqual(len(draws), pilot_env.SHAPE_REDRAWS)
        self.assertFalse(self.target.exists())
        for value in draws:
            self.assertNotIn(value, out + err)

    def test_a_shape_that_looks_live_once_is_drawn_again(self):
        self.project()
        calls = []
        real = secrets_scrub.production_shaped

        def first_is_live(value):
            calls.append(value)
            return len(calls) == 1 or real(value)
        with mock.patch.object(secrets_scrub, "production_shaped", first_is_live):
            code, out, err = self.env("--shape", "PIN_CODE=digits:6")
        self.assertEqual(code, 0, err)
        self.assertNotEqual(read_env_file(self.target)["PIN_CODE"], calls[0])

    def test_a_prefix_that_makes_every_value_live_shaped_is_refused_without_naming_the_value(self):
        self.project()
        stem = "sk_" + "live_"
        code, out, err = self.env("--shape", "PIN_CODE=base62:30:%s" % stem)
        self.assertEqual(code, 2, err)
        self.assertFalse(self.target.exists())

    def test_without_the_new_options_the_report_has_the_two_new_groups_empty(self):
        self.project()
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["generated_explicit"], report["shaped"]), ([], []))


    # ---- R8a: names of the example that nothing reads, and --empty

    EXAMPLE_WITH_EXTRA = ENV_EXAMPLE.replace("OPENAI_API_KEY=\n", "") + "EXTRA_TTL=12h\n"

    def test_a_name_of_the_example_that_compose_does_not_read_and_nothing_gives_is_reported_and_said(self):
        self.project(example=self.EXAMPLE_WITH_EXTRA)
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["example_unread"], ["EXTRA_TTL"])
        self.assertNotIn("example_unread_total", report)
        self.assertNotIn("EXTRA_TTL", read_env_file(self.target))                                  # it was not written
        self.assertEqual(err.count("name(s) of the example are not in the Compose file and were not written"), 1, err)
        self.assertIn("1 name(s) of the example are not in the Compose file and were not written: EXTRA_TTL", err)
        self.assertNotIn("12h", err + out)                                                         # names only

    def test_a_name_an_option_gives_is_not_unread_and_a_clean_example_says_nothing(self):
        self.project(example=self.EXAMPLE_WITH_EXTRA)
        code, out, err = self.env("--force", "--set", "EXTRA_TTL=12h")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["example_unread"], [])
        self.assertNotIn("not in the Compose file", err)
        self.assertEqual(read_env_file(self.target)["EXTRA_TTL"], "12h")
        self.project(example=ENV_EXAMPLE.replace("OPENAI_API_KEY=\n", ""))
        code, out, err = self.env("--force")
        self.assertEqual((code, json.loads(out)["example_unread"], "not in the Compose file" in err), (0, [], False))

    def test_many_unread_names_are_cut_at_fifty_with_the_total(self):
        extra = "".join("DEMO_UNREAD_%02d=x\n" % i for i in range(60))
        self.project(example=ENV_EXAMPLE.replace("OPENAI_API_KEY=\n", "") + extra)
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["example_unread"], ["DEMO_UNREAD_%02d" % i for i in range(50)])
        self.assertEqual(report["example_unread_total"], 60)
        self.assertIn("60 name(s)", err)

    def test_empty_leaves_a_name_empty_whatever_its_stem_would_have_given_and_lists_it_apart(self):
        compose = COMPOSE.replace("      FROM_DOT_ENV_ONLY: ${FROM_DOT_ENV_ONLY:-}\n", "      FROM_DOT_ENV_ONLY: ${FROM_DOT_ENV_ONLY:-}\n      VENDOR_PASSWORD: ${VENDOR_PASSWORD}\n      SEND_KEY: ${SEND_KEY:-}\n")
        self.project(compose=compose)
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        self.assertNotEqual(read_env_file(self.target)["VENDOR_PASSWORD"], "")                      # the premise: its stem gives it a generated value
        self.assertIn("VENDOR_PASSWORD", json.loads(out)["generated"])
        code, out, err = self.env("--force", "--empty", "VENDOR_PASSWORD", "--empty", "SEND_KEY")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["empty_explicit"], ["SEND_KEY", "VENDOR_PASSWORD"])
        self.assertNotIn("VENDOR_PASSWORD", report["generated"])
        written = read_env_file(self.target)
        self.assertEqual((written["VENDOR_PASSWORD"], written["SEND_KEY"]), ("", ""))
        self.assertIn("VENDOR_PASSWORD=\n", self.target.read_text(encoding="utf-8"))

    def test_empty_gives_a_name_no_compose_reads_and_wins_over_the_example_default(self):
        self.project()
        code, out, err = self.env("--empty", "NEW_VENDOR_TOKEN", "--empty", "JWT_SECRET")
        self.assertEqual(code, 0, err)
        written = read_env_file(self.target)
        self.assertEqual((written["NEW_VENDOR_TOKEN"], written["JWT_SECRET"]), ("", ""))
        self.assertEqual(json.loads(out)["empty_explicit"], ["JWT_SECRET", "NEW_VENDOR_TOKEN"])

    def test_empty_with_another_option_for_the_same_name_is_exit_2_and_writes_nothing(self):
        self.project()
        for args in (("--empty", "JWT_SECRET", "--generate", "JWT_SECRET"), ("--empty", "SEND_UPDATES", "--set", "SEND_UPDATES=false"), ("--empty", "JWT_SECRET", "--shape", "JWT_SECRET=hex:8"),
                     ("--empty", "JWT_SECRET", "--empty", "JWT_SECRET"), ("--empty", "1X"), ("--empty", "A-B")):
            code, out, err = self.env(*args)
            self.assertEqual(code, 2, (args, err))
            self.assertFalse(self.target.exists(), args)
        code, out, err = self.env("--empty", "JWT_SECRET", "--generate", "JWT_SECRET")
        self.assertIn("more than one of --set, --generate, --shape and --empty", err)

    def test_the_two_new_groups_and_the_unread_list_are_there_without_the_new_options(self):
        self.project()
        code, out, err = self.env()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["empty_explicit"], [])
        self.assertIsInstance(report["example_unread"], list)


ENV_COMPOSE = """services:
  app:
    image: demo-shop:dev
    environment:
      PGPASSWORD: ${PGPASSWORD}
      MYSQL_PWD: ${MYSQL_PWD}
      TG_TEST_API_HASH: ${TG_TEST_API_HASH}
      SVC_AUTH: ${SVC_AUTH}
      DB_PASSPHRASE: ${DB_PASSPHRASE}
      SERVICE_DSN_VALUE: ${SERVICE_DSN_VALUE}
      TLS_CERT_BODY: ${TLS_CERT_BODY}
      ACCESS_KEY_ID: ${ACCESS_KEY_ID}
      MODE_NAME: ${MODE_NAME:-demo}
      NODE_ENV: ${NODE_ENV:-development}
"""

REFUSED_COMPOSE = """services:
  app:
    image: demo-shop:dev
    environment:
      HTTPS_PROXY: ${HTTPS_PROXY:-http://proxy.example.test:3128}
      SSL_CERT_FILE: ${SSL_CERT_FILE:-/tmp/ca.pem}
      REQUESTS_CA_BUNDLE: ${REQUESTS_CA_BUNDLE}
      NODE_EXTRA_CA_CERTS: ${NODE_EXTRA_CA_CERTS}
      HOSTALIASES: ${HOSTALIASES}
      XDG_CONFIG_HOME: ${XDG_CONFIG_HOME}
      COMPOSE_FILE: ${COMPOSE_FILE}
      npm_config_script_shell: ${npm_config_script_shell}
      PIP_INDEX_URL: ${PIP_INDEX_URL}
      KEPT_SWITCH: ${KEPT_SWITCH:-on}
"""

HOLD = "controller-" + "only-value-31"


class EnvFromEnvironmentTests(Base):
    """fw-remote, sec-remote-machines-I1 and I2: the controller's own environment is never read for a name the Compose file references, unless `--from-env NAME` names it, and names that change how a command runs are skipped."""
    project = EnvTests.project
    env = EnvTests.env
    target = EnvTests.target

    def test_a_secret_looking_name_never_takes_the_controllers_value_and_gets_a_generated_one(self):
        self.project(compose=ENV_COMPOSE, example=None)
        names = ("PGPASSWORD", "MYSQL_PWD", "TG_TEST_API_HASH", "SVC_AUTH", "DB_PASSPHRASE", "SERVICE_DSN_VALUE", "TLS_CERT_BODY", "ACCESS_KEY_ID")
        code, out, err = self.env(environ={name: HOLD for name in names})
        self.assertEqual(code, 0, err)
        text = self.target.read_text(encoding="utf-8")
        self.assertNotIn(HOLD, text + out + err)
        values = read_env_file(self.target)
        for name in names:
            self.assertGreaterEqual(len(values[name]), 43, name)                      # a generated secret: the stem was found inside the word
        self.assertEqual(sorted(json.loads(out)["generated"]), sorted(names))
        self.assertEqual(json.loads(out)["from_environment"], [])

    def test_a_plain_name_takes_its_default_and_not_the_controllers_value_without_the_flag(self):
        self.project(compose=ENV_COMPOSE, example=None)
        code, out, err = self.env(environ={"NODE_ENV": "production", "MODE_NAME": HOLD})
        self.assertEqual(code, 0, err)
        values = read_env_file(self.target)
        self.assertEqual((values["NODE_ENV"], values["MODE_NAME"]), ("development", "demo"))
        self.assertNotIn(HOLD, self.target.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(out)["from_environment"], [])

    def test_from_env_takes_the_value_of_the_named_plain_name_only(self):
        self.project(compose=ENV_COMPOSE, example=None)
        code, out, err = self.env("--from-env", "MODE_NAME", environ={"NODE_ENV": "production", "MODE_NAME": HOLD})
        self.assertEqual(code, 0, err)
        values = read_env_file(self.target)
        self.assertEqual((values["MODE_NAME"], values["NODE_ENV"]), (HOLD, "development"))
        self.assertEqual(json.loads(out)["from_environment"], ["MODE_NAME"])
        self.assertNotIn(HOLD, out + err)

    def test_from_env_refuses_a_secret_looking_a_refused_an_unset_and_an_unread_name(self):
        self.project(compose=ENV_COMPOSE + "      PROXY_NAME: ${PROXY_NAME:-x}\n      HTTPS_PROXY: ${HTTPS_PROXY:-}\n", example=None)
        for name, code_wanted in (("PGPASSWORD", 4), ("MYSQL_PWD", 4), ("SVC_AUTH", 4), ("HTTPS_PROXY", 4), ("NOT_SET_ANYWHERE", 2), ("MODE_NAME", 2)):
            with self.subTest(name):
                environ = {} if name in ("MODE_NAME", "NOT_SET_ANYWHERE") else {name: HOLD}
                code, out, err = self.env("--from-env", name, environ=environ)
                self.assertEqual(code, code_wanted, (name, err))
                self.assertIn(name, err)
                self.assertNotIn(HOLD, out + err)
                self.assertFalse(self.target.exists(), name)
        self.assertEqual(self.env("--from-env", "bad name!")[0], 2)

    def test_a_from_env_name_that_is_in_no_source_is_exit_2(self):
        self.project(compose=ENV_COMPOSE, example=None)
        code, out, err = self.env("--from-env", "NOT_IN_COMPOSE", environ={"NOT_IN_COMPOSE": "x"})
        self.assertEqual(code, 2, err)
        self.assertIn("NOT_IN_COMPOSE", err)

    def test_a_live_shaped_value_of_a_from_env_name_is_still_refused_without_naming_the_value(self):
        self.project(compose=ENV_COMPOSE, example=None)
        stripe = live_values()["stripe"]
        code, out, err = self.env("--from-env", "MODE_NAME", environ={"MODE_NAME": stripe})
        self.assertEqual(code, 4, err)
        self.assertIn("MODE_NAME", err)
        self.assertNotIn(stripe, out + err)
        self.assertFalse(self.target.exists())

    def test_names_that_change_how_a_command_runs_are_skipped_with_a_note_and_never_written(self):
        self.project(compose=REFUSED_COMPOSE, example=None)
        environ = {"REQUESTS_CA_BUNDLE": HOLD, "NODE_EXTRA_CA_CERTS": HOLD, "HOSTALIASES": HOLD, "XDG_CONFIG_HOME": HOLD, "COMPOSE_FILE": HOLD, "npm_config_script_shell": HOLD, "PIP_INDEX_URL": HOLD}
        code, out, err = self.env(environ=environ)
        self.assertEqual(code, 0, err)
        written = self.target.read_text(encoding="utf-8")
        self.assertEqual(read_env_file(self.target), {"KEPT_SWITCH": "on"})
        for word in ("proxy.example.test", "ca.pem", HOLD, "HTTPS_PROXY="):
            self.assertNotIn(word, written, word)
        skipped = ["HOSTALIASES", "HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "PIP_INDEX_URL", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "XDG_CONFIG_HOME", "COMPOSE_FILE", "npm_config_script_shell"]
        self.assertEqual(json.loads(out)["refused_names"], sorted(skipped))
        for name in skipped:
            self.assertIn(name, err)                                                   # the note names each one
        self.assertNotIn(HOLD, out + err)
        self.assertNotIn("proxy.example.test", out + err)

    def test_an_option_that_gives_a_refused_name_is_skipped_too_and_a_file_of_only_such_names_is_exit_2(self):
        self.project(compose=REFUSED_COMPOSE, example=None)
        code, out, err = self.env("--set", "NODE_OPTIONS=--require=x", "--generate", "SSL_CERT_DIR")
        self.assertEqual(code, 0, err)
        self.assertNotIn("NODE_OPTIONS", self.target.read_text(encoding="utf-8"))
        self.assertIn("NODE_OPTIONS", json.loads(out)["refused_names"])
        only = "services:\n  app:\n    image: demo:dev\n    environment:\n      HTTPS_PROXY: ${HTTPS_PROXY:-}\n      PIP_INDEX_URL: ${PIP_INDEX_URL:-}\n"
        self.project(compose=only, example=None)
        code, out, err = self.env("--force")
        self.assertEqual(code, 2, err)
        self.assertIn("HTTPS_PROXY", err)

    def test_kind_of_finds_the_widened_stems_inside_a_word_and_leaves_numbers_and_public_names_alone(self):
        for name in ("PGPASSWORD", "MYSQL_PWD", "TG_TEST_API_HASH", "SVC_AUTH", "DB_PASSPHRASE", "SERVICE_DSN", "TLS_CERT", "ACCESS_KEY_ID", "APPTOKENSALT", "RAILS_MASTERKEY_SECRET"):
            self.assertEqual(pilot_env.kind_of(name, ""), "secret", name)
        for name, default in (("AUTH_ENABLED", "true"), ("PASSWORD_MIN", "8"), ("HASH_ROUNDS", "12"), ("CERT_PATH", ""), ("AUTH_TTL", "3600s"), ("NEXT_PUBLIC_AUTH_NAME", ""), ("NODE_ENV", ""), ("SEND_UPDATES", "")):
            self.assertEqual(pilot_env.kind_of(name, default), "plain", name)
        self.assertEqual(pilot_env.kind_of("AUTH_URL", ""), "url")


class AuditTests(Base):
    def clean_run(self):
        self.add("run.start", 0, mode="quick")
        self.confirmed()
        self.start("shop-live", "observe", 2)
        self.start("shop-local", "active-scan", 3)
        self.start("shop-stage", "mutate", 4)

    def audit(self, *extra):
        return call("--root", str(self.root), "audit", "--run", RUN, *extra)

    def test_audit_flags_an_above_observe_action_on_a_production_target(self):
        self.add("run.start", 0, mode="quick")                            # 1
        self.confirmed()                                                   # 2
        self.start("shop-live", "observe", 2)                              # 3  fine: observe on production
        self.start("shop-local", "active-scan", 3)                         # 4  fine: local
        self.start("shop-live", "mutate", 4)                               # 5  above observe on a production target
        self.start(None, "active-scan", 5)                                 # 6  above observe and no target at all (a third party)
        self.start("shop-live", "load", 6)                                 # 7  a class the audit does not know is above observe
        self.start("shop-stage", "mutate", 7)                              # 8  staging is not production
        code, out, err = self.audit()
        self.assertEqual(code, 5, err)
        report = json.loads(out)
        self.assertFalse(report["clean"])
        self.assertEqual(report["offending"], [5, 6, 7])                   # sequence numbers only
        self.assertEqual(report["reasons"], {"production-target": [5, 7], "no-target": [6]})
        self.assertNotIn("ARGV-TEXT-MARK", out + err)                      # never the ledger's text
        self.assertNotIn("shop-live", out + err)
        self.assertEqual(report["checked"], 5)                             # the five starts above observe
        # the clean run
        os.unlink(str(self.ledger_path))
        self.clean_run()
        code, out, err = self.audit()
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["clean"], report["offending"]), (True, []))

    def test_audit_fails_on_a_broken_chain(self):
        self.clean_run()
        lines = self.ledger_path.read_text(encoding="utf-8").split("\n")
        lines[2] = lines[2].replace("shop-live", "shop-evil")                # edit an entry in the middle
        self.ledger_path.write_text("\n".join(lines), encoding="utf-8")
        code, out, err = self.audit()
        self.assertEqual(code, 5, err)
        report = json.loads(out)
        self.assertFalse(report["clean"])
        self.assertEqual(report["chain"]["bad_seq"], 3)
        self.assertNotIn("shop-evil", out + err)
        # no ledger at all is not a clean run either
        os.unlink(str(self.ledger_path))
        code, out, err = self.audit()
        self.assertEqual(code, 5, err)
        self.assertFalse(json.loads(out)["clean"])

    def test_audit_reads_env_from_the_scope_the_run_confirmed(self):
        self.clean_run()
        edited = SCOPE.replace("id: shop-live\n    kind: url\n    match: https://shop.example.com\n    env: production", "id: shop-live\n    kind: url\n    match: https://shop.example.com\n    env: staging")
        (self.root / ".deep-qa/scope.yml").write_text(edited, encoding="utf-8")
        self.start("shop-live", "mutate", 8)                                # the owner relabelled production as staging after the run: a later edit hides it
        code, out, err = self.audit()
        self.assertEqual(code, 5, err)                                      # the current scope.yml is not the confirmed one and its text is not at hand
        report = json.loads(out)
        self.assertEqual(report["reasons"], {"scope-unavailable": [4, 5, 6]})
        # the confirmed text, given as a file, settles it: now the relabelled action is seen as it was
        saved = self.root / "confirmed-scope.yml"
        saved.write_text(SCOPE, encoding="utf-8")
        code, out, err = self.audit("--scope", str(saved))
        self.assertEqual(code, 5, err)
        self.assertEqual(json.loads(out)["reasons"], {"production-target": [6]})

    def test_audit_needs_a_confirmation_before_an_action_above_observe(self):
        self.add("run.start", 0, mode="quick")
        self.start("shop-local", "mutate", 1)
        code, out, err = self.audit()
        self.assertEqual(code, 5, err)
        self.assertEqual(json.loads(out)["reasons"], {"no-confirmation": [2]})


class CalibrateTests(Base):
    def test_calibrate_reports_rate_429s_budget_and_stage_times(self):
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.confirmed()
        a = self.start("shop-local", "observe", 2, surface="web")
        self.end(a, 0.5, 2)
        b = self.start("shop-local", "observe", 2, surface="web")
        self.end(b, 1.5, 3)
        c = self.start("shop-local", "mutate", 3, surface="api")
        self.end(c, 2.0, 5)
        d = self.start("shop-local", "mutate", 6, surface="api")                        # never ended: counted, not timed
        e = self.start("shop-live", "observe", 4, surface="web")
        self.end(e, 0.25, 4)
        f = self.start(None, "observe", 5, surface="web")                              # a third party
        self.end(f, 1.0, 5)
        self.add("backoff", 4, target_id="shop-local", seconds=5, source="retry-after", blocked_until="2026-12-20T10:20:05Z")
        self.add("backoff", 7, target_id="shop-local", seconds=10, source="seconds", blocked_until="2026-12-20T10:20:17Z")
        self.add("note", 7, surface="web", tokens=1200)
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 0, err)
        written = json.loads((self.run_dir / "calibration.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(out), written)
        self.assertEqual(written["schema"], pilot.SCHEMA_CALIBRATION)
        local = written["targets"]["shop-local"]
        self.assertEqual(local["actions"], 4)
        self.assertEqual(local["window_s"], 4)                                           # first start at +2 s, last at +6 s
        self.assertEqual(local["actions_per_s"], 1.0)                                    # 4 actions in 4 s
        self.assertEqual(local["peak_actions_per_s"], 2)                                 # two starts in the second +2
        self.assertEqual(local["backoffs"], 2)                                           # the 429 count, as the agent reported it
        self.assertEqual(local["backoff_seconds"], 15)
        self.assertEqual(local["stages"], {"web": {"actions": 2, "ended": 2, "duration_s": 2.0}, "api": {"actions": 2, "ended": 1, "duration_s": 2.0}})
        self.assertEqual(written["targets"]["shop-live"]["actions"], 1)
        self.assertEqual(written["targets"]["shop-live"]["backoffs"], 0)
        self.assertEqual(written["targets"]["shop-live"]["stages"], {"web": {"actions": 1, "ended": 1, "duration_s": 0.25}})
        self.assertEqual(written["targets"][pilot.THIRD_PARTY]["actions"], 1)
        budget = written["budget"]
        self.assertEqual(budget["surfaces"]["web"]["actions"], 4)
        self.assertEqual(budget["surfaces"]["api"]["actions"], 2)
        self.assertEqual(budget["surfaces"]["web"]["tokens"], 1200)
        self.assertEqual(budget["run"]["tokens"], 1200)
        self.assertTrue(budget["run"]["tokens_measured"])
        self.assertEqual(budget["surfaces"]["api"]["tokens"], None)                        # no stage of the api surface carried tokens: unmeasured, not 0
        self.assertFalse(budget["surfaces"]["api"]["tokens_measured"])
        # what it does not report: HTTP requests per second (the ledger holds no such count)
        self.assertNotIn("requests_per_second", json.dumps(written))
        code, out, err = call("--root", str(self.root), "calibrate", "--run", "20261220-999999-ffff")
        self.assertEqual(code, 2, err)

    def test_a_run_with_actions_and_no_tokens_says_the_budget_shows_zero_because_nothing_recorded_it(self):      # R8c
        self.plan()
        self.add("run.start", 0, mode="quick")
        a = self.start("shop-local", "observe", 2, surface="web")
        self.end(a, 0.5, 2)
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        sentence = ("no ledger entry carries tokens: the token budget is unmeasured (null) because nothing recorded it; add a model.stage entry with --tokens per agent session "
                    "(references/state-protocol.md)")
        self.assertIs(report["tokens_recorded"], False)
        self.assertIn(sentence, report["notes"])
        self.assertEqual(err.count(sentence), 1)                                          # once on standard error
        self.assertEqual(json.loads((self.run_dir / "calibration.json").read_text(encoding="utf-8"))["tokens_recorded"], False)

    def test_a_run_with_a_model_stage_entry_that_has_tokens_says_nothing_about_them(self):                  # R8c
        self.plan()
        self.add("run.start", 0, mode="quick")
        a = self.start("shop-local", "observe", 2, surface="web")
        self.end(a, 0.5, 2)
        self.add("model.stage", 3, model="demo-model", surface="web", tokens=1000)
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertIs(report["tokens_recorded"], True)
        self.assertNotIn("no ledger entry carries tokens", report["notes"])
        self.assertNotIn("no ledger entry carries tokens", err)
        self.assertEqual(report["budget"]["run"]["tokens"], 1000)

    def test_a_run_with_no_action_has_no_token_sentence(self):                                              # R8c: the sentence needs at least one action
        self.plan()
        self.add("run.start", 0, mode="quick")
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertIs(report["tokens_recorded"], False)
        self.assertNotIn("no ledger entry carries tokens", report["notes"] + err)

    def test_calibrate_shows_unmeasured_tokens_as_null_and_never_as_zero(self):        # g125
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.confirmed()
        self.end(self.start("shop-local", "observe", 2, surface="web"), 0.5, 2)
        self.add("model.stage", 3, surface="web", model="demo")                          # a stage that reported no tokens
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 0, err)
        written = json.loads((self.run_dir / "calibration.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(out), written)
        self.assertEqual((written["budget"]["run"]["tokens"], written["budget"]["run"]["tokens_measured"]), (None, False))
        for name, surface in written["budget"]["surfaces"].items():
            self.assertEqual((surface["tokens"], surface["tokens_measured"]), (None, False), name)

    def test_calibrate_stops_on_a_ledger_that_does_not_verify(self):
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.add("backoff", 1, target_id="shop-local", seconds=5, source="seconds", blocked_until="2026-12-20T10:20:05Z")
        text = self.ledger_path.read_text(encoding="utf-8").replace('"seconds":5', '"seconds":9')
        self.ledger_path.write_text(text, encoding="utf-8")
        code, out, err = call("--root", str(self.root), "calibrate", "--run", RUN)
        self.assertEqual(code, 5, err)
        self.assertFalse((self.run_dir / "calibration.json").exists())


BASELINE_REPORT = """# Checkout e2e report

Some private paragraph that is no heading and no list item: PRIVATE-PARAGRAPH-MARK.

## Cart page
- The cart total ignores the discount code on /cart
- Footer links to the legal pages are missing
- Login redirect loops after the session expiry
* Visit https://shop.example.com/search?q=a and see that results are unstable

## Notes
1. Invoice download button looks cramped on small screens
"""


class CompareTests(Base):
    def setUp(self):
        super().setUp()
        self.baseline = self.root.parent / (self.root.name + "-baseline")
        self.baseline.mkdir()
        self.addCleanup(lambda: shutil.rmtree(str(self.baseline), ignore_errors=True))
        (self.baseline / "e2e.md").write_text(BASELINE_REPORT, encoding="utf-8")
        (self.baseline / "notes").mkdir()
        (self.baseline / "notes" / "audit.md").write_text("- " + "Private note about the cashier " * 12 + "\n", encoding="utf-8")
        (self.baseline / "ignored.txt").write_text("- Cart total ignores the discount code\n", encoding="utf-8")
        self.findings = self.run_dir / "findings.jsonl"
        rows = [
            {"id": "F1", "title": "Cart total ignores the discount code", "route": "/cart", "surface": "web"},
            {"id": "F2", "title": "Login redirect loops when the session expires", "route": "/login", "surface": "web"},
            {"id": "F3", "title": "Search page shows results in a random order", "route": "/search", "location": {"uri": "https://shop.example.com/search?page=2"}, "surface": "web"},
            {"id": "F4", "title": "Checkout button stays disabled after an address edit", "route": "/checkout", "surface": "web"},
        ]
        self.findings.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    def snapshot(self):
        return sorted((str(p.relative_to(self.baseline)), p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns) for p in self.baseline.rglob("*"))

    def test_compare_lists_new_known_and_missed(self):
        before = self.snapshot()
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["counts"], {"new": 1, "known": 3, "missed": 6})
        self.assertEqual([item["id"] for item in report["new"]], ["F4"])
        self.assertEqual([item["id"] for item in report["known"]], ["F1", "F2", "F3"])
        known = {item["id"]: item for item in report["known"]}
        self.assertEqual([m["title"] for m in known["F1"]["items"]], ["The cart total ignores the discount code on /cart"])        # by URL path and by keywords
        self.assertEqual([m["title"] for m in known["F2"]["items"]], ["Login redirect loops after the session expiry"])           # by four shared words
        self.assertTrue(known["F3"]["items"][0]["title"].startswith("Visit https://shop.example.com/search"))                       # by the URL path alone
        missed = sorted(m["title"] for m in report["missed"])
        self.assertIn("Footer links to the legal pages are missing", missed)
        self.assertIn("Invoice download button looks cramped on small screens", missed)
        self.assertNotIn("The cart total ignores the discount code on /cart", missed)
        for m in report["missed"]:
            self.assertEqual(set(m), {"file", "line", "title", "kind"})
        # the grammar is headings and list items: a paragraph and a file that is not Markdown are not read
        self.assertNotIn("PRIVATE-PARAGRAPH-MARK", out)
        self.assertEqual([m for m in report["missed"] if m["file"] == "ignored.txt"], [])
        # a baseline line is shown as a title only, never whole
        notes = [m for m in report["missed"] if m["file"].endswith("audit.md")]
        self.assertEqual(len(notes), 1)
        self.assertLessEqual(len(notes[0]["title"]), pilot.TITLE_CHARS)
        self.assertNotIn("Private note about the cashier " * 4, out)
        # the only file written is its own output, inside the run folder; the baseline folder is left exactly as it was
        self.assertEqual(self.snapshot(), before)
        saved = json.loads((self.run_dir / "compare.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["counts"], report["counts"])
        self.assertNotIn("PRIVATE-PARAGRAPH-MARK", json.dumps(saved))
        self.assertEqual(sorted(p.name for p in self.run_dir.iterdir()), ["compare.json", "findings.jsonl"])

    def test_a_known_pairing_shows_how_it_was_made_by_words_with_the_shared_words_or_by_path(self):          # R4 (a), (b)
        rows = [{"id": "W1", "title": "Footer legal banner", "route": "/about", "surface": "web"}]            # two words of one list line: footer, legal
        self.findings.write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        known = json.loads(out)["known"]
        self.assertEqual([k["id"] for k in known], ["W1"])
        item, = known[0]["items"]
        self.assertEqual((item["via"], item["shared"]), ("words", ["footer", "legal"]))
        self.assertEqual(item["title"], "Footer links to the legal pages are missing")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline), "--min-shared", "3")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(([k["id"] for k in report["known"]], [n["id"] for n in report["new"]]), ([], ["W1"]))
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline), "--min-shared", "1")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["known"])                                                         # one shared word is enough when asked
        self.findings.write_text(json.dumps({"id": "P1", "title": "Zzzz qqqq", "route": "/cart"}) + "\n", encoding="utf-8")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline), "--min-shared", "10")
        self.assertEqual(code, 0, err)
        item, = json.loads(out)["known"][0]["items"]
        self.assertEqual((item["via"], item["shared"]), ("path", []))                                     # a path match does not depend on the threshold
        self.assertEqual(item["title"], "The cart total ignores the discount code on /cart")

    def test_the_shared_words_are_sorted_and_at_most_eight(self):                                           # R4 (a)
        words = "alpha bravo charlie delta echoes foxtrot golfer hotel india juliet kilos"
        (self.baseline / "e2e.md").write_text("- %s\n" % words, encoding="utf-8")
        self.findings.write_text(json.dumps({"id": "M1", "title": " ".join(reversed(words.split()))}) + "\n", encoding="utf-8")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        item, = json.loads(out)["known"][0]["items"]
        self.assertEqual(item["shared"], sorted(words.split())[:8])

    def test_min_shared_is_one_to_ten_and_kinds_is_a_list_of_the_two_kinds(self):                           # R4 (b), (c)
        for argv in (("--min-shared", "0"), ("--min-shared", "11"), ("--min-shared", "x"), ("--kinds", "table"), ("--kinds", ""), ("--kinds", "heading,list,heading")):
            code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline), *argv)
            self.assertEqual(code, 2, (argv, err))
            self.assertFalse((self.run_dir / "compare.json").exists(), argv)

    def test_kinds_list_reads_the_list_items_only_and_the_report_counts_the_kinds(self):                    # R4 (c), (d)
        folder = self.root.parent / (self.root.name + "-kinds-baseline")
        folder.mkdir()
        self.addCleanup(lambda: shutil.rmtree(str(folder), ignore_errors=True))
        (folder / "notes.md").write_text("# Cart notes\n\n## Search notes\n\n- first known issue about carts\n- second known issue about search\n- third known issue about login\n", encoding="utf-8")
        for kinds, wanted, by_kind in ((None, 5, {"heading": 2, "list": 3}), ("list", 3, {"heading": 0, "list": 3}), ("heading", 2, {"heading": 2, "list": 0}),
                                       ("list,heading", 5, {"heading": 2, "list": 3})):
            extra = ("--kinds", kinds) if kinds else ()
            code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(folder), *extra)
            self.assertEqual(code, 0, err)
            report = json.loads(out)
            self.assertEqual((report["baseline"]["items"], report["baseline"]["by_kind"]), (wanted, by_kind), kinds)
            self.assertEqual(sum(report["baseline"]["files"].values()), wanted)
            self.assertEqual(len(report["missed"]), wanted)                                                    # a kind left out is not an item, so it is not missed either
            self.assertEqual({m["kind"] for m in report["missed"]}, {k for k, n in by_kind.items() if n})

    def test_without_the_new_flags_the_report_is_todays_plus_the_new_fields(self):                          # R4
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["counts"], {"new": 1, "known": 3, "missed": 6})                                # as before
        self.assertEqual(report["baseline"]["by_kind"], {"heading": 3, "list": 6})
        self.assertEqual(set(report["baseline"]), {"items", "files", "by_kind"})
        for known in report["known"]:
            for item in known["items"]:
                self.assertEqual(set(item), {"file", "line", "title", "via", "shared"})
                self.assertIn(item["via"], ("path", "words"))
                self.assertLessEqual(len(item["shared"]), 8)
                self.assertEqual(item["shared"], sorted(item["shared"]))
                self.assertEqual(item["shared"] == [], item["via"] == "path")

    def test_compare_counts_the_items_it_read_from_each_baseline_file(self):                 # gap 88
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        files = report["baseline"]["files"]
        self.assertEqual(sorted(files), ["e2e.md", "notes/audit.md"])                         # ignored.txt is not Markdown and is not counted
        self.assertEqual(sum(files.values()), report["baseline"]["items"])
        self.assertEqual(files["notes/audit.md"], 1)
        self.assertEqual(json.loads((self.run_dir / "compare.json").read_text(encoding="utf-8"))["baseline"], report["baseline"])
        self.assertNotIn("holds no Markdown note", err)

    def test_compare_with_a_baseline_that_reads_as_nothing_says_so(self):
        empty = self.root.parent / (self.root.name + "-empty-baseline")
        empty.mkdir()
        self.addCleanup(lambda: shutil.rmtree(str(empty), ignore_errors=True))
        (empty / "findings.jsonl").write_text('{"title": "x"}\n', encoding="utf-8")           # a findings file in a baseline folder: not a note
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(empty))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["baseline"], {"items": 0, "files": {}, "by_kind": {"heading": 0, "list": 0}})
        self.assertEqual(report["counts"]["new"], 4)
        self.assertIn("folder of the known-issue notes", err)

    def test_compare_has_no_out_and_writes_only_compare_json_at_the_top_of_the_run_folder(self):
        for flag in ("--out", "--output"):
            for target in (self.run_dir / "ledger.jsonl", self.run_dir / "plan.json", self.run_dir / "notes.txt", self.baseline / "x.json"):
                code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline), flag, str(target))
                self.assertEqual(code, 2, (flag, err))                                         # there is no such option
                self.assertFalse(target.exists(), target)
        self.assertFalse(hasattr(pilot, "NO_WRITE_NAMES"))
        (self.run_dir / "ledger.jsonl").write_text("held\n", encoding="utf-8")
        deeper = self.run_dir / "web" / "found"
        deeper.mkdir(parents=True)
        shutil.copy(str(self.findings), str(deeper / "more.jsonl"))
        before = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(deeper / "more.jsonl"), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        added = [p for p in sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")) if p not in before]
        self.assertEqual(added, [".deep-qa/runs/%s/compare.json" % RUN])                       # at the top of the run folder, whatever the depth of the findings
        self.assertEqual((self.run_dir / "ledger.jsonl").read_text(encoding="utf-8"), "held\n")

    def test_compare_writes_into_the_pulled_run_folder_of_its_findings(self):
        pulled = self.root / ".deep-qa/remote" / LEASE / "runs" / RUN
        pulled.mkdir(parents=True)
        shutil.copy(str(self.findings), str(pulled / "findings.jsonl"))
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(pulled / "findings.jsonl"), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads((pulled / "compare.json").read_text(encoding="utf-8"))["counts"], json.loads(out)["counts"])
        self.assertFalse((self.run_dir / "compare.json").exists())                               # the project's own run is not the one that was compared

    def test_compare_writes_into_a_numbered_copy_of_a_pulled_run_and_not_into_a_look_alike(self):
        for name, ok in ((RUN + ".3", True), (RUN + ".notes", False), (RUN + ".1", False), (RUN + ".03", False)):
            pulled = self.root / ".deep-qa/remote" / LEASE / "runs" / name
            pulled.mkdir(parents=True)
            shutil.copy(str(self.findings), str(pulled / "findings.jsonl"))
            code, out, err = call("--root", str(self.root), "compare", "--findings", str(pulled / "findings.jsonl"), "--baseline", str(self.baseline))
            self.assertEqual(code, 0 if ok else 2, (name, err))
            self.assertEqual((pulled / "compare.json").exists(), ok, name)

    def pulled_copies(self, **marked):
        """Pulled copies `<run>`, `<run>.2`, ... in the folder of the pulled runs of a lease, each with the demo findings; `marked` maps a name suffix to True for a copy that holds `incomplete.json`."""
        parent = self.root / ".deep-qa/remote" / LEASE / "runs"
        made = {}
        for number, name in enumerate((RUN, RUN + ".2", RUN + ".3")):
            folder = parent / name
            folder.mkdir(parents=True)
            shutil.copy(str(self.findings), str(folder / "findings.jsonl"))
            os.utime(str(folder), (START + number, START + number))
            if marked.get(name[len(RUN):].lstrip(".") or "1"):
                (folder / "incomplete.json").write_text("{}\n", encoding="utf-8")
            made[name] = folder
        return made

    def compare_in(self, folder):
        return call("--root", str(self.root), "compare", "--findings", str(folder / "findings.jsonl"), "--baseline", str(self.baseline))

    def test_compare_refuses_a_copy_that_failed_verification_names_the_file_and_points_to_the_newest_complete_copy(self):
        copies = self.pulled_copies(**{"3": True})
        code, out, err = self.compare_in(copies[RUN + ".3"])
        self.assertEqual(code, 2, err)
        self.assertIn("incomplete.json", err)
        self.assertIn(RUN + ".2", err)                                                          # the newest complete copy, not the oldest
        self.assertIn("newest complete copy: " + RUN + ".2", err)
        self.assertFalse((copies[RUN + ".3"] / "compare.json").exists())
        code, out, err = self.compare_in(copies[RUN + ".2"])                                    # a complete copy still compares
        self.assertEqual(code, 0, err)

    def test_compare_of_an_incomplete_copy_with_no_complete_one_names_none(self):
        copies = self.pulled_copies(**{"1": True, "2": True, "3": True})
        code, out, err = self.compare_in(copies[RUN + ".2"])
        self.assertEqual(code, 2, err)
        self.assertIn("incomplete.json", err)
        self.assertIn("no complete copy", err)

    def test_audit_and_calibrate_refuse_an_incomplete_pulled_copy_by_its_dir(self):
        copies = self.pulled_copies(**{"2": True})
        for command in ("audit", "calibrate"):
            code, out, err = call("--root", str(self.root), command, "--run", RUN, "--dir", str(copies[RUN + ".2"]))
            self.assertEqual(code, 2, (command, err))
            self.assertIn("incomplete.json", err)
            self.assertIn("newest complete copy: " + RUN + ".3", err)
            self.assertEqual(out, "")

    def test_audit_and_calibrate_take_a_dir_only_below_the_project_runs_or_the_pulled_copies(self):
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.confirmed()
        self.start("shop-local", "observe", 2)
        elsewhere = self.root.parent / (self.root.name + "-elsewhere")
        shutil.copytree(str(self.run_dir), str(elsewhere))                                        # a verified ledger, copied out of `.deep-qa`
        self.addCleanup(lambda: shutil.rmtree(str(elsewhere), ignore_errors=True))
        inside = self.root / ".deep-qa" / "not-a-run"
        shutil.copytree(str(self.run_dir), str(inside))                                           # below `.deep-qa`, but no run folder
        numbered = self.root / ".deep-qa/remote" / LEASE / "runs" / (RUN + ".2")
        shutil.copytree(str(self.run_dir), str(numbered))
        for command in ("audit", "calibrate"):
            for refused in (elsewhere, inside, self.root / ".deep-qa/remote" / LEASE / "runs"):
                code, out, err = call("--root", str(self.root), command, "--run", RUN, "--dir", str(refused))
                self.assertEqual(code, 2, (command, str(refused), err))
                self.assertIn("--dir must be a run folder of this project or a pulled copy below .deep-qa/remote", err)
                self.assertEqual(out, "")
            for allowed in (numbered, self.run_dir):
                code, out, err = call("--root", str(self.root), command, "--run", RUN, "--dir", str(allowed))
                self.assertEqual(code, 0, (command, str(allowed), err))
        self.assertFalse((elsewhere / "calibration.json").exists())

    def test_audit_and_calibrate_refuse_a_subfolder_of_a_run_and_a_run_whose_ledger_is_a_link_elsewhere(self):      # LEDGER:X12, the rule of L209
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.confirmed()
        self.start("shop-local", "observe", 2)
        runs = self.root / ".deep-qa" / "runs"
        sub = self.run_dir / "sub"
        sub.mkdir()
        shutil.copy(str(self.run_dir / "ledger.jsonl"), str(sub / "ledger.jsonl"))                 # a verified ledger one level below the run folder
        other = runs / "20261220-111111-bbbb"
        other.mkdir()
        (other / "ledger.jsonl").symlink_to(self.run_dir / "ledger.jsonl")                         # a run folder of the project whose ledger is the first run's
        outside = self.root.parent / (self.root.name + "-outside")
        outside.mkdir()
        self.addCleanup(lambda: shutil.rmtree(str(outside), ignore_errors=True))
        shutil.copy(str(self.run_dir / "ledger.jsonl"), str(outside / "ledger.jsonl"))
        out_of_project = runs / "20261220-222222-cccc"
        out_of_project.mkdir()
        (out_of_project / "ledger.jsonl").symlink_to(outside / "ledger.jsonl")                     # and one whose ledger lies outside the project
        for command in ("audit", "calibrate"):
            for label, refused in (("a subfolder of a run", sub), ("a ledger that links to another run", other), ("a ledger that links out of the project", out_of_project)):
                code, out, err = call("--root", str(self.root), command, "--run", RUN, "--dir", str(refused))
                self.assertEqual(code, 2, (command, label, err))
                self.assertIn("--dir must be a run folder of this project or a pulled copy below .deep-qa/remote", err)
                self.assertEqual(out, "")
        for folder in (self.run_dir, sub, other, out_of_project, outside):
            self.assertFalse((folder / "calibration.json").exists(), str(folder))

    def test_a_copy_whose_marker_cannot_be_checked_is_read_as_incomplete(self):
        copies = self.pulled_copies()
        self.assertFalse(pilot.marked_incomplete(copies[RUN]))
        with mock.patch.object(importkit, "present", side_effect=importkit.Skip("cannot be checked")):
            self.assertTrue(pilot.marked_incomplete(copies[RUN]))
            code, out, err = self.compare_in(copies[RUN])
        self.assertEqual(code, 2, err)

    def test_the_copy_grammar_is_one_and_built_on_the_run_id(self):
        for name, wanted in ((RUN, (RUN, 1)), (RUN + ".2", (RUN, 2)), (RUN + ".999999", (RUN, 999999)), (RUN + ".1", None), (RUN + ".02", None), (RUN + ".1000000", None),
                             (RUN + ".notes", None), (RUN + ".2x", None), (RUN + ".", None), ("x" + RUN, None), (RUN + "\n", None), (".pull-" + RUN + "-ab", None)):
            self.assertEqual(pilot.copy_parts(name), wanted, name)

    def test_one_shared_word_is_no_match_and_a_path_of_one_slash_is_none(self):
        (self.baseline / "e2e.md").write_text("- Checkout was fine, see / for the start\n- The banner says nothing useful\n", encoding="utf-8")
        (self.root / ".deep-qa/runs" / RUN / "findings.jsonl").write_text(json.dumps({"id": "F9", "title": "Checkout banner flickers", "route": "/"}) + "\n", encoding="utf-8")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["counts"]["new"], report["counts"]["known"]), (1, 0))             # `checkout` is one word, `banner` another item's word: no item shares two with the title

    def test_compare_refuses_a_findings_file_outside_a_run_folder_and_a_broken_line(self):
        elsewhere = self.root / "findings.jsonl"
        elsewhere.write_text("{}\n", encoding="utf-8")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(elsewhere), "--baseline", str(self.baseline))
        self.assertEqual(code, 2, err)
        self.assertFalse((self.root / "compare.json").exists())
        self.assertEqual(sorted(p.name for p in self.baseline.iterdir()), ["e2e.md", "ignored.txt", "notes"])
        with open(str(self.findings), "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        code, out, err = call("--root", str(self.root), "compare", "--findings", str(self.findings), "--baseline", str(self.baseline))
        self.assertEqual(code, 5, err)
        self.assertIn("line 5", err)


class UnsetNoteTests(Base):
    """R8b: the controller-side pilot scripts do not print the note that a role's variable is not set (the value exists on the lease only); every other script keeps it."""

    ROLE_SCOPE = SCOPE + "roles:\n  - name: shopper\n    username: ${QA_DEMO_USER}\n    token: ${QA_DEMO_TOKEN}\n"      # the field `token` is filled by the run's login and never named by the note; `username` is

    def setUp(self):
        super().setUp()
        (self.root / ".deep-qa/scope.yml").write_text(self.ROLE_SCOPE, encoding="utf-8")
        (self.root / "docker-compose.yml").write_text(COMPOSE, encoding="utf-8")
        (self.root / ".env.example").write_text(ENV_EXAMPLE, encoding="utf-8")
        self.plan()
        self.add("run.start", 0, mode="quick")
        self.confirmed(self.ROLE_SCOPE)
        a = self.start("shop-local", "observe", 2)
        self.end(a, 0.5, 2)
        for name in ("QA_DEMO_USER", "QA_DEMO_TOKEN"):
            os.environ.pop(name, None)
        secrets_scrub.clear_cache()
        self.addCleanup(secrets_scrub.clear_cache)

    def test_the_note_exists_for_a_script_that_keeps_it(self):                                              # the premise: the variable is unset and the note is real
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            secrets_scrub.values_for(self.root, {})
        self.assertIn("secrets_scrub: the scope names ${QA_DEMO_USER} but it is not set", err.getvalue())
        self.assertNotIn("QA_DEMO_TOKEN", err.getvalue())                                                   # the role's `token` is left out of the note

    def test_audit_calibrate_and_pilot_env_print_no_secrets_scrub_line(self):
        for argv in (("--root", str(self.root), "audit", "--run", RUN), ("--root", str(self.root), "calibrate", "--run", RUN)):
            secrets_scrub.clear_cache()
            code, out, err = call(*argv)
            self.assertIn(code, (0, 5), err)
            self.assertNotIn("secrets_scrub:", err, argv)
        secrets_scrub.clear_cache()
        code, out, err = call_env("--root", str(self.root), "--compose", str(self.root / "docker-compose.yml"))
        self.assertEqual(code, 0, err)
        self.assertNotIn("secrets_scrub:", err)


class ProtocolTests(unittest.TestCase):
    """The tools are wired in: the importer table, the documented commands, the hook and the protocol reference."""

    def test_pilot_is_an_importer_of_the_guard_and_its_arguments_are_data(self):
        self.assertIn("skills/deep-qa/scripts/pilot.py", tools.IMPORTER_PATHS)
        script = str(DEEPQA / "pilot.py")
        for argv in (["python3", script, "compare", "--findings", "f.jsonl", "--baseline", "nuclei"], ["python3", script, "audit", "--run", RUN, "--scope", "zap"]):
            self.assertIsNone(tools.required_class(argv), argv)
        self.assertEqual(tools.required_class(["python3", "/tmp/pilot.py", "compare", "--baseline", "nuclei"]), "active-scan")        # a script of the same name elsewhere is no importer

    def test_pilot_env_writes_a_file_so_it_is_no_importer_and_its_arguments_are_read(self):
        self.assertFalse(any(path.endswith("pilot_env.py") for path in tools.IMPORTER_PATHS))
        for name in ("pilot_env.py", "pilot_env"):
            self.assertNotIn(name, tools.READ_ONLY_SCRIPTS)
        script = str(DEEPQA / "pilot_env.py")
        self.assertEqual(tools.required_class(["python3", script, "--compose", "c.yml", "--set", "nuclei"]), "active-scan")
        self.assertEqual(tools.required_class(["python3", "-B", script, "--root", ".", "--compose", "c.yml", "nmap"]), "active-scan")
        self.assertIsNone(tools.required_class(["python3", script, "--compose", "docker-compose.yml", "--set", "SEND_UPDATES=false"]))

    def test_the_hook_lets_the_documented_audit_on_a_lease_and_the_env_script_through(self):
        hook = PLUGIN / "hooks/guard.py"
        remote = 'python3 "%s" --root "$PILOT" exec --lease %s -- python3 {PLUGIN}/skills/deep-qa/scripts/pilot.py audit --run %s' % (DEEPQA / "remote.py", LEASE, RUN)
        for command in (remote, 'python3 "%s" --root . --compose docker-compose.yml --set SEND_UPDATES=false' % (DEEPQA / "pilot_env.py"),
                        'python3 "%s" --root . audit --run %s' % (DEEPQA / "pilot.py", RUN)):
            event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
            done = subprocess.run([sys.executable, "-B", str(hook)], input=json.dumps(event), text=True, capture_output=True, timeout=60, cwd=str(PLUGIN))
            decision = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout.strip() else None
            self.assertIn(decision, (None, "allow"), (command, done.stdout[:300]))
        # the consent of `secrets` is asked for with a file as with names; `push --state` and a pull are infrastructure
        for command, wanted in (('python3 "%s" secrets --lease %s --env-file .deep-qa/env/pilot.env --yes' % (DEEPQA / "remote.py", LEASE), "ask"),
                                ('python3 "%s" secrets --lease %s --env-file .deep-qa/env/pilot.env' % (DEEPQA / "remote.py", LEASE), None),
                                ('python3 "%s" push --lease %s --project . --state' % (DEEPQA / "remote.py", LEASE), None)):
            event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
            done = subprocess.run([sys.executable, "-B", str(hook)], input=json.dumps(event), text=True, capture_output=True, timeout=60, cwd=str(PLUGIN))
            decision = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout.strip() else None
            self.assertEqual(decision if decision != "allow" else None, wanted, (command, done.stdout[:300]))
        # the documented order of the remote session: the run and its confirmation come before the stack, and only the confirmation asks the owner
        forms = (("state.py", "new-run --mode standard --lease %s" % LEASE, "", None),
                 ("qa-guard/scripts/qa_guard.py", "--root . scope confirm --run %s --answer yes" % RUN, "", "ask"),
                 ("sandbox.py", "up --run %s --compose .deep-qa/env/compose.yml --env-file {SECRETS} --pin app:3000=38080" % RUN, "", None),
                 ("sandbox.py", "up --run %s --compose .deep-qa/env/compose.yml" % RUN, "--with-secrets ", None),
                 ("sandbox.py", "seed --run %s --service app --file .deep-qa/env/seed.sh" % RUN, "", None))
        for script, rest, flag, wanted in forms:
            path = script if "/" in script else "deep-qa/scripts/" + script
            command = 'python3 "%s" --root "$PILOT" exec --lease %s %s-- python3 {PLUGIN}/skills/%s %s' % (DEEPQA / "remote.py", LEASE, flag, path, rest)
            event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
            done = subprocess.run([sys.executable, "-B", str(hook)], input=json.dumps(event), text=True, capture_output=True, timeout=60, cwd=str(PLUGIN))
            decision = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout.strip() else None
            self.assertEqual(decision if decision != "allow" else None, wanted, (command, done.stdout[:300]))
        # `env` is no command of `pilot.py` and `audit` has no `--remote`: a lease is audited through `remote.py exec`
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                pilot.build_parser().parse_args(["--root", ".", "env", "--compose", "docker-compose.yml"])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                pilot.build_parser().parse_args(["audit", "--run", RUN, "--remote", LEASE])

    def test_the_protocol_reference_states_the_rules_of_the_pilots(self):
        text = " ".join((DEEPQA.parent / "references/pilots.md").read_text(encoding="utf-8").split())
        for phrase in ("fresh clone of the project at its default branch", "Never copy any `.env*` file of a local clone to a lease", "under the pilot project's `.deep-qa/env/`, never in the plugin repository",
                       "The owner sets `lease_budget_eur` in the scope menu", "the draft writes 0", "`lease.py sweep` once for each lease kind used", "Delete is the controller's own step and comes last, after the audit",
                       "A failing `pull` is fixed and repeated **before** the delete", "`left_out` and `skipped`", "`pilot_env.py`", "environment not built", "(P1 to P5)",
                       "iOS was verified live on a rented Mac (Namespace), amended by owner decision 4 of 2026-12-17", "no rented machine is forgotten", "without an LLM",
                       "switches only", "`include`, `extends` and `env_file` are not followed", "`remote.py push --state`", "`remote.py secrets --env-file`", "take no `DEEP_QA_` prefix",
                       "`pilot.env` is never committed and never pushed", "`sandbox.py up --env-file {SECRETS}`", "`seed --file .deep-qa/env/<script>`", "`--pin SERVICE:TARGET=HOSTPORT`", "`--with-secrets` is still needed",
                       "`lease.py delete` and `lease.py sweep` take `--root \"$PILOT\"`", "as a menu here, on this machine", "The owner's answer is recorded on the lease in step 4", "`{\"run_id\": ..., \"dir\": ...}`", "`.deep-qa/remote/$LEASE/runs/$REMOTE_RUN/`", "{PLUGIN}/skills/deep-qa/scripts/pilot.py audit --run", "remote.py\" --root \"$PILOT\" exec --lease"):
            self.assertIn(phrase, text, phrase)
        self.assertNotIn("--seed", text)                                                       # the seed is its own step, run through `remote.py exec`
        self.assertNotIn("--remote", text)                                                     # the audit on a lease is `remote.py exec`, not an option of `pilot.py`
        self.assertNotIn("pilot.py env", text.replace("`pilot_env.py`", ""))
        for step in ("Scope draft, then the owner's menu, then confirm", "The environment", "The remote session", "The surfaces", "Production: observe only", "Audit on the lease", "Pull", "Compare",
                     "Calibrate", "Audit", "Delete"):
            self.assertIn("**%s.**" % step, text, step)
        order = [text.index(marker) for marker in ("**The environment.**", "**The remote session.**", "**The surfaces.**", "**Audit on the lease.**", "**Pull.**", "**Compare.**", "**Calibrate.**", "**Audit.**", "**Delete.**")]
        self.assertEqual(order, sorted(order))                                                  # the steps stand in the order the commands run
        block = (DEEPQA.parent / "references/pilots.md").read_text(encoding="utf-8").split("```bash\n", 1)[1].split("```", 1)[0]
        marks = ["pilot_env.py", "push --lease", "--env-file", "--env-file", "state.py new-run", "scope confirm", "sandbox.py up --run \"$REMOTE_RUN\" --compose .deep-qa/env/compose.yml --env-file {SECRETS}", "sandbox.py seed --run \"$REMOTE_RUN\" --service app --file", "pilot.py audit --run \"$REMOTE_RUN\"\n", "pull --lease", "compare --findings",
                 "calibrate --run", "pilot.py\" --root \"$PILOT\" audit", "delete --lease", "sweep\n"]
        at, found = 0, []
        for mark in marks:
            at = block.index(mark, at) + 1
            found.append(at)
        self.assertEqual(found, sorted(found), marks)
        self.assertLess(block.index("state.py new-run"), block.index("scope confirm"))                    # the run exists and is confirmed before the stack: `sandbox.py up` and `seed` need the run
        self.assertLess(block.index("scope confirm"), block.index("sandbox.py up"))
        self.assertLess(block.index("sandbox.py up"), block.index("sandbox.py seed"))
        self.assertLess(block.index("secrets --lease"), block.index("state.py new-run"))
        self.assertLess(text.index("`state.py new-run`"), text.index("only then the stack is brought up"))
        for line in block.splitlines():
            if "pilot.py\" --root" in line:                                                    # what runs after the pull reads the pulled folder, never a local run that does not exist
                self.assertIn('"$PULLED', line)                                                    # the folder the pull summary names: the newest copy, not the first
                self.assertNotIn("$RUN\"", line.replace("$REMOTE_RUN\"", ""))
        self.assertIn("references/pilots.md", (DEEPQA.parent / "SKILL.md").read_text(encoding="utf-8"))

    def test_the_clis_run_as_scripts(self):
        done = subprocess.run([sys.executable, "-B", str(DEEPQA / "pilot.py"), "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        for word in ("audit", "calibrate", "compare"):
            self.assertIn(word, done.stdout)
        self.assertNotIn(" env ", done.stdout)
        self.assertNotIn("--remote", done.stdout)
        shown = subprocess.run([sys.executable, "-B", str(DEEPQA / "pilot_env.py"), "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("--compose", shown.stdout)
        self.assertNotIn("--seed", shown.stdout)
        self.assertNotIn("--out", shown.stdout)


if __name__ == "__main__":
    unittest.main()
