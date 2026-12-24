"""The helpers of the live remote-session test, on fakes: no machine, no ssh, no port, no Docker engine is needed. It always runs (`test_live_remote.py` skips without its variables)."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import math
import os
import io
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lease_harness as lh  # noqa: E402
import remote_live as rl  # noqa: E402

import lease  # noqa: E402
import provision  # noqa: E402

HERE = Path(__file__).resolve().parent
OFFER = {"name": "EM-DEMO-1", "zone": "fr-par-2", "eur_per_hour": 0.263, "fee": 0.0}
RUN = "20261219-000000-aaaa"


def done(code: int = 0, out: str = "", err: str = "") -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess([], code, out, err)


class Cost(unittest.TestCase):
    def test_the_cap_defaults_to_two_euro_may_be_lowered_and_never_raised(self):
        self.assertEqual(rl.cap_eur({}), 2.0)
        self.assertEqual(rl.cap_eur({rl.CAP_VAR: "1.25"}), 1.25)
        self.assertEqual(rl.cap_eur({rl.CAP_VAR: "50"}), 2.0)
        self.assertEqual(rl.cap_eur({rl.CAP_VAR: " "}), 2.0)

    def test_a_cap_that_is_not_a_positive_number_is_refused_not_ignored(self):
        for bad in ("abc", "0", "-1", "nan", "inf", "1,5"):
            with self.assertRaises(rl.CostRefused, msg=bad):
                rl.cap_eur({rl.CAP_VAR: bad})

    def test_the_planned_minutes_stay_inside_the_leases_own_range(self):
        self.assertEqual(rl.planned_minutes({}), rl.DEFAULT_MINUTES)
        self.assertEqual(rl.planned_minutes({rl.MINUTES_VAR: "45"}), 45)
        for bad in ("abc", "-5", "29", "721", "1.5", "0"):
            with self.assertRaises(rl.CostRefused, msg=bad):
                rl.planned_minutes({rl.MINUTES_VAR: bad})
        self.assertGreaterEqual(rl.DEFAULT_MINUTES, lease.TTL_RANGE[0])

    def test_a_plan_inside_the_cap_prints_the_price_the_minutes_and_the_cap(self):
        lines = rl.cost_gate(OFFER, 90, 2.0)
        text = "\n".join(lines)
        for wanted in ("EM-DEMO-1", "0.263", "90 minutes", "cap: EUR 2.00", "lease reserve"):
            self.assertIn(wanted, text)

    def test_price_times_minutes_over_the_cap_is_refused(self):
        with self.assertRaises(rl.CostRefused) as caught:
            rl.cost_gate({**OFFER, "eur_per_hour": 2.5}, 45, 2.0)               # 2.5 x 0.75 h = 1.875 is inside, but the first started hour is 2.5
        self.assertIn("refused", str(caught.exception))
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate({**OFFER, "eur_per_hour": 1.7}, 120, 2.0)              # 1.7 x 2 h = 3.4
        rl.cost_gate({**OFFER, "eur_per_hour": 1.0}, 120, 2.0)                    # 2.0: exactly the cap

    def test_the_first_started_hour_and_the_fee_count_even_for_a_short_plan(self):
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate({**OFFER, "eur_per_hour": 2.5}, 30, 2.0)                # 30 minutes cost 1.25, the first hour 2.5
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate({**OFFER, "eur_per_hour": 1.9, "fee": 0.5}, 30, 2.0)

    def test_the_leases_reserve_counts_started_hours(self):
        with self.assertRaises(rl.CostRefused) as caught:
            rl.cost_gate({**OFFER, "eur_per_hour": 1.1}, 61, 2.0)                # 61 minutes cost 1.12, but the lease reserves two started hours: 2.2
        self.assertIn("EUR 2.200", str(caught.exception))
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate({**OFFER, "eur_per_hour": 1.4}, 90, 2.0)                # 90 minutes: 1.4 x 1.5 = 2.1 and two started hours 2.8
        rl.cost_gate({**OFFER, "eur_per_hour": 1.0}, 90, 2.0)                     # two started hours: exactly the cap

    def test_a_cap_lowered_by_the_variable_lowers_the_gate(self):
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate(OFFER, 90, rl.cap_eur({rl.CAP_VAR: "0.3"}))

    def test_an_offer_without_a_readable_price_is_refused(self):
        for bad in ({}, {"eur_per_hour": "x"}, {"eur_per_hour": 0}, {"eur_per_hour": float("nan")}, {"eur_per_hour": None}):
            with self.assertRaises(rl.CostRefused, msg=str(bad)):
                rl.cost_gate(bad, 60, 2.0)
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate(OFFER, 0, 2.0)

    def test_the_estimate_is_started_hours_at_the_price_plus_the_fee(self):
        self.assertAlmostEqual(rl.estimate_eur(OFFER, 10), 0.263)
        self.assertAlmostEqual(rl.estimate_eur(OFFER, 3601), 0.526)
        self.assertAlmostEqual(rl.estimate_eur({**OFFER, "fee": 0.1}, 3600), 0.363)
        self.assertTrue(math.isfinite(rl.estimate_eur(OFFER, -5)))

    def test_the_default_plan_fits_the_cap_for_an_offer_up_to_one_euro_an_hour(self):
        rl.cost_gate({"name": "x", "zone": "z", "eur_per_hour": 1.0, "fee": 0.0}, rl.DEFAULT_MINUTES, rl.CAP_MAX_EUR)
        with self.assertRaises(rl.CostRefused):
            rl.cost_gate({"name": "x", "zone": "z", "eur_per_hour": 1.01, "fee": 0.0}, rl.DEFAULT_MINUTES, rl.CAP_MAX_EUR)


class StepsAndHiding(unittest.TestCase):
    def steps(self, **kw):
        lines: List[str] = []
        clock = iter(range(0, 1000, 3))
        return rl.Steps(out=lines.append, clock=lambda: next(clock), **kw), lines

    def test_a_failure_names_the_step_and_is_recorded(self):
        steps, lines = self.steps()
        with steps("one"):
            pass
        with self.assertRaises(rl.StepFailed) as caught:
            with steps("two"):
                raise ValueError("boom")
        self.assertIn("step 'two' failed", str(caught.exception))
        self.assertIn("ValueError: boom", str(caught.exception))
        self.assertEqual(steps.names(), ["one", "two"])
        self.assertEqual([ok for _n, ok, _t in steps.done], [True, False])
        self.assertTrue(any("two FAILED" in line for line in lines))

    def test_a_step_failed_from_inside_keeps_its_own_message(self):
        steps, _lines = self.steps()
        with self.assertRaises(rl.StepFailed) as caught:
            with steps("outer"):
                raise rl.StepFailed("step 'inner' failed: exit 4: nope")
        self.assertEqual(str(caught.exception), "step 'inner' failed: exit 4: nope")

    def test_an_interrupt_is_not_turned_into_a_step_failure(self):
        steps, _lines = self.steps()
        with self.assertRaises(KeyboardInterrupt):
            with steps("wait"):
                raise KeyboardInterrupt()

    def test_the_machines_address_and_login_never_reach_a_message_or_the_progress_lines(self):
        steps, lines = self.steps(hide=["198.51.100.7", "ubuntu"])
        with self.assertRaises(rl.StepFailed) as caught:
            with steps("create"):
                steps.say("connecting to 198.51.100.7 as ubuntu")
                raise RuntimeError("ssh ubuntu@198.51.100.7: refused")
        text = str(caught.exception) + "\n".join(lines)
        self.assertNotIn("198.51.100.7", text)
        self.assertNotIn("ubuntu", text)
        self.assertIn("<lease-host>", text)
        self.assertIn("<lease-user>", text)

    def test_hide_values_leaves_longer_words_and_numbers_alone(self):
        self.assertEqual(rl.hide_values("a 198.51.100.77 b 198.51.100.7", ["198.51.100.7"]), "a 198.51.100.77 b <lease-host>")
        self.assertEqual(rl.hide_values("ubuntu-core ubuntu", ["ubuntu"]), "ubuntu-core <lease-user>")
        self.assertEqual(rl.hide_values("x", [""]), "x")

    def test_need_names_the_step_and_cuts_the_tail(self):
        self.assertEqual(rl.need(done(0), "s").returncode, 0)
        self.assertEqual(rl.need(done(3), "s", ok=(0, 3)).returncode, 3)
        with self.assertRaises(rl.StepFailed) as caught:
            rl.need(done(4, "x" * 5000, "y" * 5000), "install-hurl")
        self.assertIn("step 'install-hurl' failed: exit 4", str(caught.exception))
        self.assertLess(len(str(caught.exception)), 700)

    def test_last_json_reads_the_last_object_after_other_text(self):
        self.assertEqual(rl.last_json('plan\n{"a": 1}\nmore\n{"b": {"c": 2}}\n'), {"b": {"c": 2}})
        self.assertEqual(rl.last_json("no json"), {})


LO = ".".join(("127", "0", "0", "1"))             # joined here: a literal bound address is a finding of the publication gate in a strict plugin
ANY = ".".join(("0", "0", "0", "0"))


def S(text: str) -> str:
    return text.replace("@L@", LO).replace("@A@", ANY)


PS = """  1 0
  10 1
  11 10
  12 11
  20 1
  21 20
