"""The leased-run harness, on fakes: no machine is ordered, no command of `lease.py` runs, nothing touches the network or a timer. It always runs (the live class
needs the real thing and skips)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lease_harness as lh  # noqa: E402

RUN_TAGS = None
ENV = {"DEEP_QA_LIVE": "1", "DEEP_QA_LIVE_LEASE": "1", "SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": "demo-secret-key-0001",
       "SCW_DEFAULT_PROJECT_ID": "project-demo", "PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/")}
OFFER_JSON = json.dumps({"chosen": {"name": "EM-DEMO-1", "zone": "fr-par-2", "eur_per_hour": 0.263, "fee": 0.0, "minimum_term_eur": 0.263}, "offers": [], "errors": []})


class FakeCli:
    """Stands for `python3 lease.py ...`: records every call, answers from a table, and keeps a machine list that `delete` empties."""

    def __init__(self, session_box: Dict[str, Any]) -> None:
        self.box = session_box
        self.calls: List[List[str]] = []
        self.machines: List[dict] = []
        self.delete_fails = False
        self.create_hook = None
        self.sweep_hides = False

    def __call__(self, argv, env, timeout):
        words = list(argv)
        self.calls.append(words)
        sub = [w for w in words[3:] if w in ("offers", "create", "prepare", "delete", "sweep")]
        verb = sub[0] if sub else ""
        if verb == "offers":
            return 0, OFFER_JSON, ""
        if verb == "create":
            if self.create_hook:
                return self.create_hook(words)
            return 0, json.dumps({"lease": "lease-1a2b3c4d"}), ""
        if verb == "delete":
            if self.delete_fails:
                return 4, "", "refused"
            if "--server" in words:
                gone = words[words.index("--server") + 1]
                self.machines = [m for m in self.machines if m["server_id"] != gone]
            else:
                run = self.box["session"].run_id
                self.machines = [m for m in self.machines if m["run_id"] != run]
            return 0, json.dumps({"lease": "x", "state": "deleted"}), ""
        if verb == "sweep":
            shown = [] if self.sweep_hides else list(self.machines)
            return 0, json.dumps({"machines": shown, "errors": []}), ""
        return 2, "", "unknown"

    def verbs(self):
        return [next((w for w in c[3:] if w in ("offers", "create", "prepare", "delete", "sweep")), "") for c in self.calls]


def machine(run_id: str, server_id: str = "srv-1", zone: str = "fr-par-2") -> dict:
    return {"kind": "elastic-metal", "zone": zone, "server_id": server_id, "run_id": run_id, "name": "deepqa-%s-abc123" % run_id, "status": "ready"}


class Owner(unittest.TestCase):
    def runTest(self):
        pass


def fresh_owner() -> type:
    class Case(unittest.TestCase):
        def runTest(self):
            pass
    return Case


class Environment(unittest.TestCase):
    def test_what_is_missing_is_named_without_a_value(self):
        self.assertEqual(lh.missing_environment({}), ["DEEP_QA_LIVE=1", "DEEP_QA_LIVE_LEASE=1", "SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID", "DEEP_QA_SSH_KEY"])
        gaps = lh.missing_environment({**ENV, "DEEP_QA_SSH_KEY": "/nonexistent/key"})
        self.assertEqual(len(gaps), 1)
        self.assertNotIn("/nonexistent", gaps[0])
        self.assertNotIn("demo-secret", " ".join(lh.missing_environment({**ENV, "SCW_SECRET_KEY": ""})))

    def test_a_key_with_its_public_half_is_enough(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            self.assertEqual(lh.missing_environment({**ENV, "DEEP_QA_SSH_KEY": str(key)}), [])

    def test_the_tools_never_get_a_scaleway_name_and_lease_py_gets_only_what_it_needs(self):
        env = {**ENV, "DEEP_QA_SSH_KEY": "/k", "UNRELATED_SECRET": "x", "GITHUB_TOKEN": "y", "DEEP_QA_TOOLS_DIR": "/t"}
        tools = lh.tool_environment(env)
        self.assertFalse([n for n in tools if n.startswith("SCW_")])
        self.assertIn("DEEP_QA_SSH_KEY", tools)
        self.assertIn("DEEP_QA_TOOLS_DIR", tools)
        lease_env = lh.lease_environment(env)
        self.assertTrue(all(n in lease_env for n in lh.SCW_NAMES))
        for env_ in (tools, lease_env):
            self.assertNotIn("UNRELATED_SECRET", env_)
            self.assertNotIn("GITHUB_TOKEN", env_)


class Skips(unittest.TestCase):
    def test_a_missing_variable_skips_before_anything_runs(self):
        calls = []
        with self.assertRaises(unittest.SkipTest) as caught:
            lh.require_lease(Owner(), {"DEEP_QA_LIVE": "1"}, lambda a, e, t: calls.append(a) or (0, "", ""))
        self.assertIn("DEEP_QA_LIVE_LEASE=1", str(caught.exception))
        self.assertEqual(calls, [])

    def test_no_qualifying_offer_in_stock_skips_with_the_reason(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            env = {**ENV, "DEEP_QA_SSH_KEY": str(key)}
            with self.assertRaises(unittest.SkipTest) as caught:
                lh.require_lease(Owner(), env, lambda a, e, t: (4, json.dumps({"chosen": None, "offers": [], "errors": []}), ""))
            self.assertIn("in stock", str(caught.exception))
            chosen = lh.require_lease(Owner(), env, lambda a, e, t: (0, OFFER_JSON, ""))
            self.assertEqual(chosen["name"], "EM-DEMO-1")

    def test_the_offers_question_is_read_only_and_gets_no_ssh_key_secret_beyond_its_path(self):
        import tempfile
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            lh.require_lease(Owner(), {**ENV, "DEEP_QA_SSH_KEY": str(key)}, lambda a, e, t: seen.append(list(a)) or (0, OFFER_JSON, ""))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][-1], "offers")


class Scope(unittest.TestCase):
    def test_the_scope_parses_with_the_real_parser_and_carries_the_budget_and_the_app(self):
        import tempfile
        import scope as scope_mod
        text = lh.scope_text(budget=2.5, apps=[("app-a", "com.example.demo"), ("app-b", "com.example.other")], backend_port=40123, roles=["shopper"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scope.yml"
            path.write_text(text, encoding="utf-8")
            os.environ["DQ_LIVE_USER_SHOPPER"] = "u"
            os.environ["DQ_LIVE_PASS_SHOPPER"] = "p"
            self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("DQ_LIVE_USER_SHOPPER", "DQ_LIVE_PASS_SHOPPER")])
            parsed = scope_mod.parse_scope(text, os.environ)
        self.assertEqual(parsed.lease_budget_eur, 2.5)
        apps = [t for t in parsed.targets if t.kind == "app"]
        self.assertEqual([(t.id, t.match, t.platform) for t in apps], [("app-a", "com.example.demo", "android"), ("app-b", "com.example.other", "android")])
        self.assertEqual(len(apps[0].backends), 1)
        self.assertIn("40123", apps[0].backends[0])
        self.assertEqual(apps[1].backends, ())


def build(test: unittest.TestCase, cli: FakeCli, **kw) -> lh.LeaseSession:
    import tempfile
    key = Path(tempfile.mkdtemp())
    test.addCleanup(lambda: __import__("shutil").rmtree(str(key), True))
    (key / "k").write_text("x")
    (key / "k.pub").write_text("y")
    env = {**ENV, "DEEP_QA_SSH_KEY": str(key / "k"), "XDG_STATE_HOME": str(key / "state")}
    env.update(kw.pop("env", {}))
    owner = kw.pop("owner", None) or fresh_owner()
    session = lh.leased(owner, apps=[("app-a", "com.example.demo")], environ=env, runner=cli, offers=cli, ttl_minutes=kw.pop("ttl", 180), **kw)
    cli.box["session"] = session
    test.addCleanup(owner.doClassCleanups)                  # whatever a test did, the project folder of its session goes (a second call finds nothing left)
    return session, owner


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.cli = FakeCli({})

    def run_class_cleanups(self, owner):
        owner.doClassCleanups()

    def test_the_cleanup_is_registered_before_anything_is_ordered(self):
        session, owner = build(self, self.cli)
        self.assertNotIn("create", self.cli.verbs())                      # nothing ordered yet
        names = [getattr(fn, "__name__", "") for fn, _a, _k in owner._class_cleanups]
        self.assertIn("cleanup", names)
        self.assertEqual(names[-1], "cleanup")                             # runs first of all (last in, first out)
        self.assertEqual(names[0], "rmtree")                               # the folder goes last
        self.assertTrue(session.root.is_dir())
        owner.doClassCleanups()
        self.assertFalse(session.root.exists())

    def test_a_class_set_up_that_fails_after_the_order_still_deletes_the_machine(self):
        session, owner = build(self, self.cli)
        self.cli.create_hook = lambda words: (self.cli.machines.append(machine(session.run_id)) or (0, json.dumps({"lease": "lease-1a2b3c4d"}), ""))
        session.create(30)                                                 # the order went out
        self.assertEqual(len(self.cli.machines), 1)
        owner.doClassCleanups()                                            # setUpClass raised afterwards; the registered cleanup runs anyway
        self.assertEqual(self.cli.machines, [])
        verbs = self.cli.verbs()
        self.assertLess(verbs.index("delete"), len(verbs) - 1 - verbs[::-1].index("sweep") + 1)
        self.assertEqual(verbs[-1], "sweep")                               # the last thing is a sweep that found nothing

    def test_a_create_that_died_with_no_lease_id_is_still_swept_by_the_run_id_and_deleted_by_server(self):
        session, owner = build(self, self.cli)
        self.cli.machines.append(machine(session.run_id, "srv-9"))
        self.cli.create_hook = lambda words: (4, "", "the order got no clear answer")
        with self.assertRaises(AssertionError):
            session.create(30)
        self.assertIsNone(session.lease_id)
        owner.doClassCleanups()
        self.assertEqual(self.cli.machines, [])
        deletes = [c for c in self.cli.calls if "delete" in c]
        self.assertTrue(any("--server" in c and "srv-9" in c and "--yes" in c for c in deletes))

    def test_another_runs_machine_is_never_listed_deleted_or_counted(self):
        session, owner = build(self, self.cli)
        self.cli.machines.append(machine("20250101-000000-ffff", "srv-owner"))   # not ours, whatever it is
        self.cli.machines.append(machine(session.run_id, "srv-ours"))
        owner.doClassCleanups()
        self.assertEqual([m["server_id"] for m in self.cli.machines], ["srv-owner"])
        for call in self.cli.calls:
            self.assertNotIn("srv-owner", call)

    def test_a_machine_that_survives_the_delete_is_reported_as_a_failure(self):
        session, owner = build(self, self.cli)
        self.cli.machines.append(machine(session.run_id, "srv-stuck"))
        self.cli.delete_fails = True
        with self.assertRaises(AssertionError) as caught:
            session.cleanup()
        self.assertIn("srv-stuck", str(caught.exception))
        self.assertNotIn("srv-owner", str(caught.exception))

    def test_the_sweep_after_the_delete_must_find_nothing(self):
        session, owner = build(self, self.cli)
        self.cli.machines.append(machine(session.run_id, "srv-1"))
        session.cleanup()
        self.assertEqual(self.cli.verbs()[-1], "sweep")
        self.assertEqual(self.cli.machines, [])


class PreparingFake(FakeCli):
    """A `FakeCli` that also answers `prepare`."""

    def __call__(self, argv, env, timeout):
        words = list(argv)
        if "prepare" in words[3:]:
            self.calls.append(words)
            return 0, json.dumps({"lease": "lease-1a2b3c4d", "prepared": True}), ""
        return super().__call__(argv, env, timeout)


class DockerHost(unittest.TestCase):
    """The Docker host's variants of the harness (plan 6, task 9): the offer, the order and the setup name `--purpose docker-host`; the Android calls are unchanged."""

    def setUp(self):
        self.cli = PreparingFake({})

    def test_the_offer_question_names_the_purpose_only_when_one_is_given(self):
        import tempfile
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("x")
            (Path(tmp) / "k.pub").write_text("y")
            env = {**ENV, "DEEP_QA_SSH_KEY": str(key)}
            run = lambda a, e, t: seen.append(list(a)) or (0, OFFER_JSON, "")          # noqa: E731
            lh.require_lease(Owner(), env, run, "docker-host")
            lh.require_lease(Owner(), env, run)
        self.assertEqual(seen[0][-3:], ["offers", "--purpose", "docker-host"])
        self.assertEqual(seen[1][-1], "offers")
        self.assertNotIn("--purpose", seen[1])

    def test_create_and_prepare_carry_the_purpose_and_the_android_calls_do_not(self):
        session, owner = build(self, self.cli)
        session.create(30)
        session.prepare()
        session.create(30, purpose="docker-host")
        session.prepare("docker-host")
        creates = [c for c in self.cli.calls if "create" in c[3:]]
        prepares = [c for c in self.cli.calls if "prepare" in c[3:]]
        self.assertNotIn("--purpose", creates[0])
        self.assertEqual(creates[1][-2:], ["--purpose", "docker-host"])
        self.assertIn("--surface", prepares[0])
        self.assertNotIn("--purpose", prepares[0])
        self.assertEqual(prepares[1][-2:], ["--purpose", "docker-host"])
        self.assertNotIn("--surface", prepares[1])

    def test_a_given_scope_and_a_project_hook_replace_the_android_scope(self):
        seen = {}

        def project(root):
            seen["root"], seen["state_before"] = root, (root / ".deep-qa").exists()
            (root / "marker.txt").write_text("demo")
        text = "version: 1\nproject: demo-remote\ncapability_level: L0\nlease_budget_eur: 2\ntargets:\n  - id: sandbox\n    kind: host\n    match: 127.0.0.1\n    env: local\n    classes: [observe]\n"
        session, owner = build(self, self.cli, scope=text, project=project)
        self.assertFalse(seen["state_before"])                              # the hook runs before the state folder is made
        self.assertTrue((session.root / "marker.txt").is_file())
        self.assertIn("project: demo-remote", (session.root / ".deep-qa" / "scope.yml").read_text())
        self.assertNotIn("kind: app", (session.root / ".deep-qa" / "scope.yml").read_text())

    def test_a_session_killed_right_after_the_order_still_ends_deleted_for_a_docker_host(self):
        session, owner = build(self, self.cli)
        self.cli.create_hook = lambda words: (self.cli.machines.append(machine(session.run_id)) or (0, json.dumps({"lease": "lease-1a2b3c4d"}), ""))
        session.create(30, purpose="docker-host")
        owner.doClassCleanups()                                            # the process that ordered it is gone: only the registered cleanup remains
        self.assertEqual(self.cli.machines, [])
        self.assertEqual(self.cli.verbs()[-1], "sweep")


