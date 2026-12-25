"""Plan 6, task 11 (A2-3): a cli target with `network: sandbox` joins the run's internal sandbox networks instead of `--network none`.

No test starts Docker: the `RUNNER` seam answers `docker network inspect` and the guard command, and the commands of the real `target_run.argv` are read as argument lists."""
from __future__ import annotations

import contextlib
import io
import json
import os
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_cmd
import cli_discover
import cmdkit
import provision
import publish
import sandbox
import scope as scope_mod
import scope_yaml
import target_run
import targets
from scope import _DRAFT_HEADER, parse_scope, public_view
from test_cli_cmd import Seam
from test_target_run import fixture_lock

RUN = "20261204-101500-abcd"
OTHER_RUN = "20261204-101500-beef"
SCAN = "qa-%s_qa_scan" % RUN
DEFAULT = "qa-%s_default" % RUN
CLASSES = ["observe", "mutate", "active-scan"]


def scope_with(drop=(), **extra):
    target = {"id": "cli-shopctl", "kind": "cli", "match": "shopctl", "env": "local", "classes": CLASSES, "run": ["shopctl"], "binary": "dist/shopctl"}
    target.update(extra)
    for key in drop:
        del target[key]
    doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": [target]}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)


def described(name, *, internal=True, labelled=RUN, isolated=True, gateway=False):
    options = dict(provision.GATEWAY_ISOLATION) if isolated else {}
    config = {"Subnet": "192.0.2.0/24"}
    if gateway:
        config["Gateway"] = "192.0.2.1"
    return {"Name": name, "Internal": internal, "Labels": {provision.RUN_LABEL: labelled} if labelled else {}, "Options": options, "IPAM": {"Config": [config]}}


def env_json(**kw):
    env = {"schema": sandbox.ENV_SCHEMA, "project": "qa-" + RUN, "compose_files": ["compose.yml"], "services": {}, "seeds": [], "network": SCAN, "networks": [SCAN, DEFAULT],
           "started_at": "2026-12-17T10:00:00Z", "stopped_at": None}
    env.update(kw)
    return env


class NetSeam(Seam):
    """The seam plus `docker network inspect`: every network is internal and this run's unless `inspected` says otherwise."""

    def __init__(self):
        super().__init__()
        self.inspected = {}
        self.inspects = []

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        if argv[:3] == ["docker", "network", "inspect"]:
            name = argv[-1]
            self.inspects.append(name)
            return 0, json.dumps([self.inspected.get(name) or described(name)]), ""
        return super().__call__(argv, **kw)


class Validation(unittest.TestCase):
    def parse(self, **extra):
        return parse_scope(scope_with(**extra), {})

    def test_the_field_is_none_or_sandbox_on_a_cli_target(self):
        for value in ("none", "sandbox"):
            s = self.parse(network=value)
            self.assertEqual(s.errors, ())
            self.assertEqual(s.targets[0].network, value)
            self.assertEqual(public_view(s)["targets"][0]["network"], value)
        s = self.parse()
        self.assertEqual((s.errors, s.targets[0].network), ((), None))                       # without the field nothing changes: no key in the view either
        self.assertNotIn("network", public_view(s)["targets"][0])

    def test_any_other_value_or_kind_is_refused_and_named(self):
        for value in ("bridge", "host", "", "Sandbox", 5, True, ["sandbox"], None):
            s = self.parse(network=value)
            self.assertEqual(s.targets, (), value)
            self.assertEqual(len(s.errors), 1, (value, s.errors))
            self.assertIn("network must be none or sandbox", s.errors[0])
        mcp = {"id": "m", "kind": "mcp", "match": "shop-mcp", "env": "local", "classes": ["observe"], "run": ["server"], "service": "web", "network": "sandbox"}
        host = {"id": "h", "kind": "host", "match": "localhost", "env": "local", "classes": ["observe"], "network": "sandbox"}
        for entry, text in ((mcp, "network belongs to a cli target only"), (host, "network belongs to a cli target only")):
            doc = {"version": 1, "targets": [entry]}
            s = parse_scope(scope_yaml.dumps(doc), {})
            self.assertEqual(s.targets, ())
            self.assertIn(text, s.errors[0])

    def test_the_launch_carries_it(self):
        s = self.parse(network="sandbox")
        self.assertEqual(target_run.launch_of(s, "shopctl", root=make_project(self, {"dist/shopctl": "x"})).network, "sandbox")
        self.assertEqual(target_run.Launch(name="shopctl", run=("shopctl",), binary="dist/shopctl").network, None)
        with self.assertRaises(target_run.Refused):
            target_run.Launch(name="shopctl", run=("shopctl",), binary="dist/shopctl", network="bridge")
        with self.assertRaises(target_run.Refused):
            target_run.Launch(name="shop-mcp", run=("s",), transport="stdio", service="web", network="sandbox")