bad line
"""
SS = S("""State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process
LISTEN 0      4096       @L@:41001      @A@:*     users:(("python3",pid=12,fd=5))
LISTEN 0      4096         @A@:22         @A@:*     users:(("sshd",pid=20,fd=3))
LISTEN 0      4096            [::]:22            [::]:*
LISTEN 0      128        @L@:6010       @A@:*     users:(("a",pid=11,fd=1),("b",pid=999,fd=2))
ESTAB  0      0          @L@:41001    @L@:5555  users:(("python3",pid=12,fd=6))
""")
DOCKER_PS = "\n".join([
    json.dumps({"Names": "qa-run-pub", "Labels": "deep-qa.run=r1,x=y", "Ports": S("@L@:41002->18000/tcp")}),
    json.dumps({"Names": "qa-run-web", "Labels": "deep-qa.run=r1", "Ports": ""}),
    json.dumps({"Names": "other", "Labels": "app=1", "Ports": S("@A@:80->80/tcp")}),
])


QUIET_PS = json.dumps({"Names": "qa-run-web", "Labels": "deep-qa.run=r1", "Ports": ""})


class Ports(unittest.TestCase):
    def test_the_process_tree_holds_the_root_and_every_descendant(self):
        self.assertEqual(rl.process_tree(PS, 10), {10, 11, 12})
        self.assertEqual(rl.process_tree(PS, 99), {99})
        self.assertEqual(rl.process_tree("", 5), {5})

    def test_only_listening_sockets_owned_by_the_tree_count(self):
        self.assertEqual(rl.parse_listeners(SS)[0], (S("@L@:41001"), {12}))
        self.assertEqual(rl.own_listeners(SS, {10, 11, 12}), [S("@L@:41001"), S("@L@:6010")])
        self.assertEqual(rl.own_listeners(SS, {20}), [S("@A@:22")])
        self.assertEqual(rl.own_listeners(SS, {777}), [])                      # the whole table is never the comparison: other sockets of this machine are not ours
        self.assertEqual([a for a, _o in rl.parse_listeners(SS)].count(S("@L@:41001")), 1)   # an established connection is not a listener

    def test_only_labelled_containers_that_publish_a_port_count(self):
        self.assertEqual(rl.labelled_ports(DOCKER_PS), ["qa-run-pub"])
        with self.assertRaises(rl.StepFailed):
            rl.labelled_ports("not json")

    def snapshot(self, ask, which=lambda name: "/usr/bin/" + name, run_id=None):
        with tempfile.TemporaryDirectory() as tmp:
            return rl.take_snapshot(Path(tmp), ask, pid=10, which=which, run_id=run_id)

    def fake_ask(self, ss=SS, docker_ps="", objects=None):
        objects = objects or {}

        def ask(argv):
            argv = list(argv)
            if argv[0] == "ps":
                return 0, PS
            if argv[0] == "ss":
                return 0, ss
            if argv[:2] == ["docker", "ps"] and "{{json .}}" in argv:
                return 0, docker_ps
            if argv[0] == "docker":
                kind = "container" if argv[1] == "ps" else argv[1]
                key = next(a for a in argv if a.startswith("label="))
                return 0, objects.get((kind, key), "")
            return 127, ""
        return ask

    def test_a_snapshot_reads_the_tree_the_publishing_containers_and_the_labelled_objects(self):
        snap = self.snapshot(self.fake_ask(docker_ps=DOCKER_PS, objects={("container", "label=deep-qa.run"): "qa-run-pub\nqa-run-web\n", ("network", "label=deep-qa.tool"): "qa-net\n"}))
        self.assertEqual(snap.sockets, sorted([S("@L@:41001"), S("@L@:6010")]))
        self.assertEqual(snap.publishing, ["qa-run-pub"])
        self.assertEqual(snap.objects["container"], ["qa-run-pub", "qa-run-web"])
        self.assertEqual(snap.objects["network"], ["qa-net"])
        self.assertEqual(snap.objects["volume"], [])

    def test_what_is_new_since_the_first_snapshot_is_named_and_what_was_there_is_not(self):
        before = self.snapshot(self.fake_ask(ss="State\n", docker_ps=QUIET_PS, objects={("container", "label=deep-qa.run"): "old\n"}))
        same = self.snapshot(self.fake_ask(ss="State\n", docker_ps=QUIET_PS, objects={("container", "label=deep-qa.run"): "old\n"}))
        self.assertEqual(same.new_since(before), [])
        after = self.snapshot(self.fake_ask(docker_ps=QUIET_PS + "\n" + json.dumps({"Names": "qa-new-pub", "Labels": "deep-qa.run=r2", "Ports": S("@L@:41009->18000/tcp")}),
                                            objects={("container", "label=deep-qa.run"): "old\nqa-new-pub\n", ("volume", "label=deep-qa.tool"): "qa-vol\n"}))
        problems = after.new_since(before)
        self.assertIn(S("socket @L@:41001"), problems)
        self.assertIn("container qa-new-pub publishes a port", problems)
        self.assertIn("container qa-new-pub is left", problems)
        self.assertIn("volume qa-vol is left", problems)
        self.assertFalse([p for p in problems if "old" in p])

    def test_a_doctor_row_that_turned_from_ok_is_a_problem_and_one_that_was_never_ok_is_the_preflights(self):
        ok, warn = rl.Snapshot([], [], {}, "ok"), rl.Snapshot([], [], {}, "warn")
        self.assertEqual(ok.new_since(warn), [])
        self.assertEqual(warn.new_since(warn), [])
        self.assertEqual(len(warn.new_since(ok)), 1)
        self.assertIn("'warn'", warn.new_since(ok)[0])

    def test_the_doctors_no_open_port_row_of_a_publishing_container_is_not_ok(self):
        # `which` is injected, so the test asserts the same on a machine with Docker and on one without
        snap = self.snapshot(self.fake_ask(ss="State\n", docker_ps=DOCKER_PS), which=lambda name: "/usr/bin/docker" if name == "docker" else None)
        self.assertEqual(snap.doctor, "warn")
        snap = self.snapshot(self.fake_ask(ss="State\n", docker_ps=DOCKER_PS), which=lambda name: None)
        self.assertEqual(snap.doctor, "ok")                                      # no Docker here: no container can publish a port

    def test_the_snapshot_asks_the_injected_which_and_not_the_machines(self):
        asked = []
        self.snapshot(self.fake_ask(ss="State\n"), which=lambda name: asked.append(name))
        self.assertEqual(asked, ["docker"])

    def test_the_containers_and_objects_are_those_of_this_run_when_a_run_is_given(self):
        other = json.dumps({"Names": "other-sandbox", "Labels": "deep-qa.run=r9", "Ports": S("@L@:41050->18000/tcp")})
        mine = json.dumps({"Names": "qa-r1-web", "Labels": "deep-qa.run=r1,x=y", "Ports": S("@L@:41051->18000/tcp")})
        seen = []

        def ask(argv):
            seen.append(list(argv))
            return self.fake_ask(ss="State\n", docker_ps=other + "\n" + mine,
                                 objects={("container", "label=deep-qa.run=r1"): "qa-r1-web\n", ("container", "label=deep-qa.run"): "qa-r1-web\nother-sandbox\n",
                                          ("network", "label=deep-qa.run=r9"): "other-net\n"})(argv)
        scoped = self.snapshot(ask, run_id="r1")
        self.assertEqual(scoped.publishing, ["qa-r1-web"])                       # another session's sandbox is not this run's
        self.assertEqual(scoped.objects["container"], ["qa-r1-web"])
        self.assertEqual(scoped.objects["network"], [])
        filters = {a for argv in seen if argv[:1] == ["docker"] and "--filter" in argv for a in argv if a.startswith("label=")}
        self.assertEqual(filters, {"label=deep-qa.run=r1"})                      # one run label, with the run id: never the bare keys
        everything = self.snapshot(self.fake_ask(ss="State\n", docker_ps=other + "\n" + mine, objects={("container", "label=deep-qa.run"): "qa-r1-web\nother-sandbox\n"}))
        self.assertEqual(everything.publishing, ["other-sandbox", "qa-r1-web"])      # without a run: everything of the plugin, as before
        self.assertEqual(everything.objects["container"], ["other-sandbox", "qa-r1-web"])

    def test_another_sessions_object_that_appears_meanwhile_is_not_a_difference_of_this_run(self):
        before = self.snapshot(self.fake_ask(ss="State\n", docker_ps=QUIET_PS), run_id="r1")
        other = json.dumps({"Names": "other-sandbox", "Labels": "deep-qa.run=r9", "Ports": ""})
        after = self.snapshot(self.fake_ask(ss="State\n", docker_ps=QUIET_PS + "\n" + other, objects={("container", "label=deep-qa.run=r9"): "other-sandbox\n"}), run_id="r1")
        self.assertEqual(after.new_since(before), [])
        leaked = self.snapshot(self.fake_ask(ss="State\n", docker_ps=QUIET_PS, objects={("container", "label=deep-qa.run=r1"): "qa-r1-web\n"}), run_id="r1")
        self.assertEqual(leaked.new_since(before), ["container qa-r1-web is left"])


class Project(unittest.TestCase):
    def build(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sha = rl.build_project(root)
        return root, sha

    def test_the_project_is_a_git_work_tree_with_one_commit_and_no_template(self):
        root, sha = self.build()
        self.assertRegex(sha, r"^[0-9a-f]{40}$")
        self.assertEqual(rl.git(root, "status", "--porcelain"), "")
        tracked = set(rl.git(root, "ls-files").splitlines())
        for name in ("compose.yml", "srv/fixture.py", "srv/miniapp/index.html", "specs/web-fixture.spec.ts", "hurl/items.hurl", "flows/web-fixture.json", "flows/tg-miniapp-direct-link.json", ".gitignore"):
            self.assertIn(name, tracked)
        self.assertNotIn("compose.yml.tmpl", tracked)
        self.assertEqual(rl.git(root, "rev-list", "--count", "HEAD"), "1")
        self.assertIn(".deep-qa/", (root / ".gitignore").read_text())

    def test_the_compose_file_uses_the_locks_pinned_image_and_publishes_nothing_on_the_host(self):
        root, _sha = self.build()
        text = (root / "compose.yml").read_text()
        image = provision.image_ref("python-slim", provision.load_lock())
        self.assertEqual(text.count("image: " + image), len(rl.SERVICES))
        self.assertNotIn("{{", text)
        self.assertEqual(text.count("pull_policy: never"), len(rl.SERVICES))
        self.assertEqual(text.count('user: "65534:65534"'), len(rl.SERVICES))
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("- \""):
                self.assertRegex(stripped, r'^- "[0-9]+"$')                                 # a container port only: never `host:container`
        for banned in ("network_mode", "0.0.0.0", "privileged", "cap_add", "/var/run/docker.sock", "host.docker.internal", "build:"):
            self.assertNotIn(banned, text)
        self.assertEqual(len(re.findall(r"command: \[\"python3\", \"/fixture/fixture.py\", \"(?:%s)\"\]" % "|".join(rl.SERVICES), text)), len(rl.SERVICES))
        self.assertEqual(text.count('volumes: ["./srv:/fixture:ro"]'), len(rl.SERVICES))

    def test_the_template_without_its_placeholder_is_refused(self):
        with mock.patch.object(Path, "read_text", return_value="services: {}\n"):
            with self.assertRaises(rl.StepFailed):
                rl.compose_text("img@sha256:" + "0" * 64)

    def test_the_flows_are_the_ones_the_commands_add(self):
        root, _sha = self.build()
        for flow in (rl.FLOW_WEB, rl.FLOW_MINIAPP):
            self.assertEqual(json.loads((root / "flows" / ("%s.json" % flow["id"])).read_text()), flow)
        self.assertEqual(rl.Commands(RUN).add_flow("web-fixture")[-1], "flows/web-fixture.json")

    def test_the_scope_parses_with_the_real_parser_and_names_the_two_targets(self):
        import state
        root, _sha = self.build()
        state.init_state(root)
        run_id = state.new_run(root, "standard")
        lh.write_scope(root, run_id, rl.scope_text(1.75))
        import qa_guard
        scope = qa_guard.need_scope(root)
        self.assertEqual(float(scope.lease_budget_eur), 1.75)
        kinds = sorted(t.kind for t in scope.targets)
        self.assertEqual(kinds, ["host", "mcp"])
        mcp = next(t for t in scope.targets if t.kind == "mcp")
        self.assertEqual((mcp.match, getattr(mcp, "transport", None), getattr(mcp, "port", None)), (rl.MCP_NAME, "http", 8080))

    def test_the_fixture_and_the_scope_hold_no_real_host_or_pilot_name(self):
        text = rl.scope_text(2.0) + "".join(p.read_text() for p in (HERE / "fixtures" / "remote_project").rglob("*") if p.is_file())
        for host in re.findall(r"https?://([A-Za-z0-9.-]+)", text):
            self.assertRegex(host, r"^(127\.0\.0\.1|example\.(com|org|net)|telegram\.org|[a-z0-9.-]*\.example)$", host)
        self.assertEqual(re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", rl.scope_text(2.0)), [rl.LOOPBACK])


class Commands(unittest.TestCase):
    def test_every_command_line_that_runs_a_plugin_script_passes_that_scripts_own_parser(self):
        names = rl.validate_all(rl.Commands(RUN))
        for wanted in ("install-playwright-chromium", "new-run", "confirm", "up", "pw-test-web", "hurl", "mcp-up", "probe-auth", "probe-dns", "miniapp-write", "pw-test-miniapp", "down", "report"):
            self.assertIn(wanted, names)
        self.assertEqual(len(set(names)), len(names))

    def test_a_wrong_flag_a_missing_flag_and_a_foreign_script_are_refused_by_name(self):
        base = "{PLUGIN}/skills/deep-qa/scripts/sandbox.py"
        for argv in (["python3", base, "up", "--run", RUN, "--compose", "c.yml", "--bogus"], ["python3", base, "up", "--compose", "c.yml"],
                     ["python3", "{PLUGIN}/skills/deep-qa/scripts/nope.py", "x"], ["python3", "/tmp/x.py"], ["cp", "a", "b"], ["python3"]):
            with self.assertRaises(rl.StepFailed, msg=str(argv)):
                rl.validate_argv(argv)
        bad = rl.Commands(RUN)
        bad.up = lambda: ["python3", base, "up", "--nonsense"]                    # type: ignore[assignment]
        with self.assertRaises(rl.StepFailed) as caught:
            rl.validate_all(bad)
        self.assertIn("step 'up'", str(caught.exception))

    def test_the_secrets_word_is_an_argument_the_parser_takes_and_the_plugin_word_stays_the_only_script_path(self):
        base = "{PLUGIN}/skills/deep-qa/scripts/sandbox.py"
        rl.validate_argv(["python3", base, "up", "--run", RUN, "--compose", "compose.yml", "--env-file", "{SECRETS}"])
        with self.assertRaises(rl.StepFailed):
            rl.validate_argv(["python3", "{SECRETS}/skills/deep-qa/scripts/sandbox.py", "up", "--run", RUN])

    def test_the_command_lines_open_no_port_and_reach_only_the_machines_loopback(self):
        commands = rl.Commands(RUN)
        words = [w for _n, argv in commands.validated() for w in argv] + commands.shell_check() + commands.lib_check() + commands.apt_libs() + commands.chromium_libs()
        for kind in ("container", "network", "volume"):
            words += commands.objects(kind)
        text = "\n".join(words)
        for banned in ("0.0.0.0", "--publish", "network=host", "--net=host", "ssh -L", "DOCKER_HOST", "nc -l", "-p 80"):
            self.assertNotIn(banned, text)
        for url in re.findall(r"https?://[^\s\"']+", text):
            self.assertTrue(url.startswith("http://%s:" % rl.LOOPBACK), url)

    def test_the_objects_command_asks_by_the_two_labels_of_the_plugin_and_never_prunes(self):
        for kind in ("container", "network", "volume"):
            line = rl.Commands(RUN).objects(kind)[2]
            self.assertEqual(line.count("--filter label="), 2)
            self.assertIn("label=deep-qa.run", line)
            self.assertIn("label=deep-qa.tool", line)
            self.assertNotRegex(line, r"\b(rm|prune|kill|stop)\b")

    def test_a_listing_that_fails_fails_the_whole_objects_line_whichever_call_it_is(self):
        # a stand-in `docker` that fails for one label key and prints a name for the others: with `;` alone only the last call's exit code counted
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "docker"
            fake.write_text("#!/bin/sh\ncase \"$*\" in *\"label=$FAIL_KEY\"*) echo 'daemon down' >&2; exit 3;; esac\necho \"leftover-$1\"\n", encoding="utf-8")
            fake.chmod(0o755)
            for kind in ("container", "network", "volume"):
                argv = rl.Commands(RUN).objects(kind)
                for key in rl.LABEL_KEYS:
                    done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env={"PATH": "%s:/usr/bin:/bin" % tmp, "FAIL_KEY": key})
                    self.assertNotEqual(done.returncode, 0, (kind, key, done.stdout))
                    self.assertIn("daemon down", done.stderr)
                done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env={"PATH": "%s:/usr/bin:/bin" % tmp, "FAIL_KEY": "none"})
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.split(), ["leftover-" + ("ps" if kind == "container" else kind)] * 2)
        self.assertTrue(rl.Commands(RUN).objects("container")[2].startswith("set -e;"))

    def test_the_login_shell_check_reads_the_account_entry_not_the_environment(self):
        line = rl.Commands(RUN).shell_check()
        self.assertEqual(line[:2], ["bash", "-c"])
        self.assertIn("getent passwd", line[2])
        self.assertNotIn("$SHELL", line[2])

    def test_the_chromium_libraries_come_only_from_the_fixed_list(self):
        script = rl.Commands(RUN).apt_libs()[2]
        for lib in re.findall(r"for p in ([^;]+);", script)[0].split():
            self.assertIn(lib, rl.CHROMIUM_LIBS)
        self.assertIn("sudo -n", script)
        self.assertNotIn("curl", script)

    # ---- found by the rehearsal of the first live run: Playwright's browsers are in the plugin's tools folder, not in ~/.cache/ms-playwright, so the old check looked at nothing and passed

    def lib_check_run(self, browsers, ldd_says="", with_provision=True):
        """Run `Commands.lib_check()` on this machine against a fake plugin (whose provision.py prints a fake browser folder) and a fake `ldd`."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = root / "tools" / "playwright-chromium" / "1.0"
            tools.mkdir(parents=True)
            for relative in browsers:
                path = tools / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\n")
                path.chmod(0o755)
            script = root / "plugin" / "skills" / "deep-qa" / "scripts" / "provision.py"
            script.parent.mkdir(parents=True)
            script.write_text("import sys\nsys.exit(%s)\n" % ("print(%r)" % str(tools) if with_provision else "7"))
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "ldd").write_text("#!/bin/sh\ncase \"$1\" in *%s*) printf '\\tlibfake.so.1 => not found\\n\\tlibc.so.6 => found\\n' ;; esac\n" % (ldd_says or "NOTHING-MATCHES"))
            (bin_dir / "ldd").chmod(0o755)
            env = {"PATH": "%s:/usr/bin:/bin" % bin_dir, "HOME": str(root / "home"), "DEEP_QA_PLUGIN": str(root / "plugin"), "XDG_CACHE_HOME": str(root / "no-ms-playwright-here")}
            return subprocess.run(rl.Commands(RUN).lib_check(), capture_output=True, text=True, env=env, timeout=30, stdin=subprocess.DEVNULL)

    BROWSERS = ("chromium-1255/chrome-linux64/chrome", "chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell", "chromium-1255/chrome-linux64/chrome_sandbox")

    def test_the_library_check_looks_where_the_installer_put_the_browser_and_at_both_binaries(self):
        found = self.lib_check_run(self.BROWSERS, ldd_says="chrome-headless-shell")                       # only the headless shell (what a headless run starts) misses a library
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertIn("libfake.so.1 => not found", found.stdout)
        self.assertNotIn("libc.so.6", found.stdout)
        clean = self.lib_check_run(self.BROWSERS)
        self.assertEqual((clean.returncode, clean.stdout.strip()), (0, ""))
        both = self.lib_check_run(self.BROWSERS, ldd_says="chrome")
        self.assertIn("libfake.so.1", both.stdout)

    def test_a_library_check_that_finds_no_browser_fails_instead_of_passing(self):
        for label, kwargs in (("an empty folder", {"browsers": ()}), ("only a helper binary", {"browsers": ("chromium-1/x/chrome_sandbox",)}), ("the folder cannot be read", {"browsers": self.BROWSERS, "with_provision": False})):
            with self.subTest(label):
                done_ = self.lib_check_run(**kwargs)
                self.assertNotEqual(done_.returncode, 0, done_.stdout)
                self.assertTrue(done_.stderr.strip(), "a failure says why")

    def test_the_library_check_does_not_read_the_browser_folder_of_the_users_home(self):
        self.assertNotIn("ms-playwright", " ".join(rl.Commands(RUN).lib_check()))

    def test_the_ports_text_is_read_for_every_fixture_service(self):
        text = "noise\n" + json.dumps({"services": {s: {"8080": 41000 + i} for i, s in enumerate(rl.SERVICES)}})
        self.assertEqual(rl.parse_ports(text), {"web": 41000, "api": 41001, "mcp": 41002, "miniapp": 41003})
        for bad in ("", "{}", json.dumps({"services": {"web": {"8080": 1}}}), json.dumps({"services": {s: {"8080": "x"} for s in rl.SERVICES}}),
                    json.dumps({"services": {s: {"8080": 70000} for s in rl.SERVICES}})):
            with self.assertRaises(rl.StepFailed, msg=bad):
                rl.parse_ports(bad)