class Parsing(unittest.TestCase):
    PLAN = ("offer: EM-DEMO in fr-par-2, EUR 0.263 per hour plus EUR 0.000 fee\nminimum term: EUR 0.263\n  licence: android-sdk-license\n"
            "run again with --yes once the human has agreed\n{\n  \"schema\": \"deep-qa/lease-created@1\",\n  \"lease\": \"lease-1a2b3c4d\"\n}\n")

    def test_the_answer_of_create_is_read_after_the_plan_it_prints_first(self):                  # the live run: the whole text is not JSON
        self.assertEqual(lh.last_json(self.PLAN)["lease"], "lease-1a2b3c4d")
        self.assertEqual(lh.last_json(""), {})
        self.assertEqual(lh.last_json("no json here\n{broken\n"), {})
        self.assertEqual(lh.last_json('{"a": 1}\ntext\n{"b": 2}\n'), {"b": 2})
        self.assertEqual(lh._state_of('{"lease": "x", "state": "deleted"}\n'), "deleted")

    def test_create_accepts_the_real_shape_of_its_output(self):
        cli = FakeCli({})
        session, owner = build(self, cli)
        cli.create_hook = lambda words: (0, self.PLAN, "")
        self.assertEqual(session.create(30)["lease"], "lease-1a2b3c4d")


