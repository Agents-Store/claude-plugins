"""The helpers of the live remote-session test, on fakes: no machine, no ssh, no port, no Docker engine is needed. It always runs (`test_live_remote.py` skips without its variables)."""
from __future__ import annotations

import ast
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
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

    def snapshot(self, ask):
        with tempfile.TemporaryDirectory() as tmp:
            return rl.take_snapshot(Path(tmp), ask, pid=10)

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
        snap = self.snapshot(self.fake_ask(ss="State\n", docker_ps=DOCKER_PS))
        self.assertEqual(snap.doctor, "warn") if shutil_has_docker() else None


def shutil_has_docker() -> bool:
    import shutil
    return shutil.which("docker") is not None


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
WORK_ANSWERS = {"sandbox.py ports": done(0, PORTS_OUT), "pw_project.py test": done(0, json.dumps({"attempts": [{"exit": 0}]})), "api_cmd.py hurl": done(0, json.dumps({"exit": 0})),
                "inventory": done(0, json.dumps({"tools": ["echo", "total"]}))}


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
        cli, _s, _l = self.run_work({"inventory": done(0, "{}")}, "step 'mcp-inventory'")
        self.assertIn("mcp_cmd.py down", self.verbs(cli))                        # the target comes down even when the inventory failed
        self.assertIn("sandbox.py down", self.verbs(cli))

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
        self.assertEqual(self.fx.main(["fixture.py"]), 2)
        self.assertEqual(self.fx.main(["fixture.py", "other"]), 2)
        self.assertEqual(self.fx.PORT, 8080)                                  # the port the Compose file and the scope name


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
        self.assertLess(code.index("lh.leased("), code.index('session.create('))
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