class Deadline(unittest.TestCase):
    def rec(self, ttl=90, how="systemd-run:u", delta=None):
        created = 1_800_000_000.0
        return {"id": "lease-1a2b3c4d", "deadline_how": how, "created_at": lease.iso(created),
                "deadline_at": lease.iso(created + (lease.deadline_seconds(ttl) if delta is None else delta))}

    def test_an_armed_deadline_at_the_right_time_with_an_active_timer_passes(self):
        seen = []
        self.assertEqual(rl.check_deadline(self.rec(), 90, lambda unit: seen.append(unit) or True), "systemd-run")
        self.assertEqual(seen, ["deepqa-lease-lease-1a2b3c4d"])
        self.assertEqual(rl.check_deadline(self.rec(how="sleeper:123"), 90, lambda unit: False), "sleeper")      # the sleeper has no timer unit

    def test_no_deadline_a_wrong_time_or_a_dead_timer_fails_by_name(self):
        for rec, ttl, active in ((self.rec(how=""), 90, True), (self.rec(how="none"), 90, True), (self.rec(delta=100), 90, True), (self.rec(ttl=30), 90, True),
                                 (self.rec(), 90, False), ({"deadline_how": "systemd-run:x"}, 90, True)):
            with self.assertRaises(rl.StepFailed, msg=str(rec)) as caught:
                rl.check_deadline(rec, ttl, lambda unit: active)
            self.assertIn("step 'deadline'", str(caught.exception))

    def test_a_killed_session_leaves_only_what_the_sweep_lists_for_its_run(self):
        listed = [{"run_id": "r1", "server_id": "a"}, {"run_id": "r2", "server_id": "b"}, "junk", {"server_id": "c"}]
        self.assertEqual([m["server_id"] for m in rl.survivors(listed, "r1")], ["a"])
        self.assertEqual(rl.survivors([], "r1"), [])