class Deleting(unittest.TestCase):
    def test_a_machine_the_api_calls_deleting_is_waited_for_and_anything_else_is_not(self):     # the live run: the sweep right after a delete lists it as `deleting`
        cli = FakeCli({})
        session, owner = build(self, cli)
        ticks = {"n": 0}
        original = cli.__call__

        def sweeping(argv, env, timeout):
            code, out, err = original(argv, env, timeout)
            if "sweep" in argv:
                ticks["n"] += 1
                data = json.loads(out)
                for m in data["machines"]:
                    m["status"] = "deleting" if ticks["n"] < 4 else "ready"
                return code, json.dumps(data), err
            return code, out, err
        session.runner = sweeping
        cli.machines.append(machine(session.run_id, "srv-slow"))
        cli.sweep_hides = False
        slept = []
        session.sleep = slept.append
        left = session.sweep_until_clear(60.0)
        self.assertEqual([m["status"] for m in left], ["ready"])                               # it came back as ready: that is not a delete in progress, so it is reported
        self.assertEqual(len(slept), 3)

    def test_a_machine_that_leaves_the_list_while_deleting_is_clear(self):
        cli = FakeCli({})
        session, owner = build(self, cli)
        states = [[{"run_id": session.run_id, "server_id": "s", "zone": "fr-par-2", "status": "deleting"}], []]
        session.sweep_machines = lambda: states.pop(0)
        session.sleep = lambda s: None
        self.assertEqual(session.sweep_until_clear(60.0), [])