class RunnerArgv(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"dist/shopctl": "#!/bin/sh\n", ".deep-qa/scope.yml": "version: 1\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.lock = fixture_lock()
        self.launch = target_run.Launch(name="shopctl", run=("shopctl",), binary="dist/shopctl")
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        self.addCleanup(mock.patch.stopall)

    def argv(self, network):
        return target_run.argv(self.launch, ["status"], root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), network=network, dry_run=True)

    def networks(self, command):
        return [command[i + 1] for i, word in enumerate(command) if word == "--network"]

    def test_none_is_the_default_and_a_list_gives_one_flag_each(self):
        self.assertEqual(self.networks(self.argv("none")), ["none"])
        both = self.argv([SCAN, DEFAULT])
        self.assertEqual(self.networks(both), [SCAN, DEFAULT])
        self.assertNotIn("none", self.networks(both))
        self.assertEqual(self.argv([SCAN]).count("--network"), 1)
        for word in ("--privileged", "--net=host", "--network=host", "-p", "--publish", "--add-host"):
            self.assertNotIn(word, both)

    def test_nothing_but_the_runs_own_internal_networks_is_joined(self):
        bad = ("bridge", "host", "none", "default", "container:qa-%s-fwd" % RUN, "", "-x", "a b", "qa-%s_publish" % RUN, "qa-%s_egress_out" % RUN, "qa-%s_egress_in" % RUN,
               "qa-%s_mobsf" % RUN, "qa-%s_probe" % RUN, "qa-%s_tg_out" % RUN, "qa-%s_tg_in" % RUN, "qa-%s_default" % OTHER_RUN, "qa-other_default", "qa-x", 5, None)
        for name in bad:
            with self.subTest(name), self.assertRaises(ValueError):
                self.argv([SCAN, name])
        for text in ("bridge", "host", "qa-%s_qa_scan" % RUN, "sandbox"):
            with self.subTest(text), self.assertRaises(ValueError):
                self.argv(text)                                                                # a bare name is not a network the runner takes: only the lists `sandbox_networks` makes
        with self.assertRaises(ValueError):
            self.argv([])
        with self.assertRaises(ValueError):
            self.argv([SCAN, SCAN])
        self.assertEqual(self.networks(self.argv([SCAN, "shared-net"])), [SCAN, "shared-net"])      # a network of a plain name from an explicit `name:` is let through here, and inspected by `sandbox_networks`