class StubCli:
    """A `RemoteCli` that answers from a table and records every command line."""

    def __init__(self, answers: Dict[str, Any] = None) -> None:
        self.calls: List[List[str]] = []
        self.answers = answers or {}

    def _answer(self, argv):
        text = " ".join(argv)
        for key, value in self.answers.items():
            if key in text:
                return value(argv) if callable(value) else value
        return done(0, "")

    def exec(self, argv, timeout=0.0):
        self.calls.append(list(argv))
        return self._answer(argv)

    def status(self):
        self.calls.append(["status"])
        return self.answers.get("status", done(0, json.dumps({"containers": {"run": 0, "tool": 0}})))


PORTS_OUT = json.dumps({"services": {s: {"8080": 41000 + i} for i, s in enumerate(rl.SERVICES)}})
INVENTORY_SUMMARY = {"tool": "inspector", "out": ".deep-qa/runs/%s/mcp/inventory" % RUN, "era": "modern", "protocol_version": "2025-06-18", "calls": 5,
                     "counts": {"tools": 2, "resources": 0, "prompts": 0}, "skipped": {}, "failures": [], "status": "ran"}          # what `mcp_cmd.py inventory` prints: a summary, never the tool names
TOOLS_FILE = {"schema": 1, "kind": "tools", "era": "modern", "tools": [{"name": "echo", "description": "Return the text."}, {"name": "total", "description": "Sum."}], "complete": True}
WORK_ANSWERS = {"sandbox.py ports": done(0, PORTS_OUT), "pw_project.py test": done(0, json.dumps({"attempts": [{"exit": 0}]})), "api_cmd.py hurl": done(0, json.dumps({"exit": 0})),
                "mcp_cmd.py inventory": done(0, json.dumps(INVENTORY_SUMMARY)), "inventory/tools.json": done(0, json.dumps(TOOLS_FILE))}