class NoKeep(unittest.TestCase):
    def test_no_switch_keeps_a_machine_across_runs(self):                                  # round 1: leaving a lease alive across debug runs broke the delete-after-the-tests rule
        import re
        text = Path(lh.__file__).read_text(encoding="utf-8")
        for word in ("KEEP", "FINISH", "save_keep", "attached"):
            self.assertIsNone(re.search(r"\b%s\b" % word, text), word)
        cli = FakeCli({})
        session, owner = build(self, cli, env={"DEEP_QA_LIVE_KEEP": "/tmp/nowhere"})                 # the old variable does nothing now
        cli.machines.append(machine(session.run_id))
        owner.doClassCleanups()
        self.assertEqual(cli.machines, [])


class Timing(unittest.TestCase):
    def test_create_watches_the_record_the_timer_and_the_status_from_outside(self):
        cli = FakeCli({})
        probes = []
        session, owner = build(self, cli, client=None)
        session.timer_active = lambda unit: probes.append(unit) or True

        class Client:
            def __init__(self):
                self.n = 0

            def get(self, path, **query):
                self.n += 1
                ready = self.n >= 2
                return {"id": "srv-1", "status": "ready" if ready else "delivering", "install": {"status": "completed" if ready else "installing"}}

        session._client = lambda: (Client(), "project-demo")
        lh.WATCH_TICK_S, saved = 0.05, lh.WATCH_TICK_S
        self.addCleanup(setattr, lh, "WATCH_TICK_S", saved)

        def create_hook(words):
            import time
            record = {"id": "lease-1a2b3c4d", "run_id": session.run_id, "kind": "elastic-metal", "zone": "fr-par-2", "server_id": "srv-1",
                      "deadline_how": "systemd-run:deepqa-lease-lease-1a2b3c4d", "name": "n", "offer": "EM-DEMO-1", "ttl_minutes": 30}
            import lease as lease_mod
            lease_mod.leases_file(session.root).parent.mkdir(parents=True, exist_ok=True)
            lease_mod.leases_file(session.root).write_text(json.dumps([record]), encoding="utf-8")
            time.sleep(0.6)
            return 0, json.dumps({"lease": "lease-1a2b3c4d"}), ""

        cli.create_hook = create_hook
        created = session.create(30, "fr-par-2")
        self.assertEqual(created["lease"], "lease-1a2b3c4d")
        seconds = session.timings.seconds()
        self.assertTrue(seconds["armed_before_ready"])
        self.assertFalse(seconds["ours_checked_before_ready"])             # this fake machine has no tags: the early check failed and says why
        self.assertIn("lease.ours", seconds["ours_failure"])
        self.assertEqual(probes, ["deepqa-lease-lease-1a2b3c4d"])
        self.assertIsNotNone(seconds["order_to_ready_s"])
        self.assertGreaterEqual(seconds["create_total_s"], seconds["order_to_ready_s"])
        argv = [c for c in cli.calls if "create" in c][0]
        self.assertIn("--yes", argv)
        self.assertEqual(argv[argv.index("--ttl-minutes") + 1], "30")
        self.assertEqual(argv[argv.index("--zone") + 1], "fr-par-2")

    def test_a_timer_that_never_answers_is_not_reported_as_armed(self):
        cli = FakeCli({})
        session, owner = build(self, cli)
        session.timer_active = lambda unit: False
        lh.WATCH_TICK_S, saved = 0.05, lh.WATCH_TICK_S
        self.addCleanup(setattr, lh, "WATCH_TICK_S", saved)

        def create_hook(words):
            import time
            import lease as lease_mod
            record = {"id": "lease-1a2b3c4d", "run_id": session.run_id, "kind": "elastic-metal", "zone": "fr-par-2", "server_id": "srv-1", "deadline_how": "sleeper:1"}
            lease_mod.leases_file(session.root).parent.mkdir(parents=True, exist_ok=True)
            lease_mod.leases_file(session.root).write_text(json.dumps([record]), encoding="utf-8")
            time.sleep(0.3)
            return 0, json.dumps({"lease": "lease-1a2b3c4d"}), ""
        cli.create_hook = create_hook
        session._client = lambda: (type("C", (), {"get": lambda self, p, **q: {"status": "delivering", "install": {}}})(), "project-demo")
        session.create(30)
        self.assertFalse(session.timings.seconds()["armed_before_ready"])