class SandboxNetworks(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        self.run_dir.mkdir(parents=True)
        self.seam = NetSeam()

    def write(self, env):
        (self.run_dir / "env.json").write_text(json.dumps(env), encoding="utf-8")

    def call(self, **kw):
        return target_run.sandbox_networks(self.root, RUN, runner=self.seam, **kw)

    def test_the_recorded_networks_are_inspected_and_returned(self):
        self.write(env_json())
        self.assertEqual(self.call(), [SCAN, DEFAULT])
        self.assertEqual(self.seam.inspects, [SCAN, DEFAULT])

    def test_a_sandbox_that_is_not_up_is_refused_with_the_reason(self):
        with self.assertRaises(target_run.Refused) as ctx:
            self.call()
        self.assertIn("is not up", str(ctx.exception))
        self.assertIn("run sandbox.py up first", str(ctx.exception))
        self.write(env_json(stopped_at="2026-12-17T11:00:00Z"))
        with self.assertRaises(target_run.Refused) as ctx:
            self.call()
        self.assertIn("stopped", str(ctx.exception))
        self.assertEqual(self.seam.inspects, [])

    def test_an_older_env_json_without_the_list_gives_the_scan_network(self):
        env = env_json()
        env.pop("networks")
        self.write(env)
        self.assertEqual(self.call(), [SCAN])

    def test_a_dry_run_reads_the_file_and_asks_the_engine_nothing(self):
        self.write(env_json())
        self.assertEqual(self.call(dry_run=True), [SCAN, DEFAULT])
        self.assertEqual(self.seam.inspects, [])
        os.unlink(self.run_dir / "env.json")
        with self.assertRaises(target_run.Refused):
            self.call(dry_run=True)

    def test_a_network_with_a_way_out_or_of_another_run_is_never_joined(self):
        self.write(env_json())
        for name, found in (("not internal", described(DEFAULT, internal=False)), ("no isolation", described(DEFAULT, isolated=False)),
                            ("a gateway address", described(DEFAULT, gateway=True)), ("another run", described(DEFAULT, labelled=OTHER_RUN)),
                            ("no label", described(DEFAULT, labelled=None))):
            with self.subTest(name):
                self.seam.inspected = {DEFAULT: found}
                with self.assertRaises(target_run.Refused) as ctx:
                    self.call()
                self.assertIn(DEFAULT, str(ctx.exception))
        for recorded in (["bridge"], [SCAN, "host"], [SCAN, "qa-%s_publish" % RUN], [], "x", [SCAN, 5], ["qa-%s_default" % OTHER_RUN]):
            with self.subTest(recorded=recorded):
                self.write(env_json(networks=recorded))
                self.seam.inspected = {}
                with self.assertRaises(target_run.Refused):
                    self.call()


class CliRuns(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_with(network="sandbox"), "dist/shopctl": "#!/bin/sh\n", "src/app.py": "print(1)\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.seam = NetSeam()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.seam).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: None).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_cmd.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def sandbox_up(self, **kw):
        (self.run_dir / "env.json").write_text(json.dumps(env_json(**kw)), encoding="utf-8")

    def run_status(self, *extra):
        return self.main("run", "--run", RUN, "--target", "cli:shopctl", "--input", "benign", "--repeat", "1", *extra, "--", "status")

    def networks_of_calls(self):
        calls = [c for c in self.seam.calls if c.get("words") is not None]
        self.assertTrue(calls)
        return [[c["inner"][i + 1] for i, word in enumerate(c["inner"]) if word == "--network"] for c in calls]

    def test_with_the_sandbox_up_the_target_joins_its_networks_and_nothing_else(self):
        self.sandbox_up()
        code, out, err = self.run_status()
        self.assertEqual(code, 0, err)
        for networks in self.networks_of_calls():
            self.assertEqual(networks, [SCAN, DEFAULT])
        self.assertTrue(set(self.seam.inspects) <= {SCAN, DEFAULT})
        for call in self.seam.calls:
            for word in ("--privileged", "-p", "--publish", "--net=host", "--network=host"):
                self.assertNotIn(word, call["argv"])

    def test_without_the_field_or_with_none_the_target_has_no_network(self):
        for text in (scope_with(), scope_with(network="none")):
            (self.root / ".deep-qa/scope.yml").write_text(text, encoding="utf-8")
            (self.run_dir / "env.json").unlink(missing_ok=True)
            confirm_scope(self.root, RUN)
            self.seam.calls.clear()
            code, _out, err = self.run_status()
            self.assertEqual(code, 0, err)
            self.assertEqual(self.networks_of_calls(), [["none"]])
            self.assertEqual(self.seam.inspects, [])

    def test_no_sandbox_is_exit_2_and_names_the_reason(self):
        code, out, err = self.run_status()
        self.assertEqual(code, 2, err)
        self.assertIn("network: sandbox", err)
        self.assertIn("is not up", err)
        self.assertEqual([c for c in self.seam.calls if c.get("words") is not None], [])
        self.sandbox_up(stopped_at="2026-12-17T11:00:00Z")
        code, out, err = self.run_status()
        self.assertEqual(code, 2, err)
        self.assertIn("stopped", err)

    def test_a_network_with_a_way_out_is_exit_2_and_nothing_starts(self):
        self.sandbox_up()
        self.seam.inspected = {DEFAULT: described(DEFAULT, internal=False)}
        code, out, err = self.run_status()
        self.assertEqual(code, 2, err)
        self.assertIn(DEFAULT, err)
        self.assertEqual([c for c in self.seam.calls if c.get("words") is not None], [])

    def test_a_dry_run_shows_the_networks_and_starts_nothing(self):
        self.sandbox_up()
        code, out, err = self.run_status("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(SCAN, out)
        self.assertEqual(self.seam.inspects, [])
        os.unlink(self.run_dir / "env.json")
        code, out, err = self.run_status("--dry-run")
        self.assertEqual(code, 2, err)

    def test_discovery_joins_the_same_networks(self):
        self.sandbox_up()
        ctx = cli_discover._prepare(type("A", (), {"run": RUN, "target": "cli:shopctl", "framework": None, "flow": None, "dry_run": False})(), self.root, os.environ)
        self.assertEqual(ctx.network, [SCAN, DEFAULT])
        command = cli_discover.call_command(ctx, ["--help"])
        self.assertEqual([command[i + 1] for i, w in enumerate(command) if w == "--network"], [SCAN, DEFAULT])


class ServiceTarget(unittest.TestCase):
    """A `service` target (the project's own image) with `network: sandbox`: the sandbox is asked for FIRST, so a run with no sandbox, or a stopped one, is exit 2 with the sandbox reason - not exit 4 for a missing service container."""

    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_with(drop=("binary",), service="shop", network="sandbox"), "src/app.py": "print(1)\n"})
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.seam = NetSeam()
        self.seam.ps = "abcdef123456\n"                         # the service container exists: only the sandbox state differs between the cases
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.seam).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: None).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_cmd.main(["--root", str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def run_status(self):
        return self.main("run", "--run", RUN, "--target", "cli:shopctl", "--input", "benign", "--repeat", "1", "--", "status")

    def test_the_scope_is_a_service_target_on_the_sandbox(self):
        launch = target_run.launch_of(cmdkit.need_scope(self.root), "cli:shopctl", root=self.root)
        self.assertEqual((launch.binary, launch.service, launch.network), (None, "shop", target_run.SANDBOX))

    def test_no_sandbox_is_exit_2_with_the_sandbox_reason(self):
        self.seam.ps = ""                                         # and no service container either: the sandbox is still what is named
        code, _out, err = self.run_status()
        self.assertEqual(code, 2, err)
        self.assertIn("network: sandbox", err)
        self.assertIn("is not up", err)
        self.assertNotIn("no container of the service", err)
        self.assertEqual([c for c in self.seam.calls if c.get("words") is not None], [])

    def test_a_sandbox_whose_containers_are_stopped_is_exit_2_with_the_sandbox_reason(self):
        (self.run_dir / "env.json").write_text(json.dumps(env_json(stopped_at="2026-12-17T11:00:00Z")), encoding="utf-8")
        self.seam.ps = ""                                         # `down` removed the containers
        code, _out, err = self.run_status()
        self.assertEqual(code, 2, err)
        self.assertIn("network: sandbox", err)
        self.assertIn("stopped", err)
        self.assertNotIn("no container of the service", err)
        self.assertEqual([c for c in self.seam.calls if c.get("words") is not None], [])

    def test_a_dry_run_without_the_sandbox_is_exit_2_too(self):
        code, _out, err = self.main("run", "--run", RUN, "--target", "cli:shopctl", "--input", "benign", "--repeat", "1", "--dry-run", "--", "status")
        self.assertEqual(code, 2, err)
        self.assertIn("is not up", err)

    def test_with_the_sandbox_up_the_service_target_joins_its_networks(self):
        (self.run_dir / "env.json").write_text(json.dumps(env_json()), encoding="utf-8")
        code, _out, err = self.run_status()
        self.assertEqual(code, 0, err)
        calls = [c for c in self.seam.calls if c.get("words") is not None]
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual([call["inner"][i + 1] for i, word in enumerate(call["inner"]) if word == "--network"], [SCAN, DEFAULT])


if __name__ == "__main__":
    unittest.main()