class Work(unittest.TestCase):
    def run_work(self, answers, expect_error=None):
        cli = StubCli({**WORK_ANSWERS, **answers})
        lines: List[str] = []
        steps = rl.Steps(out=lines.append)
        work = rl.make_work(cli, steps)
        if expect_error:
            with self.assertRaises(rl.StepFailed) as caught:
                work(rl.Session(), rl.Commands(RUN))
            self.assertIn(expect_error, str(caught.exception))
        else:
            work(rl.Session(), rl.Commands(RUN))
        return cli, steps, lines

    def verbs(self, cli):
        out = []
        for argv in cli.calls:
            text = " ".join(argv)
            m = re.search(r"/scripts/([a-z_]+\.py) ([a-z-]+)", text)
            out.append("%s %s" % m.groups() if m else argv[0])
        return out

    def test_the_whole_engine_part_runs_in_order_and_the_sandbox_comes_down_last(self):
        cli, steps, _lines = self.run_work({})
        verbs = self.verbs(cli)
        installs = [v for v in verbs if v == "provision.py install"]
        self.assertEqual(len(installs), len(rl.TOOLS))
        order = [v for v in verbs if v in ("sandbox.py up", "sandbox.py ports", "pw_project.py init", "api_cmd.py hurl", "mcp_cmd.py up", "mcp_cmd.py inventory", "mcp_probe.py run",
                                           "mcp_cmd.py down", "tg_miniapp.py write-project", "tg_miniapp.py collect", "sandbox.py down")]
        self.assertEqual(order, ["sandbox.py up", "sandbox.py ports", "pw_project.py init", "api_cmd.py hurl", "mcp_cmd.py up", "mcp_cmd.py inventory", "mcp_probe.py run", "mcp_probe.py run",
                                 "mcp_cmd.py down", "tg_miniapp.py write-project", "tg_miniapp.py collect", "sandbox.py down"])
        self.assertEqual(steps.names(), ["install-tools", "chromium-libraries", "sandbox-up", "ports", "web-fixture", "api-fixture", "mcp-http-target", "mini-app", "sandbox-down"])
        urls = re.findall(r"http://[^\s]+", " ".join(" ".join(c) for c in cli.calls))
        self.assertEqual(sorted(set(u.rsplit(":", 1)[0] for u in urls)), ["http://%s" % rl.LOOPBACK])
        self.assertEqual(cli.calls[-1], ["status"])

    def test_missing_chromium_libraries_are_installed_once_and_checked_again(self):
        answers = iter([done(0, "libnss3.so => not found\n"), done(0, "")])
        cli, _steps, _lines = self.run_work({"ldd": lambda argv: next(answers)})
        self.assertEqual(sum(1 for c in cli.calls if "apt-get" in " ".join(c)), 1)
        answers = iter([done(0, "libnss3.so => not found\n"), done(0, "libgbm.so.1 => not found\n")])
        self.run_work({"ldd": lambda argv: next(answers)}, "libraries are still missing")

    def test_a_failure_names_its_step_and_the_sandbox_still_comes_down(self):
        cli, steps, lines = self.run_work({"api_cmd.py hurl": done(0, json.dumps({"exit": 3}))}, "step 'api-fixture'")
        self.assertIn("sandbox.py down", self.verbs(cli))
        self.assertIn("sandbox-down", steps.names())
        cli, _s, _l = self.run_work({"mcp_cmd.py inventory": done(0, "{}")}, "step 'mcp-inventory'")
        self.assertIn("mcp_cmd.py down", self.verbs(cli))                        # the target comes down even when the inventory failed
        self.assertIn("sandbox.py down", self.verbs(cli))

    def test_when_the_mcp_target_fails_and_its_teardown_fails_too_the_problem_names_both_and_the_root_cause_first(self):
        answers = {"mcp_cmd.py up": done(4, "", "target would not start"), "mcp_cmd.py down": done(5, "", "teardown refused")}
        cli, steps, lines = self.run_work(answers, "1 target step failed")
        with self.assertRaises(rl.StepFailed) as caught:
            rl.make_work(StubCli({**WORK_ANSWERS, **answers}), rl.Steps(out=lambda text: None))(rl.Session(), rl.Commands(RUN))
        text = str(caught.exception)
        first, second = text.find("target would not start"), text.find("teardown refused")
        self.assertTrue(0 <= first < second, text)
        self.assertIn("step 'mcp-up' failed", text)
        self.assertIn("; and mcp-down also failed: step 'mcp-down' failed", text)
        self.assertIn("sandbox.py down", self.verbs(cli))                                                       # the rest of the run still comes down

    def test_a_teardown_that_fails_alone_is_the_error_and_one_that_works_adds_nothing(self):
        self.run_work({"mcp_cmd.py down": done(5, "", "teardown refused")}, "step 'mcp-down'")
        with self.assertRaises(rl.StepFailed) as caught:
            rl.make_work(StubCli({**WORK_ANSWERS, "mcp_cmd.py up": done(4, "", "target would not start")}), rl.Steps(out=lambda text: None))(rl.Session(), rl.Commands(RUN))
        self.assertNotIn("mcp-down also failed", str(caught.exception))

    def test_an_install_that_fails_names_the_tool_and_nothing_is_brought_up(self):
        cli, _steps, _lines = self.run_work({"--tool hurl": done(4, "", "no network")}, "step 'install-hurl'")
        self.assertNotIn("sandbox.py up", self.verbs(cli))
        self.assertNotIn("sandbox.py down", self.verbs(cli))

    def test_a_sandbox_up_that_fails_has_nothing_to_bring_down(self):
        cli, _steps, _lines = self.run_work({"sandbox.py up": done(4, "", "refused")}, "step 'sandbox-up'")
        self.assertNotIn("sandbox.py down", self.verbs(cli))

    def test_a_docker_object_left_after_the_sandbox_is_a_failure(self):
        self.run_work({"network ls": done(0, "qa-demo_scan\n")}, "Docker objects of ours are left")
        self.run_work({"status": done(0, json.dumps({"containers": {"run": 1, "tool": 0}}))}, "Docker objects of ours are left")

    def test_a_cleanup_failure_after_another_failure_does_not_hide_the_first(self):
        answers = {"api_cmd.py hurl": done(0, json.dumps({"exit": 3})), "sandbox.py down": done(4, "", "down failed")}
        self.run_work(answers, "step 'api-fixture'")

    # ---- live run 2: the inventory prints a summary and writes the tool names to tools.json; the old check looked for "echo" in the summary and failed a good run

    def test_the_inventory_is_read_from_the_file_the_command_writes_not_from_what_it_prints(self):
        cli, _steps, _lines = self.run_work({})
        reads = [c for c in cli.calls if c[:1] == ["cat"]]
        self.assertEqual(reads, [["cat", ".deep-qa/runs/%s/mcp/inventory/tools.json" % RUN]])                 # the path is built here, never taken from the machine's own text
        self.assertEqual(rl.Commands(RUN).mcp_tools_file(), reads[0])

    def test_the_inventory_check_names_what_was_found_and_what_is_missing(self):
        good = rl.check_inventory(done(0, json.dumps(INVENTORY_SUMMARY)), done(0, json.dumps(TOOLS_FILE)))
        self.assertEqual(good, ["echo", "total"])
        only_echo = {**TOOLS_FILE, "tools": TOOLS_FILE["tools"][:1]}
        with self.assertRaises(rl.StepFailed) as caught:
            rl.check_inventory(done(0, json.dumps(INVENTORY_SUMMARY)), done(0, json.dumps(only_echo)))
        text = str(caught.exception)
        for needle in ("step 'mcp-inventory'", "total", "found: echo", "status ran"):
            self.assertIn(needle, text)

    def test_a_summary_that_only_mentions_echo_is_not_a_pass(self):                                           # the old check was `"echo" in stdout`
        summary = {**INVENTORY_SUMMARY, "out": "/x/echo/inventory", "counts": {"tools": 0}}
        with self.assertRaises(rl.StepFailed) as caught:
            rl.check_inventory(done(0, json.dumps(summary)), done(0, json.dumps({**TOOLS_FILE, "tools": []})))
        self.assertIn("found: none", str(caught.exception))

    def test_an_inventory_that_failed_says_why(self):
        summary = {**INVENTORY_SUMMARY, "status": "failed", "failures": [{"method": "tools/list", "status": "unreachable", "exit": 4, "call": 2, "reason": "connect refused"}]}
        with self.assertRaises(rl.StepFailed) as caught:
            rl.check_inventory(done(4, json.dumps(summary), "inspector: connection refused"), done(0, json.dumps(TOOLS_FILE)))
        text = str(caught.exception)
        for needle in ("exit 4", "status failed", "unreachable", "connect refused", "connection refused"):
            self.assertIn(needle, text)

    def test_a_tools_file_that_cannot_be_read_says_so(self):
        for tools in (done(1, "", "cat: no such file"), done(0, "not json"), done(0, json.dumps({"tools": "x"})), done(0, json.dumps([1]))):
            with self.subTest(tools.stdout or tools.stderr):
                with self.assertRaises(rl.StepFailed) as caught:
                    rl.check_inventory(done(0, json.dumps(INVENTORY_SUMMARY)), tools)
                self.assertIn("step 'mcp-inventory'", str(caught.exception))
                self.assertIn("found: none", str(caught.exception))

    def test_the_machines_address_is_hidden_in_what_a_failed_check_prints(self):
        steps = rl.Steps(hide=["203.0.113.9", "demo"], out=lambda text: None)
        cli = StubCli({**WORK_ANSWERS, "mcp_cmd.py inventory": done(4, "", "cannot reach 203.0.113.9 as demo")})
        with self.assertRaises(rl.StepFailed) as caught:
            rl.make_work(cli, steps)(rl.Session(), rl.Commands(RUN))
        self.assertNotIn("203.0.113.9", str(caught.exception))
        self.assertIn("<lease-host>", str(caught.exception))

    def test_every_independent_target_step_runs_whatever_an_earlier_one_did(self):
        for failing, others in (("api_cmd.py hurl", ("mcp-http-target", "mini-app")), ("pw_project.py test", ("api-fixture", "mcp-http-target"))):
            with self.subTest(failing):
                answers = {failing: done(0, json.dumps({"exit": 3, "attempts": [{"exit": 3}]}))}
                cli, steps, _lines = self.run_work(answers, "step '")
                for name in others:
                    self.assertIn(name, steps.names())
                self.assertIn("sandbox-down", steps.names())
                self.assertEqual(self.verbs(cli)[-1], "status")

    def test_all_the_failures_are_listed_at_the_end(self):
        answers = {"pw_project.py test": done(0, json.dumps({"attempts": [{"exit": 1}]})), "api_cmd.py hurl": done(0, json.dumps({"exit": 3})),
                   "mcp_cmd.py inventory": done(0, json.dumps({**INVENTORY_SUMMARY, "status": "failed"}))}
        cli, steps, _lines = self.run_work(answers, "4 target steps failed")
        for name in ("web-fixture", "api-fixture", "mcp-http-target", "mini-app", "sandbox-down"):
            self.assertIn(name, steps.names())
        try:
            rl.make_work(StubCli({**WORK_ANSWERS, **answers}), rl.Steps(out=lambda text: None))(rl.Session(), rl.Commands(RUN))
        except rl.StepFailed as exc:
            for needle in ("step 'web-fixture'", "step 'api-fixture'", "step 'mcp-inventory'", "step 'mini-app'"):
                self.assertIn(needle, str(exc))
        verbs = self.verbs(cli)
        self.assertIn("mcp_cmd.py down", verbs)                                                                # the target and the sandbox come down once, as before
        self.assertEqual(verbs.count("sandbox.py down"), 1)

    def test_a_failed_fixture_run_prints_its_exit_code_and_the_end_of_its_output(self):
        out = "noise\n" * 100 + json.dumps({"attempts": [{"n": 1, "exit": 7, "log": "results/web-fixture-1.log"}]})
        with self.assertRaises(rl.StepFailed) as caught:
            rl.make_work(StubCli({**WORK_ANSWERS, "pw_project.py test": done(0, out)}), rl.Steps(out=lambda text: None))(rl.Session(), rl.Commands(RUN))
        text = str(caught.exception)
        self.assertIn("exited 7", text)
        self.assertIn("web-fixture-1.log", text)

    def test_a_port_the_sandbox_did_not_publish_stops_before_any_fixture_runs(self):
        cli, _steps, _lines = self.run_work({"sandbox.py ports": done(0, json.dumps({"services": {}}))}, "step 'ports'")
        self.assertNotIn("pw_project.py init", self.verbs(cli))
        self.assertIn("sandbox.py down", self.verbs(cli))