class FakeApi:
    def __init__(self, server, others=()):
        self.server, self.others = server, list(others)

    def get(self, path, **query):
        if "name" in query:
            return {"servers": [s for s in [self.server, *self.others] if s.get("name") == query["name"]]}
        return dict(self.server)


class VerifyOurs(unittest.TestCase):
    def prepare(self, tags, name=None, project="project-demo", found=True):
        cli = FakeCli({})
        session, owner = build(self, cli)
        import lease as lease_mod
        rec = {"id": "lease-1a2b3c4d", "run_id": session.run_id, "kind": "elastic-metal", "zone": "fr-par-2", "server_id": "srv-1", "name": "deepqa-%s-abc123" % session.run_id}
        lease_mod.leases_file(session.root).parent.mkdir(parents=True, exist_ok=True)
        lease_mod.leases_file(session.root).write_text(json.dumps([rec]), encoding="utf-8")
        server = {"id": "srv-1", "tags": tags(session.run_id), "name": name or rec["name"], "project_id": project, "status": "ready"}
        session._client = lambda: (FakeApi(server if found else {**server, "name": "other"}), "project-demo")
        return session

    def test_the_colon_tags_and_the_name_filter_pass(self):
        session = self.prepare(lambda run: ["deep-qa", "run:" + run])
        result = session.verify_ours()
        self.assertEqual(result["tags"][0], "deep-qa")
        self.assertTrue(result["found_by_name"])

    def test_a_machine_with_other_tags_is_not_ours(self):
        session = self.prepare(lambda run: ["desktops", "m7b-test"])
        with self.assertRaises(AssertionError):
            session.verify_ours()

    def test_a_machine_in_another_project_is_not_ours(self):
        session = self.prepare(lambda run: ["deep-qa", "run:" + run], project="another-project")
        with self.assertRaises(AssertionError):
            session.verify_ours()

    def test_a_machine_the_name_filter_does_not_find_is_not_ours(self):
        session = self.prepare(lambda run: ["deep-qa", "run:" + run], found=False)
        with self.assertRaises(AssertionError):
            session.verify_ours()