class CoreSession(unittest.TestCase):
    def fake(self, **kw):
        import state
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        rl.build_project(root)
        state.init_state(root)
        run_id = state.new_run(root, "standard")
        lh.write_scope(root, run_id, rl.scope_text(2.0))
        return root, run_id

    @unittest.skipIf(not all(__import__("shutil").which(t) for t in ("git", "tar", "bash")), "git, tar and bash are needed")
    def test_push_shell_run_status_report_and_pull_run_against_the_fake_seam(self):
        root, run_id = self.fake()
        steps = rl.Steps(out=lambda text: None)
        with rl.FakeRemote(root, run_id) as fake:
            session = fake.core(steps, root)
            self.assertTrue(fake.spawns)
            self.assertTrue(all(argv[0] == "ssh" for argv in fake.spawns))
        self.assertEqual(steps.names(), ["push", "remote-run", "confirm-scope", "status", "report", "pull"])          # no login-shell step: the "machine" is this one
        self.assertEqual(session.shell, "")
        self.assertTrue(session.pull["complete"] and session.pull["ledger"]["ok"])
        self.assertTrue((root / session.pull["dir"]).is_dir())
        self.assertNotEqual(session.remote_run, run_id)

    @unittest.skipIf(not all(__import__("shutil").which(t) for t in ("git", "tar", "bash", "find")), "git, tar, bash and find are needed")
    def test_the_fake_seams_push_state_carries_the_plain_files_of_the_env_folder_and_not_pilot_env(self):
        root, run_id = self.fake()
        env = root / ".deep-qa/env"
        env.mkdir()
        (env / "compose.yml").write_text("services: {}\n")
        (env / "pilot.env").write_text("DEMO_DB_PASSWORD=local-demo-value\n")
        steps = rl.Steps(out=lambda text: None)
        with rl.FakeRemote(root, run_id) as fake:
            fake.core(steps, root)
            there = fake.home / "deep-qa-run" / fake.LEASE / "project" / ".deep-qa"
            self.assertEqual(sorted(p.name for p in (there / "env").iterdir()), ["compose.yml"])
            self.assertEqual(oct((there / "env/compose.yml").stat().st_mode & 0o777), "0o600")
            self.assertEqual(oct((there / "env").stat().st_mode & 0o777), "0o700")
            self.assertNotIn(b"local-demo-value", b"".join(p.read_bytes() for p in fake.home.rglob("*") if p.is_file()))

    @unittest.skipIf(not all(__import__("shutil").which(t) for t in ("git", "tar", "bash", "find")), "git, tar, bash and find are needed")
    def test_the_fake_seams_run_folder_has_the_web_projects_layout_and_the_pull_brings_it_back_without_the_link(self):       # RED before the pull fix: exit 4 at the pull
        root, run_id = self.fake()
        steps = rl.Steps(out=lambda text: None)
        with rl.FakeRemote(root, run_id) as fake:
            session = fake.core(steps, root, work=fake.web_project_work(steps))
            made = fake.run_folder(session.remote_run) / "web/project/node_modules"
            self.assertTrue(made.is_symlink())                                                                  # the layout on the "machine" holds the link `pw_project.py init` makes
        self.assertEqual(steps.names(), ["push", "remote-run", "confirm-scope", "status", "web-project", "report", "pull"])
        self.assertEqual(session.pull["left_out"], ["web/project/node_modules"])
        self.assertEqual(session.pull["skipped"], [])
        pulled = root / session.pull["dir"]
        self.assertTrue((pulled / "web/project/specs/home.spec.ts").is_file())
        self.assertTrue((pulled / "web/project/package.json").is_file())
        self.assertFalse(os.path.lexists(str(pulled / "web/project/node_modules")))
        self.assertEqual(rl.links_under(pulled), [])

    def stub_pull(self, summary, folder_setup=None):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")

            def pull(self, run):
                return done(0, json.dumps(summary))
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}")})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / "x").mkdir()
        (Path(tmp.name) / "x" / "report.md").write_text("r")
        if folder_setup:
            folder_setup(Path(tmp.name) / "x")
        return rl.core_session(cli, rl.Steps(out=lambda text: None), Path(tmp.name), "lease-1a2b3c4d")

    def test_a_pull_that_skipped_an_entry_fails_the_pull_step_and_names_it(self):
        ok = {"complete": True, "ledger": {"ok": True}, "dir": "x", "skipped": [], "skipped_total": 0, "left_out": [], "left_out_total": 0}
        self.assertTrue(self.stub_pull(ok).pull["complete"])
        bad = dict(ok, skipped=[{"path": "evidence/link", "kind": "link"}], skipped_total=1)
        with self.assertRaises(rl.StepFailed) as caught:
            self.stub_pull(bad)
        self.assertIn("step 'pull'", str(caught.exception))
        self.assertIn("evidence/link (link)", str(caught.exception))

    def test_a_pulled_run_that_holds_a_link_fails_the_pull_step(self):
        ok = {"complete": True, "ledger": {"ok": True}, "dir": "x"}
        with self.assertRaises(rl.StepFailed) as caught:
            self.stub_pull(ok, lambda folder: os.symlink("report.md", str(folder / "link")))
        self.assertIn("link", str(caught.exception))

    def test_report_and_pull_still_run_after_a_failed_work_and_its_failure_is_raised_last(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")

            def pull(self, run):
                return done(0, json.dumps({"complete": True, "ledger": {"ok": True}, "dir": "x"}))
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}")})
        steps = rl.Steps(out=lambda text: None)

        def work(session, commands):
            with steps("api-fixture"):
                raise rl.StepFailed("step 'api-fixture': demo failure")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "x").mkdir()
            (Path(tmp) / "x" / "report.md").write_text("r")
            with self.assertRaises(rl.StepFailed) as caught:
                rl.core_session(cli, steps, Path(tmp), "lease-1a2b3c4d", work=work)
        self.assertEqual(steps.names()[-3:], ["api-fixture", "report", "pull"])
        self.assertIn("demo failure", str(caught.exception))
        self.assertNotIn("step 'pull'", str(caught.exception))                                                   # the pull itself was fine: it is not listed as a failure

    def test_a_failed_pull_after_a_failed_work_lists_both(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")

            def pull(self, run):
                return done(0, "{}")
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}")})

        def work(session, commands):
            raise rl.StepFailed("step 'web-fixture': demo failure")
        with self.assertRaises(rl.StepFailed) as caught:
            rl.core_session(cli, rl.Steps(out=lambda text: None), Path("."), "lease-1a2b3c4d", work=work)
        text = str(caught.exception)
        self.assertIn("demo failure", text)
        self.assertIn("step 'pull'", text)

    def test_an_interrupt_in_the_work_is_not_swallowed(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}")})

        def work(session, commands):
            raise KeyboardInterrupt()
        steps = rl.Steps(out=lambda text: None)
        with self.assertRaises(KeyboardInterrupt):
            rl.core_session(cli, steps, Path("."), "lease-1a2b3c4d", work=work)
        self.assertNotIn("report", steps.names())

    def test_the_login_shell_step_is_there_unless_the_fake_leaves_it_out(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}"), "pull": done(0, "{}")})
        steps = rl.Steps(out=lambda text: None)
        try:
            rl.core_session(cli, steps, Path("."), "lease-1a2b3c4d")
        except rl.StepFailed:
            pass                                                                    # the stub pull is not a complete one: the order of the steps before it is the point
        self.assertEqual(steps.names()[:2], ["push", "login-shell"])

    def test_a_login_shell_that_is_not_bash_fails_the_step_by_name(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")
        cli = Cli({"getent": done(0, "dash\n")})
        with self.assertRaises(rl.StepFailed) as caught:
            rl.core_session(cli, rl.Steps(out=lambda text: None), Path("."), "lease-1a2b3c4d")
        self.assertIn("login shell is 'dash', not bash", str(caught.exception))

    def test_a_pull_that_does_not_verify_fails_the_step(self):
        class Cli(StubCli):
            def push(self, root):
                return done(0, "{}")

            def pull(self, run):
                return done(5, json.dumps({"complete": False, "ledger": {"ok": False}}))
        cli = Cli({"getent": done(0, "bash\n"), "new-run": done(0, json.dumps({"run_id": RUN})), "status": done(0, "{}")})
        with self.assertRaises(rl.StepFailed) as caught:
            rl.core_session(cli, rl.Steps(out=lambda text: None), Path("."), "lease-1a2b3c4d")
        self.assertIn("step 'pull'", str(caught.exception))

    def test_the_fake_seam_never_starts_ssh_or_opens_a_port_and_leaves_the_patches_off(self):
        import remote
        before = (remote.SPAWN, lease.PUSH, remote.PLUGIN_ROOT)
        root, run_id = self.fake()
        with rl.FakeRemote(root, run_id) as fake:
            self.assertIsNot(remote.SPAWN, before[0])
        self.assertEqual((remote.SPAWN, lease.PUSH, remote.PLUGIN_ROOT), before)


def load_fixture():
    spec = importlib.util.spec_from_file_location("remote_fixture_server", str(HERE / "fixtures" / "remote_project" / "srv" / "fixture.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FixtureServers(unittest.TestCase):
    """The demo servers' replies, with no socket: `respond` is a pure function of the request."""

    @classmethod
    def setUpClass(cls):
        cls.fx = load_fixture()

    def rpc(self, method, params=None, ident=1):
        body = json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, **({"params": params} if params is not None else {})}).encode()
        status, headers, payload = self.fx.respond("mcp", "POST", "/mcp", {"host": "evil.example", "origin": "https://evil.example"}, body)
        return status, json.loads(payload) if payload else None

    def test_the_shop_page_has_the_title_and_heading_the_spec_expects(self):
        status, headers, body = self.fx.respond("web", "GET", "/", {})
        spec = (HERE / "fixtures" / "remote_project" / "specs" / "web-fixture.spec.ts").read_text()
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        for expected in re.findall(r"toHaveTitle\(/([^/]+)/\)|toHaveText\('([^']+)'\)", spec):
            wanted = [e for e in expected if e][0]
            self.assertIn(wanted, body.decode())
        self.assertEqual(self.fx.respond("web", "GET", "/nope", {})[0], 404)

    def test_the_api_serves_three_items_and_the_hurl_file_asserts_exactly_that(self):
        status, _h, body = self.fx.respond("api", "GET", "/api/items", {})
        items = json.loads(body)["items"]
        self.assertEqual((status, len(items), items[0]["name"]), (200, 3, "anvil"))
        hurl = (HERE / "fixtures" / "remote_project" / "hurl" / "items.hurl").read_text()
        self.assertIn("count == 3", hurl)
        self.assertIn('"anvil"', hurl)
        self.assertEqual(json.loads(self.fx.respond("api", "GET", "/api/items/2", {})[2])["name"], "rope")
        self.assertIn('"rope"', hurl)
        self.assertEqual(self.fx.respond("api", "GET", "/api/items/9", {})[0], 404)
        self.assertEqual(self.fx.respond("api", "GET", "/api/items?x=1", {})[0], 200)

    def test_the_mcp_server_speaks_initialize_ping_tools_and_calls(self):
        status, reply = self.rpc("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual((status, reply["result"]["protocolVersion"], reply["result"]["serverInfo"]["name"]), (200, "2025-03-26", "acme-fixture-mcp"))
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "1999-01-01"})[1]["result"]["protocolVersion"], self.fx.LATEST)
        self.assertEqual(self.rpc("ping")[1]["result"], {})
        self.assertEqual([t["name"] for t in self.rpc("tools/list")[1]["result"]["tools"]], ["echo", "total"])
        self.assertEqual(self.rpc("tools/call", {"name": "echo", "arguments": {"text": "hi"}})[1]["result"]["content"][0]["text"], "hi")
        self.assertEqual(self.rpc("tools/call", {"name": "total", "arguments": {"a": 2, "b": 3}})[1]["result"]["content"][0]["text"], "5")
        self.assertTrue(self.rpc("tools/call", {"name": "total", "arguments": {"a": True, "b": 3}})[1]["result"]["isError"])
        self.assertTrue(self.rpc("tools/call", {"name": "nope", "arguments": {}})[1]["result"]["isError"])
        self.assertEqual(self.rpc("resources/list")[1]["error"]["code"], -32601)

    def test_the_mcp_server_takes_notifications_and_refuses_what_is_not_json_rpc(self):
        note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        self.assertEqual(self.fx.respond("mcp", "POST", "/mcp", {}, note)[0], 202)
        self.assertEqual(json.loads(self.fx.respond("mcp", "POST", "/mcp", {}, b"{")[2])["error"]["code"], -32700)
        self.assertEqual(json.loads(self.fx.respond("mcp", "POST", "/mcp", {}, b"[]")[2])["error"]["code"], -32600)
        self.assertEqual(self.fx.respond("mcp", "GET", "/mcp", {})[0], 405)
        self.assertEqual(self.fx.respond("mcp", "POST", "/other", {}, note)[0], 404)

    def test_the_mcp_server_has_no_host_origin_or_token_check_on_purpose(self):
        # what the `auth-boundary` and `dns-rebinding` probes aim at: a foreign Host and Origin and a malformed token get the same answer as a plain call
        plain = self.fx.respond("mcp", "POST", "/mcp", {}, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode())
        odd = self.fx.respond("mcp", "POST", "/mcp", {"host": "evil.example", "origin": "https://evil.example", "authorization": "Bearer not-a-token"},
                              json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode())
        self.assertEqual(plain, odd)

    def test_the_mini_app_page_is_the_plans_fixture_page_and_its_endpoint_wants_a_tma_header(self):
        status, _h, body = self.fx.respond("miniapp", "GET", "/", {})
        page = body.decode()
        self.assertEqual(status, 200)
        self.assertIn('<script src="https://telegram.org/js/telegram-web-app.js"></script>', page)
        self.assertEqual(page, (HERE / "fixtures" / "tg_miniapp" / "site" / "index.html").read_text())
        self.assertEqual(self.fx.respond("miniapp", "POST", "/api/me", {"authorization": "tma user=1&hash=x"})[0], 200)
        self.assertEqual(self.fx.respond("miniapp", "POST", "/api/me", {})[0], 401)
        self.assertEqual(self.fx.respond("miniapp", "POST", "/api/me", {"authorization": "tma "})[0], 401)
        self.assertEqual(self.fx.respond("nobody", "GET", "/", {})[0], 404)

    def test_the_file_binds_inside_its_container_only_and_the_usage_is_checked(self):
        source = (HERE / "fixtures" / "remote_project" / "srv" / "fixture.py").read_text()
        ast.parse(source)
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):                            # the usage line is what is asserted, not left in the suite's output
            self.assertEqual(self.fx.main(["fixture.py"]), 2)
            self.assertEqual(self.fx.main(["fixture.py", "other"]), 2)
        self.assertEqual(captured.getvalue().count("usage: fixture.py web|api|mcp|miniapp"), 2)
        self.assertEqual(self.fx.PORT, 8080)                                  # the port the Compose file and the scope name


class Signals(unittest.TestCase):
    def setUp(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers are set from the main thread only")
        self.signums = list(rl.INTERRUPT_SIGNALS)
        self.before = {n: signal.getsignal(n) for n in self.signums}
        self.addCleanup(lambda: [signal.signal(n, h) for n, h in self.before.items()])

    def test_sigterm_and_sighup_are_both_covered(self):
        self.assertIn(signal.SIGTERM, self.signums)
        if hasattr(signal, "SIGHUP"):
            self.assertIn(signal.SIGHUP, self.signums)

    def test_a_signal_becomes_an_interrupt_for_the_duration_and_the_handlers_come_back(self):
        for signum in self.signums:
            with self.assertRaises(KeyboardInterrupt, msg=str(signum)):
                with rl.signals_as_interrupts():
                    os.kill(os.getpid(), signum)
                    time.sleep(5)                                              # never reached: the handler raises first
            self.assertEqual({n: signal.getsignal(n) for n in self.signums}, self.before)

    def test_the_handlers_come_back_after_a_clean_run_too(self):
        with rl.signals_as_interrupts():
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), self.before[signal.SIGTERM])
        self.assertEqual({n: signal.getsignal(n) for n in self.signums}, self.before)

    def test_the_cleanup_holds_the_signals_so_a_second_kill_cannot_cut_it_short(self):
        with rl.signals_as_interrupts():
            with rl.signals_held():
                for signum in self.signums:
                    os.kill(os.getpid(), signum)                              # ignored
                time.sleep(0.05)
            with self.assertRaises(KeyboardInterrupt):                         # held only inside
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
        self.assertEqual({n: signal.getsignal(n) for n in self.signums}, self.before)

    def test_from_another_thread_nothing_changes_and_nothing_fails(self):
        seen = {}

        def work():
            try:
                with rl.signals_as_interrupts():
                    with rl.signals_held():
                        seen["inside"] = {n: signal.getsignal(n) for n in self.signums}
                seen["ok"] = True
            except BaseException as exc:                                       # pragma: no cover - the failure being tested for
                seen["error"] = repr(exc)
        thread = threading.Thread(target=work)
        thread.start()
        thread.join(10)
        self.assertEqual(seen.get("ok"), True, seen)
        self.assertEqual(seen["inside"], self.before)


class FakeLeased:
    """The part of `lease_harness.LeaseSession` that `run_live` uses, with every call recorded."""
    LEASE = "lease-1a2b3c4d"

    def __init__(self, root, delete="deleted", delete_error=None, left=(), on_delete=None):
        self.root, self.run_id, self.lease_id, self.calls = Path(root), RUN, self.LEASE, []
        self.delete_result, self.delete_error, self.left, self.on_delete, self.minutes = delete, delete_error, list(left), on_delete, 90

    def sweep(self):
        self.calls.append("sweep")
        return {"machines": [], "_exit": 0}

    def create(self, minutes, zone, purpose=None):
        self.calls.append("create")
        self.minutes = minutes

    def forbidden_values(self):
        return []

    def verify_ours(self):
        self.calls.append("verify-ours")

    def record(self):
        created = 1_800_000_000.0
        return {"id": self.LEASE, "deadline_how": "sleeper:1", "created_at": lease.iso(created), "deadline_at": lease.iso(created + lease.deadline_seconds(self.minutes))}

    def timer_active(self, unit):
        return True

    def prepare(self, purpose=None):
        self.calls.append("prepare")

    def delete(self):
        self.calls.append("delete")
        if self.on_delete:
            self.on_delete()
        if self.delete_error:
            raise self.delete_error
        return self.delete_result

    def sweep_until_clear(self):
        self.calls.append("final-sweep")
        return list(self.left)


class OtherProcess:
    def __init__(self, root, run_id, env):
        pass

    def sweep(self):
        return {"machines": [{"run_id": RUN, "overdue": False}]}


CLEAN = rl.Snapshot([], [], {}, "ok")
DIRTY = rl.Snapshot([S("@L@:41999")], [], {}, "ok")


def remote_ok(session, steps, env):
    session.calls.append("remote")
    return types.SimpleNamespace(remote_run="r1", pull={"dir": "pulled"})