class Recording(unittest.TestCase):
    def test_a_recording_that_holds_the_machines_address_or_login_is_refused(self):
        cli = FakeCli({})
        session, owner = build(self, cli)
        import lease as lease_mod
        rec = {"id": "lease-1a2b3c4d", "run_id": session.run_id, "ip": "203.0.113.77", "ssh_user": "demologin"}
        lease_mod.leases_file(session.root).parent.mkdir(parents=True, exist_ok=True)
        lease_mod.leases_file(session.root).write_text(json.dumps([rec]), encoding="utf-8")
        self.assertEqual(session.forbidden_values(), ["203.0.113.77", "demologin"])
        cleaned = lh.rewrite_recorded(session, "login demologin on 203.0.113.77 ok; %s\nadb devices\nemulator-5554\tdevice\n" % "/".join(("", "home", "demologin", "x")))
        self.assertNotIn("demologin", cleaned)
        self.assertNotIn("203.0.113.77", cleaned)
        self.assertIn("demo-user", cleaned)
        self.assertIn("emulator-5554", cleaned)
        with self.assertRaises(AssertionError):                                     # a login glued into a longer word is not found by the substitution, and is refused
            lh.rewrite_recorded(session, "x_demologin_y demologin2")

    def test_an_address_outside_the_documentation_ranges_is_rewritten_before_the_check(self):
        public = ".".join(("51", "15", "20", "30"))
        text = lh.rewrite_recorded(None, "from %s port 22" % public)
        self.assertNotIn(public, text)

    def test_nothing_is_written_unless_recording_is_on(self):
        saved = os.environ.pop("DEEP_QA_LIVE_RECORD", None)
        self.addCleanup(lambda: saved is not None and os.environ.__setitem__("DEEP_QA_LIVE_RECORD", saved))
        self.assertEqual(lh.record_output(None, "android", "x.txt", "hello"), Path())