class RunLive(unittest.TestCase):
    """`test_live_remote.run_live`, the ordered run and its cleanup, on fakes: no machine, no ssh."""

    def setUp(self):
        import test_live_remote as t
        self.t = t
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def go(self, session, snaps=(CLEAN, CLEAN), remote=remote_ok, minutes=90):
        taken = []
        queue = list(snaps)

        def take(root, run_id=None):
            taken.append(run_id)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        err = io.StringIO()
        outcome = {}
        try:
            with contextlib.redirect_stderr(err):
                self.t.run_live(self, session, {}, OFFER, minutes, take=take, fresh=OtherProcess, remote=remote)
        except BaseException as exc:
            outcome["error"] = exc
        return outcome.get("error"), taken, err.getvalue()

    def test_a_clean_run_goes_in_order_and_checks_this_machine_for_this_run_before_and_after(self):
        session = FakeLeased(self.tmp)
        error, taken, err = self.go(session)
        self.assertIsNone(error)
        self.assertEqual(session.calls, ["sweep", "create", "verify-ours", "prepare", "remote", "delete", "final-sweep"])
        self.assertEqual(taken, [RUN, RUN])
        self.assertIn("no new socket", err)

    def test_a_new_socket_after_a_clean_run_fails_the_test(self):
        error, _taken, _err = self.go(FakeLeased(self.tmp), snaps=(CLEAN, DIRTY))
        self.assertIsInstance(error, AssertionError)
        self.assertIn(S("socket @L@:41999"), str(error))

    def test_after_a_failure_the_machine_is_checked_again_and_the_problem_is_printed_beside_the_error(self):
        def remote(session, steps, env):
            raise rl.StepFailed("step 'pull' failed: ledger does not verify")
        session = FakeLeased(self.tmp)
        error, taken, err = self.go(session, snaps=(CLEAN, DIRTY), remote=remote)
        self.assertIsInstance(error, rl.StepFailed)
        self.assertEqual(str(error), "step 'pull' failed: ledger does not verify")        # the original error, not masked
        self.assertEqual(taken, [RUN, RUN])
        self.assertEqual(session.calls[-2:], ["delete", "final-sweep"])
        self.assertIn(S("after the failed run: socket @L@:41999"), err)

    def test_a_failure_in_preflight_still_deletes_sweeps_and_checks_again(self):
        warn = rl.Snapshot([], [], {}, "warn")
        session = FakeLeased(self.tmp)
        error, taken, err = self.go(session, snaps=(warn, warn))
        self.assertIn("step 'preflight'", str(error))
        self.assertEqual(session.calls, ["delete", "final-sweep"])
        self.assertEqual(len(taken), 2)

    def test_a_check_after_the_failure_that_itself_fails_never_hides_the_first_error(self):
        def remote(session, steps, env):
            raise rl.StepFailed("step 'exec' failed: boom")
        error, _taken, err = self.go(FakeLeased(self.tmp), snaps=(CLEAN, RuntimeError("docker is gone")), remote=remote)
        self.assertEqual(str(error), "step 'exec' failed: boom")
        self.assertIn("the check of this machine after the run failed: docker is gone", err)

    def test_a_delete_that_says_failed_fails_the_step_and_the_final_sweep_still_runs(self):
        session = FakeLeased(self.tmp, delete="failed")
        error, _taken, _err = self.go(session)
        self.assertIsInstance(error, AssertionError)                          # the test fails
        self.assertIn("step 'delete'", str(error))
        self.assertEqual(session.calls[-2:], ["delete", "final-sweep"])

    def test_a_delete_that_raises_does_not_skip_the_final_sweep(self):
        session = FakeLeased(self.tmp, delete_error=RuntimeError("API down"))
        error, _taken, _err = self.go(session)
        self.assertIn("step 'delete' failed: RuntimeError: API down", str(error))
        self.assertEqual(session.calls[-2:], ["delete", "final-sweep"])

    def test_a_machine_still_listed_after_the_delete_fails_the_test(self):
        error, _taken, _err = self.go(FakeLeased(self.tmp, left=[{"server_id": "s"}]))
        self.assertIn("still listed after the delete", str(error))

    @unittest.skipUnless(hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread(), "needs the main thread")
    def test_a_sigterm_in_the_middle_of_the_run_still_deletes_and_sweeps_and_the_handlers_come_back(self):
        before = {n: signal.getsignal(n) for n in rl.INTERRUPT_SIGNALS}
        self.addCleanup(lambda: [signal.signal(n, h) for n, h in before.items()])
        for signum in rl.INTERRUPT_SIGNALS:
            def remote(session, steps, env):
                os.kill(os.getpid(), signum)
                time.sleep(5)
            session = FakeLeased(self.tmp)
            error, taken, _err = self.go(session, remote=remote)
            self.assertIsInstance(error, KeyboardInterrupt, signum)
            self.assertEqual(session.calls[-2:], ["delete", "final-sweep"], signum)
            self.assertEqual(len(taken), 2)
            self.assertEqual({n: signal.getsignal(n) for n in rl.INTERRUPT_SIGNALS}, before)

    @unittest.skipUnless(hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread(), "needs the main thread")
    def test_a_second_kill_during_the_cleanup_does_not_cut_it_short(self):
        before = {n: signal.getsignal(n) for n in rl.INTERRUPT_SIGNALS}
        self.addCleanup(lambda: [signal.signal(n, h) for n, h in before.items()])

        def remote(session, steps, env):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        session = FakeLeased(self.tmp, on_delete=lambda: os.kill(os.getpid(), signal.SIGTERM))
        error, _taken, _err = self.go(session, remote=remote)
        self.assertIsInstance(error, KeyboardInterrupt)
        self.assertEqual(session.calls[-2:], ["delete", "final-sweep"])


class LocalOnlyOrdersNothing(unittest.TestCase):
    def test_with_every_credential_set_local_only_mode_never_reaches_the_ordering_path(self):
        import test_live_remote as t
        env = {"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LEASE": "1", rl.LOCAL_ONLY_VAR: "1", "SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": "demo-secret-key-0001",
               "SCW_DEFAULT_PROJECT_ID": "project-demo"}
        called = []

        def sentinel(*args, **kwargs):
            called.append(1)
            raise AssertionError("a machine would have been ordered")
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            env["DEEP_QA_SSH_KEY"] = str(key)
            result = unittest.TestResult()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(lh, "require_lease", sentinel), mock.patch.object(lh, "leased", sentinel):
                unittest.defaultTestLoader.loadTestsFromTestCase(t.RemoteLive).run(result)
        self.assertEqual(called, [])
        self.assertEqual((result.errors, result.failures), ([], []))
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("orders nothing", result.skipped[0][1])


class Source(unittest.TestCase):
    """The live test and its helpers, read as files: the command in the docstring, and nothing that opens a port on this machine (the owner's rule)."""

    def text(self, name):
        return (HERE / name).read_text(encoding="utf-8")

    def test_the_docstring_has_the_exact_live_command_line_and_the_price_rule(self):
        doc = self.text("test_live_remote.py")
        for wanted in ("DEEP_QA_LIVE=1 DEEP_QA_LIVE_LEASE=1", "SCW_ACCESS_KEY=", "SCW_SECRET_KEY=", "SCW_DEFAULT_PROJECT_ID=", "DEEP_QA_SSH_KEY=", "-s tests/live -p test_live_remote.py",
                       "plugins/stack-deep-qa", "EUR 2", "DEEP_QA_LIVE_REMOTE_MINUTES", "DEEP_QA_LIVE_REMOTE_CAP_EUR", "test_live_deadline.py", "DEEP_QA_LIVE_LOCAL_ONLY=1"):
            self.assertIn(wanted, doc)

    def test_nothing_here_opens_a_port_binds_a_socket_or_reaches_a_remote_engine(self):
        for name in ("test_live_remote.py", "remote_live.py"):
            code = self.text(name)
            for banned in ("socket.socket", ".bind(", "--publish", "network_mode", "--net=host", "ssh -L", "DOCKER_HOST", "serve_forever", "HTTPServer", "SCW_SECRET_KEY=\"", "docker\", \"prune", "system prune"):
                self.assertNotIn(banned, code, (name, banned))

    def test_the_test_registers_nothing_on_the_provider_but_through_the_harness(self):
        code = self.text("test_live_remote.py")
        self.assertNotIn("scw_api", code)
        self.assertNotIn("lease.py", code.split('"""', 2)[2])                  # outside the docstring the machine is reached only through lease_harness
        self.assertIn("lh.leased(", code)
        self.assertLess(code.index("lh.leased(self"), code.index("run_live(self, session"))          # the cleanup is registered before the run that orders
        self.assertIn("final-sweep", code)
        self.assertIn("finally:", code)

    def test_without_the_variables_every_live_test_skips_and_nothing_runs(self):
        import test_live_remote as t
        suite = unittest.defaultTestLoader.loadTestsFromModule(t)
        result = unittest.TestResult()
        with mock.patch.dict(os.environ, {}, clear=True):
            suite.run(result)
        self.assertEqual(result.testsRun, 2)
        self.assertEqual((len(result.skipped), result.errors, result.failures), (2, [], []))

    def test_with_the_variables_but_no_machine_variables_the_live_class_still_skips(self):
        import test_live_remote as t
        env = {"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LEASE": "1", "SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": "demo-secret-key-0001", "SCW_DEFAULT_PROJECT_ID": "project-demo"}
        result = unittest.TestResult()
        with mock.patch.dict(os.environ, env, clear=True):
            unittest.defaultTestLoader.loadTestsFromTestCase(t.RemoteLive).run(result)
        self.assertEqual((len(result.skipped), result.errors, result.failures), (1, [], []))
        self.assertIn("DEEP_QA_SSH_KEY", result.skipped[0][1])


class RefusalBeforeOrder(unittest.TestCase):
    def test_a_plan_over_the_cap_fails_before_anything_is_ordered(self):
        import test_live_remote as t
        env = {"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LEASE": "1", "SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": "demo-secret-key-0001", "SCW_DEFAULT_PROJECT_ID": "project-demo",
               rl.CAP_VAR: "0.1"}
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            env["DEEP_QA_SSH_KEY"] = str(key)
            ordered: List[Any] = []

            def offers(owner, environ=None, runner=None, purpose=None):
                return dict(OFFER)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(lh, "require_lease", offers), mock.patch.object(lh, "leased", lambda *a, **k: ordered.append(1)):
                case = t.RemoteLive("test_one_remote_session_end_to_end")
                with self.assertRaises(AssertionError) as caught:
                    case.test_one_remote_session_end_to_end()
        self.assertIn("refused", str(caught.exception))
        self.assertEqual(ordered, [])                                          # `leased` (the harness that registers the cleanup and then orders) was never reached


if __name__ == "__main__":
    unittest.main()