class DeadlineWait(unittest.TestCase):
    """The reader of the deadline proof: read only, a 404 is the only proof, and a machine that never goes is reported, not waited for forever."""

    REC = {"kind": "elastic-metal", "zone": "fr-par-2", "server_id": "srv-1"}

    class Client:
        def __init__(self, answers):
            self.answers, self.paths = list(answers), []

        def get(self, path, **query):
            self.paths.append(path)
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            if isinstance(answer, int):
                import scw_api
                raise scw_api.ApiError(answer, "demo")
            return {"status": answer}

    class Time:
        def __init__(self):
            self.now = 1000.0
            self.slept = []

        def clock(self):
            return self.now

        def sleep(self, seconds):
            self.slept.append(seconds)
            self.now += seconds

    def test_a_404_after_some_looks_is_gone_and_only_gets_were_made(self):
        import test_live_deadline as td
        clock = self.Time()
        client = self.Client(["ready", "ready", 404])
        found = td.wait_until_gone(client, self.REC, give_up_at=5000.0, clock=clock.clock, sleep=clock.sleep, poll=60.0)
        self.assertEqual((found["gone"], found["looks"], found["last"]), (True, 3, "gone"))
        self.assertEqual(clock.slept, [60.0, 60.0])
        self.assertEqual(set(client.paths), {"/baremetal/v1/zones/fr-par-2/servers/srv-1"})

    def test_a_machine_that_stays_is_reported_after_the_deadline_and_the_grace(self):
        import test_live_deadline as td
        clock = self.Time()
        found = td.wait_until_gone(self.Client(["ready"]), self.REC, give_up_at=1300.0, clock=clock.clock, sleep=clock.sleep, poll=100.0)
        self.assertFalse(found["gone"])
        self.assertEqual(found["last"], "ready")
        self.assertGreaterEqual(found["seen_at"], 1300.0)

    def test_an_error_other_than_404_is_not_a_proof(self):
        import test_live_deadline as td
        clock = self.Time()
        found = td.wait_until_gone(self.Client([500]), self.REC, give_up_at=1100.0, clock=clock.clock, sleep=clock.sleep, poll=60.0)
        self.assertFalse(found["gone"])
        self.assertEqual(found["last"], "error 500")

    def test_the_shortest_ttl_is_the_one_lease_py_allows_and_its_deadline_is_inside_one_started_hour(self):
        import test_live_deadline as td
        import lease as lease_mod
        self.assertEqual(td.SHORTEST_TTL_MINUTES, lease_mod.TTL_RANGE[0])
        self.assertLessEqual(lease_mod.deadline_seconds(td.SHORTEST_TTL_MINUTES), 3600)
        self.assertGreater(td.GRACE_S + lease_mod.deadline_seconds(td.SHORTEST_TTL_MINUTES), 0)
        # within one extra started hour: the machine is paid for one started hour, and the grace ends before a second one begins
        self.assertLess(lease_mod.deadline_seconds(td.SHORTEST_TTL_MINUTES) + td.GRACE_S, 2 * 3600)


if __name__ == "__main__":
    unittest.main()
