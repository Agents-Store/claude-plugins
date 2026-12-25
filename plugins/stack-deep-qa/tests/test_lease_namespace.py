"""Plan 4 task 16: the `namespace-macos` lease kind of `lease.py`. No test creates, changes or destroys a real instance: the `nsc` command line is a fake (`scw_fake.FakeNsc`),
and so are ssh, the tar copy, the clock and the ledger's process (as in `test_lease.py`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
from pathlib import Path
import kvm
import lease
import macssh
import scw_api  # noqa: F401
import state
from scw_fake import RUN, FakeNsc, FakeRunner
from test_lease import PUBKEY, SCOPE, Base, START

INSTANCE = "xx0000000001"
LABELS = {"app": "deep-qa", "deepqa-run": None}


class Dispatch:
    """`nsc` goes to the fake CLI, everything else (ssh, systemd-run, ...) to the ordinary fake runner; the attributes of the latter stay reachable."""

    def __init__(self, nsc: FakeNsc, other: FakeRunner) -> None:
        self.nsc, self.other = nsc, other

    def __call__(self, argv, **kw):
        return (self.nsc if list(argv)[0] == "nsc" else self.other)(argv, **kw)

    def __getattr__(self, name):
        return getattr(self.other, name)


class NsBase(Base):
    def setUp(self):
        super().setUp()
        self.nsc = FakeNsc()
        self.runner = Dispatch(self.nsc, self.runner)
        token = self.keys / "nsc-token.json"
        token.write_text("{}")
        self.token_path = str(token)
        self.environ["NSC_TOKEN_FILE"] = self.token_path
        patcher = mock.patch.object(lease, "WHICH", lambda name, path=None: "/usr/bin/" + name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def order(self, *extra, ok=True, minutes="60", shape="6x14"):
        code, out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--shape", shape, "--minutes", minutes, "--yes", *extra)
        if ok:
            self.assertEqual(code, 0, err + out)
        return code, out, err

    def nsc_calls(self, verb=None):
        return [c for c in self.nsc.calls if verb is None or c[1] == verb]

    def prepared(self):
        self.order()
        code, out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 0, err + out)


class Create(NsBase):
    def test_the_consent_shows_the_shape_the_minutes_and_the_total_at_the_overage_price(self):
        code, out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--shape", "6x14", "--minutes", "90")
        self.assertEqual(code, 3, err)
        self.assertIn("6x14", out)
        self.assertIn("90 minutes", out)
        self.assertIn("USD 8.10", out)                                                               # 90 minutes at 0.09
        self.assertIn("overage 0.0900", out)
        self.assertIn("prepaid 0.0600", out)
        self.assertIn("2026-12-12", out)                                                             # the date of the price table
        self.assertIn("Namespace bills per minute; make sure your use fits Apple's macOS licence.", out)
        self.assertEqual(self.nsc.calls, [])                                                         # nothing is asked of Namespace before the consent
        self.assertFalse((self.root / ".deep-qa/leases.json").exists())

    def test_the_price_table_is_the_documented_one(self):
        self.assertEqual(lease.NS_SHAPES, {"4x7": (0.04, 0.06), "6x14": (0.06, 0.09), "6x28": (0.075, 0.1125), "12x28": (0.12, 0.18)})
        self.assertEqual(lease.ns_total_eur("12x28", 10), 1.8)
        self.assertEqual(lease.ns_total_eur("6x28", 100), 11.25)

    def test_minutes_are_bounded_10_to_180_and_the_shape_is_one_of_the_table(self):
        for minutes in ("9", "181", "0", "-5"):
            self.assertEqual(self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", minutes, "--yes")[0], 2, minutes)
        self.assertEqual(self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--yes")[0], 2)                  # --minutes is needed
        self.assertEqual(self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--shape", "99x99", "--minutes", "30", "--yes")[0], 2)
        self.assertEqual(self.nsc.calls, [])
        for minutes in ("10", "180"):
            self.assertEqual(self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", minutes)[0], 3, minutes)

    def test_the_budget_counts_usd_as_eur_at_the_overage_price(self):
        low = make_project(self, {".deep-qa/scope.yml": SCOPE % "5.00"})
        run = state.new_run(low, "standard")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lease.main(["--root", str(low), "create", "--kind", "namespace-macos", "--run", run, "--shape", "6x14", "--minutes", "60", "--yes"], self.environ)
        self.assertEqual(code, 4, err.getvalue())                                                    # 60 minutes is 5.40
        self.assertIn("lease_budget_eur", err.getvalue())
        self.assertEqual(self.nsc.calls, [])

    def test_the_create_call_is_exactly_the_ruled_one(self):
        self.order(minutes="75")
        create, = self.nsc_calls("create")
        words = create[2:]
        flag = lambda name: words[words.index(name) + 1]
        self.assertEqual(flag("--machine_type"), "macos/arm64:6x14")
        self.assertEqual(flag("--selectors"), "macos.version=26.x,image.with=xcode-26")
        self.assertEqual(flag("--duration"), "75m")                                                  # the server-side deadline
        self.assertIn("--ephemeral", words)
        self.assertEqual(flag("--ssh_key"), self.environ["DEEP_QA_SSH_KEY"] + ".pub")               # the PATH of the lease key's public half (live run: `nsc create --ssh_key` reads a file)
        self.assertNotIn(PUBKEY, create)
        self.assertEqual(flag("--wait_timeout"), "12m")
        self.assertEqual([words[i + 1] for i in range(len(words)) if words[i] == "--label"], ["app=deep-qa", "deepqa-run=%s" % self.run_id])
        self.assertTrue(flag("--cidfile").startswith(str(self.state_home)))                          # both private files live in the state home, never in the project
        self.assertTrue(flag("--output_json_to").startswith(str(self.state_home)))
        self.assertFalse(os.path.exists(flag("--cidfile")) or os.path.exists(flag("--output_json_to")))      # read once, then removed: they name the instance and its cluster

    def test_the_token_file_is_passed_by_path_only_and_nothing_else_of_the_environment(self):
        self.order()
        for env in self.nsc.envs:
            self.assertEqual(env["NSC_TOKEN_FILE"], self.token_path)
            self.assertLessEqual(set(env), set(lease._NS_ENV_KEYS))
            self.assertNotIn("SCW_SECRET_KEY", env)
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertNotIn(self.token_path, out + err)

    def test_the_record_holds_the_instance_the_cluster_and_the_server_side_deadline(self):
        self.order(minutes="90")
        rec = self.record()
        self.assertEqual((rec["kind"], rec["provider"]), ("namespace-macos", "namespace"))
        self.assertIn(rec["server_id"], self.nsc.instances)
        self.assertRegex(rec["server_id"], r"^[a-z0-9]{6,40}$")
        self.assertEqual(rec["cluster"], "demo1-a")                                                   # the first label of ingress_domain
        self.assertEqual(rec["deadline_at"], lease.iso(START + 90 * 60))
        self.assertEqual(rec["deadline_how"], "server-duration")
        self.assertEqual(rec["labels"], {"app": "deep-qa", "deepqa-run": self.run_id})
        self.assertEqual(rec["estimated_eur"], 8.1)
        self.assertEqual(self.runner.of("systemd-run"), [])                                          # no local timer: the server's --duration is the deadline
        self.assertEqual(self.spawned, [])
        self.assertEqual(lease.spent_eur(self.root, self.run_id), 8.1)
        self.assertEqual([e["event"] for e in self.ledger_entries() if e["event"].startswith("lease.")], ["lease.created"])
        shown = self.lease("status")[1]
        self.assertNotIn("demo1-a", shown)                                                            # the cluster is host data: status never prints it

    def test_a_namespace_lease_arms_no_rescue_timer_and_keeps_no_rescue_folder(self):          # plan 6, A3-T6 part 3: the Mac scripts own their copies; the rescue timer is a Docker host's
        self.order(minutes="90")
        rec = self.record()
        self.assertNotIn("rescue_how", rec)
        self.assertNotIn("rescue_at", rec)
        self.assertFalse([c for c in self.runner.calls if any("rescue" in w for w in c)])
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertFalse([c for c in self.runner.calls if c[:1] == ["systemctl"]])                  # nothing to stop: no unit of ours was made
        self.assertFalse((self.state_home / "deep-qa" / "rescue").exists())

    def test_the_ledger_entries_of_a_namespace_lease_say_ios(self):                               # a lease is not an Android fact: its entries carry the record's own surface
        self.order()
        self.assertEqual([e["surface"] for e in self.ledger_entries("lease.created")], ["ios"])
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual([e["surface"] for e in self.ledger_entries("lease.deleted")], ["ios"])

    def test_a_record_that_names_no_surface_is_ledgered_as_android(self):
        for event in ("lease.created", "lease.deleted"):
            lease.log(self.root, self.run_id, event, {"id": "lease-0000aaaa", "kind": "elastic-metal"}, 0.0)
            lease.log(self.root, self.run_id, event, {"id": "lease-0000bbbb", "kind": "apple-silicon", "surface": "ios"}, 0.0)
        self.assertEqual([e["surface"] for e in self.ledger_entries() if e["event"].startswith("lease.")], ["android", "ios", "android", "ios"])

    def test_the_record_and_the_reservation_are_written_before_nsc_create_runs(self):
        seen = {}
        real = self.nsc.__call__

        def spy(argv, **kw):
            if argv[1] == "create":
                seen["record"] = [r for r in json.loads((self.root / ".deep-qa/leases.json").read_text())]
                seen["ledger"] = [e["event"] for e in self.ledger_entries() if e["event"].startswith("lease.")]
            return real(argv, **kw)
        self.runner.nsc = mock.Mock(side_effect=spy)
        self.order()
        self.assertEqual(len(seen["record"]), 1)
        self.assertIsNone(seen["record"][0]["server_id"])
        self.assertEqual(seen["ledger"], ["lease.created"])

    def test_a_failed_create_destroys_what_carries_both_labels_and_nothing_else(self):
        foreign = self.nsc.add({"app": "other"})                                                     # somebody else's instance
        half = self.nsc.add({"app": "deep-qa"})                                                      # ours by one label only: not this run's
        self.nsc.create_code = 1
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("nsc create failed", err)
        self.assertIn("destroyed", err)
        self.assertEqual(set(self.nsc.instances), {foreign, half})                                   # the half-created instance went, the others stay
        destroyed = [c[2] for c in self.nsc_calls("destroy")]
        self.assertEqual(len(destroyed), 1)
        self.assertNotIn(foreign, destroyed + [half])
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_an_instance_without_both_labels_is_destroyed_by_the_create_that_made_it_and_refused_otherwise(self):
        self.nsc.drop_labels = True
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("two labels", err)
        self.assertEqual(self.nsc.instances, {})                                                     # it was made by this very call, and is destroyed

    def test_all_three_label_spellings_of_the_cli_are_read(self):
        for style in ("list", "dict", "strings"):
            self.nsc.label_style = style
            item = self.nsc._view(self.nsc.add({"app": "deep-qa", "deepqa-run": RUN}))
            self.assertEqual(lease.ns_labels(item), {"app": "deep-qa", "deepqa-run": RUN}, style)
            self.assertTrue(lease.ns_has_labels(lease.ns_labels(item), RUN))
            self.assertFalse(lease.ns_has_labels(lease.ns_labels(item), "20261210-000000-ffff"))

    def test_a_create_json_without_the_cluster_is_completed_by_describe(self):
        self.nsc.create_json_has_domain = False
        self.order()
        self.assertEqual(self.record()["cluster"], "demo1-a")

    def test_a_list_entry_that_prints_no_labels_is_not_proven_ours(self):                           # fix round 1: ownership fails closed
        self.nsc.show_labels = False
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("two labels", err)                                                              # created by this very call: destroyed by its own id
        self.assertEqual(self.nsc.instances, {})
        other = self.nsc.add({"app": "deep-qa", "deepqa-run": self.run_id})                           # an entry with no labels in the list is never swept or listed as ours
        self.assertEqual(lease.ns_find(other, self.run_id, {"PATH": "", "NSC_TOKEN_FILE": self.token_path})[0], "foreign")
        code, out, _err = self.lease("sweep", "--kind", "namespace-macos", "--run", self.run_id, "--delete")
        self.assertEqual((code, json.loads(out)["instances"], json.loads(out)["deleted"]), (0, 0, 0))
        self.assertIn(other, self.nsc.instances)

    def test_a_nested_id_never_stands_for_the_instances_own(self):
        item = {"cluster_id": "xx0000000001", "labels": {"app": "deep-qa"}, "containers": [{"id": "nested0001", "instance_id": "nested0002"}], "instance": {"cluster_id": "nested0003"}}
        self.assertEqual(lease.ns_item_id(item), "xx0000000001")
        self.assertEqual(lease.ns_item_id({"instance_id": "xx0000000002", "id": "other0001"}), "xx0000000002")
        for odd in ({"id": "abcdef12"}, {"containers": [{"cluster_id": "abcdef12"}]}, {"cluster_id": "Bad Id"}, None, [], "abcdef12"):
            self.assertIsNone(lease.ns_item_id(odd), odd)
        self.assertEqual(lease.ns_labels({"containers": [{"labels": {"app": "deep-qa"}}]}), {})       # a nested object's labels are not the entry's

    def test_prerequisites_nsc_on_path_and_a_readable_token_file(self):
        with mock.patch.object(lease, "WHICH", lambda name, path=None: None):
            code, _out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", "30", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("nsc", err)
        env = dict(self.environ, NSC_TOKEN_FILE=str(self.keys / "no-such-token"))
        code, _out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", "30", "--yes", environ=env)
        self.assertEqual(code, 4)
        self.assertIn("NSC_TOKEN_FILE", err)
        self.assertNotIn("no-such-token", err)
        self.assertEqual(self.nsc.calls, [])

    def test_the_public_key_must_be_one_plain_key_line(self):                                      # fix round 1: it is appended to the Mac's key file
        good = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDemoKeyDemoKeyDemoKeyDemoKeyDemoKey1234 deep-qa-demo"
        pub = Path(self.environ["DEEP_QA_SSH_KEY"] + ".pub")
        for text, ok in ((good + "\n", True), (good, True), ("ecdsa-sha2-nistp256 AAAAE2VjZHNh demo\n", True), ("sk-ssh-ed25519" + chr(64) + "openssh.test AAAAGnNr demo\n", True),
                         ('command="rm -rf x" ' + good + "\n", False), ('from="203.0.113.1" ' + good + "\n", False), (good + "\n" + good + "\n", False),
                         ("ssh-rsa-evil!! AAAA demo\n", False), ("rsa AAAA demo\n", False), (good + "\x07\n", False), ("\n" + good + "\n", False), ("", False),
                         ("ssh-ed25519\n", False), ("ssh-ed25519 !!!\n", False)):
            pub.write_text(text)
            if ok:
                self.assertEqual(lease._ns_read_public_key(self.environ), text.strip(), text)
            else:
                with self.assertRaises(lease.Stop, msg=repr(text)):
                    lease._ns_read_public_key(self.environ)
        pub.write_text('command="x" ' + good + "\n")
        code, _out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", "30", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.nsc.calls, [])                                                         # refused before anything is asked of Namespace

    def test_a_namespace_lease_serves_the_ios_surface_only(self):
        code, _out, err = self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--surface", "android", "--minutes", "30", "--yes")
        self.assertEqual(code, 2, err)


class CreateWindow(NsBase):
    """Fix round 1: what the create window does when `nsc create` raises, times out, or a signal arrives in it."""

    def second_lease(self):
        with mock.patch.object(lease, "RANDOM", lambda n: bytes.fromhex("aabbccdd")[:n]):
            return self.lease("create", "--kind", "namespace-macos", "--run", self.run_id, "--minutes", "30", "--yes")

    def test_an_exception_while_nsc_create_runs_destroys_the_instance_it_made(self):
        self.nsc.create_raises = RuntimeError("the runner broke")
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 5)                                                                     # lease.main's clean nonzero exit for anything unexpected
        self.assertEqual(self.nsc.instances, {})                                                      # the cidfile was read in the finally, so the id was known
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_a_failed_create_that_wrote_its_cidfile_is_destroyed_by_id_although_the_list_lacks_its_labels(self):
        self.nsc.create_code, self.nsc.drop_labels, self.nsc.cid_on_failure = 1, True, True
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertEqual(self.nsc.instances, {})
        self.assertEqual(len(self.nsc_calls("destroy")), 1)
        self.assertIn("destroyed", err)

    def test_a_timeout_is_a_failed_create_and_its_instance_goes(self):
        self.nsc.create_code, self.nsc.cid_on_failure = 124, True                                    # `run_command` answers 124 for a timeout
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("exit 124", err)
        self.assertEqual(self.nsc.instances, {})

    def test_a_healthy_sibling_lease_of_the_same_run_survives_the_cleanup_of_a_failed_create(self):
        self.order(minutes="30")
        first = self.record()
        self.assertTrue(first["server_id"] in self.nsc.instances)
        self.nsc.create_code = 1
        code, _out, _err = self.second_lease()
        self.assertEqual(code, 4)
        self.assertIn(first["server_id"], self.nsc.instances)                                         # not destroyed
        self.assertIsNone(self.record("lease-1a2b3c4d")["deleted_at"])                                # still open
        self.assertIsNotNone(self.record("lease-aabbccdd")["deleted_at"])
        self.assertEqual(len(self.nsc.instances), 1)

    def test_a_sibling_whose_create_has_no_id_yet_protects_the_run(self):
        self.order(minutes="30")
        rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
        rows[0]["server_id"], rows[0]["cluster"] = None, None                                         # a create of the same run is still in flight
        (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))
        self.assertIsNone(lease.ns_owned_elsewhere(self.root, self.run_id, "lease-aabbccdd"))
        self.assertEqual(lease.ns_destroy_run({"PATH": "", "NSC_TOKEN_FILE": self.token_path}, self.run_id, keep=None), [])
        self.assertEqual(len(self.nsc.instances), 1)

    def test_a_signal_during_nsc_create_waits_for_the_read_of_the_id_and_then_cleans_up(self):
        import signal as sig
        before = {n: sig.getsignal(n) for n in (sig.SIGINT, sig.SIGTERM, sig.SIGHUP)}
        self.nsc.on_create = lambda: os.kill(os.getpid(), sig.SIGTERM)
        try:
            code, _out, _err = self.order(ok=False)
        except SystemExit as exc:                                                                     # the unwinding exit of a SIGTERM, raised after the window and the cleanup
            code = exc.code
        self.assertEqual(code, 128 + int(sig.SIGTERM))
        self.assertEqual(self.nsc.instances, {})                                                      # the instance was created, its id read inside the window, and destroyed
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertEqual({n: sig.getsignal(n) for n in before}, before)

    def test_a_failed_cleanup_leaves_the_record_open_for_delete_and_sweep(self):
        self.nsc.create_code, self.nsc.cid_on_failure, self.nsc.destroy_stays = 1, True, True
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("could NOT be destroyed", err)
        self.assertIsNone(self.record()["deleted_at"])


class Delete(NsBase):
    def test_delete_is_nsc_destroy_and_describe_must_find_nothing(self):
        self.order()
        sid = self.record()["server_id"]
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "deleted")
        verbs = [c[1] for c in self.nsc.calls]
        at = verbs.index("destroy")
        self.assertEqual(verbs[at - 1], "list")                                                     # listed with both labels first
        self.assertEqual(verbs[at + 1:], ["list", "describe"])                                      # then asked again: the list lacks it and `nsc describe` finds nothing
        self.assertEqual(self.nsc_calls("destroy")[0][2:], [sid, "--force"])
        self.assertEqual(self.nsc.instances, {})
        rec = self.record()
        self.assertIsNotNone(rec["deleted_at"])
        self.assertEqual(rec["state"], "deleted")
        self.assertEqual(rec["actual_eur"], 0.09)                                                    # a started minute at least (the fake clock did not move)
        self.assertEqual(self.ledger_entries("lease.deleted")[0]["eur"], rec["actual_eur"])

    def test_the_actual_cost_is_the_started_minutes_at_the_overage_price_capped_by_duration(self):
        self.order(minutes="30")
        self.clock.now_s += 10 * 60 + 1
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(self.record()["actual_eur"], round(11 * 0.09, 4))
        self.assertEqual(lease.ns_actual_eur({"created_at": lease.iso(START), "minutes": 30, "price_per_minute": 0.09}, START + 3 * 3600), 2.7)

    def test_an_instance_that_is_gone_is_closed_without_a_destroy(self):
        self.order()
        self.nsc.instances.clear()                                                                   # its --duration ended it
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "gone")
        self.assertEqual(self.nsc_calls("destroy"), [])

    def test_an_instance_that_survives_destroy_is_an_error_and_the_record_stays_open(self):
        self.order()
        self.nsc.destroy_stays = True
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 4)
        self.assertIn("still shows in nsc describe or nsc list", err)
        self.assertIsNone(self.record()["deleted_at"])
        self.assertEqual(len(self.nsc_calls("destroy")), 1)
        self.assertGreaterEqual(len(self.nsc_calls("list")), lease.NS_DESTROY_POLLS)                  # the bounded polls

    def test_delete_never_touches_an_instance_that_lost_a_label(self):
        self.order()
        sid = self.record()["server_id"]
        self.nsc.instances[sid]["labels"].pop("deepqa-run")                                          # the list filtered by both labels no longer holds it
        code, out, _err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual((code, json.loads(out)["state"]), (0, "gone"))
        self.assertEqual(self.nsc_calls("destroy"), [])
        self.assertIn(sid, self.nsc.instances)
        self.nsc.describe_null = False                                                               # a describe that does show it (an instance that exists) is refused by name
        self.assertEqual(lease.ns_find(sid, self.run_id, {"PATH": "", "NSC_TOKEN_FILE": self.token_path})[0], "foreign")

    def test_delete_twice_is_quiet(self):
        self.order()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        calls = len(self.nsc.calls)
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(len(self.nsc.calls), calls)

    def test_a_describe_that_fails_for_another_reason_is_not_a_proof_of_absence(self):
        self.order()
        self.nsc.describe_code = 1                                                                   # not a not-found answer: an expired token, a network error
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 4)
        self.assertIn("nsc describe failed", err)                                                    # the destroy went out, and "nothing is left" was not proven
        self.assertIsNone(self.record()["deleted_at"])
        self.assertEqual(len(self.nsc_calls("destroy")), 1)

    def test_files_of_the_hop_go_with_the_lease(self):
        self.prepared()
        gateway = self.root / ".deep-qa/leases/lease-1a2b3c4d.gateway_known_hosts"
        gateway.write_text("x")
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertFalse(gateway.exists())


class Sweep(NsBase):
    def test_sweep_destroys_only_instances_with_both_labels_of_this_run(self):
        self.order()
        mine = self.record()["server_id"]
        other_run = self.nsc.add({"app": "deep-qa", "deepqa-run": "20260101-000000-aaaa"})
        half = self.nsc.add({"deepqa-run": self.run_id})
        foreign = self.nsc.add({"team": "somebody-else"})
        code, out, err = self.lease("sweep", "--kind", "namespace-macos", "--run", self.run_id)
        self.assertEqual((code, json.loads(out)["instances"], json.loads(out)["deleted"]), (0, 1, 0), err)          # listing destroys nothing
        self.assertEqual(self.nsc_calls("destroy"), [])
        code, out, err = self.lease("sweep", "--kind", "namespace-macos", "--run", self.run_id, "--delete")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["deleted"], 1)
        self.assertEqual(set(self.nsc.instances), {other_run, half, foreign})
        self.assertNotIn(mine, self.nsc.instances)
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_deleting_needs_a_run_and_a_run_must_exist(self):
        code, out, err = self.lease("sweep", "--kind", "namespace-macos", "--delete")
        self.assertEqual(code, 2, out)
        self.assertIn("needs --run", err)
        self.assertEqual(self.nsc_calls(), [])                                                        # refused before anything is asked of Namespace
        self.assertEqual(self.lease("sweep", "--kind", "namespace-macos", "--run", "not-a-run")[0], 2)

    def test_sweep_without_a_run_lists_every_instance_of_the_app_and_deletes_nothing(self):
        self.order()
        other_run = "20260101-000000-aaaa"
        self.nsc.add({"app": "deep-qa", "deepqa-run": other_run})
        self.nsc.add({"app": "deep-qa", "deepqa-run": other_run})
        self.nsc.add({"app": "deep-qa"})                                                              # the app label alone: still ours to report
        foreign = self.nsc.add({"team": "somebody-else"})
        self.nsc.calls.clear()
        code, out, err = self.lease("sweep", "--kind", "namespace-macos")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual((result["instances"], result["deleted"], result["run_id"]), (4, 0, None))
        self.assertEqual(result["runs"], {other_run: 2, self.run_id: 1})
        self.assertEqual(result["without_run_label"], 1)
        self.assertEqual(self.nsc_calls("destroy"), [])
        self.assertIn(foreign, self.nsc.instances)
        call, = self.nsc_calls("list")
        self.assertEqual(call[2:], ["--all", "--label", "app=deep-qa", "-o", "json"])                  # the app label, no run label
        for ident in self.nsc.instances:
            self.assertNotIn(ident, out)                                                              # no instance id
        self.assertNotIn("demo1-a", out)                                                              # no cluster
        self.assertIsNone(self.record()["deleted_at"])

    def test_the_listing_across_runs_needs_nsc_and_never_reads_an_empty_list_for_a_failed_one(self):
        self.nsc.list_code = 1
        self.assertEqual(self.lease("sweep", "--kind", "namespace-macos")[0], 4)
        with mock.patch.object(lease, "WHICH", lambda name, path=None: None):
            code, _out, err = self.lease("sweep", "--kind", "namespace-macos")
        self.assertEqual(code, 4)
        self.assertIn("nsc", err)

    def test_the_listing_keeps_an_entry_that_prints_no_labels_and_drops_one_with_other_labels(self):
        self.nsc.add({"app": "deep-qa", "deepqa-run": "20260101-000000-aaaa"})
        self.nsc.show_labels = False
        self.assertEqual(json.loads(self.lease("sweep", "--kind", "namespace-macos")[1])["instances"], 1)      # not proven ours for a delete, but reported
        self.nsc.show_labels = True
        self.assertEqual(lease.ns_instances({"PATH": "", "NSC_TOKEN_FILE": self.token_path}), ["20260101-000000-aaaa"])
        self.nsc.instances.clear()
        self.nsc.add({"app": "deep-qa", "deepqa-run": "20260101-000000-aaaa"})
        self.nsc.instances[next(iter(self.nsc.instances))]["labels"] = {"app": "deep-qa", "deepqa-run": "not a run id; rm -rf"}
        self.assertEqual(lease.ns_instances({"PATH": "", "NSC_TOKEN_FILE": self.token_path}), [None])        # a hostile label value is never shown

    def test_the_list_call_names_both_labels(self):
        self.lease("sweep", "--kind", "namespace-macos", "--run", self.run_id)
        call, = self.nsc_calls("list")
        self.assertEqual(call[2:], ["--all", "--label", "app=deep-qa", "--label", "deepqa-run=%s" % self.run_id, "-o", "json"])

    def test_a_list_that_fails_is_an_error_not_an_empty_answer(self):
        self.nsc.list_code = 1
        self.assertEqual(self.lease("sweep", "--kind", "namespace-macos", "--run", self.run_id, "--delete")[0], 4)

    def test_the_scaleway_sweep_never_sees_a_namespace_record(self):
        self.order()
        code, out, _err = self.lease("sweep")
        self.assertEqual(json.loads(out)["machines"], [])
        self.assertEqual(json.loads(out)["unproven"], [])


class Hop(NsBase):
    FACTS = {"id": INSTANCE, "cluster": "demo1-a", "key": "/keys/id_demo", "gateway_known_hosts": "/p/.deep-qa/leases/l.gateway_known_hosts",
             "known_hosts": "/p/.deep-qa/leases/l.known_hosts", "user": "runner", "alias": "deepqa-lease-lease-1a2b3c4d"}

    def test_the_proxy_command_is_the_ruled_one(self):
        command = lease.ns_proxy_command(self.FACTS)
        words = command.split(" ")
        self.assertEqual(words[:4], ["ssh", "-F", "/dev/null", "-i"])
        for part in ("-o IdentitiesOnly=yes", "-o IdentityAgent=none", "-o BatchMode=yes", "-o UserKnownHostsFile=/p/.deep-qa/leases/l.gateway_known_hosts",
                     "-o StrictHostKeyChecking=accept-new"):
            self.assertIn(part, command)
        self.assertTrue(command.endswith(" nc 127.0.0.1 22"))
        self.assertIn(" -- " + INSTANCE + "@ssh.demo1-a.namespace.so ", command)                        # the gateway is `<id>@ssh.<cluster>.namespace.so`
        self.assertIn("ClearAllForwardings=yes", command)                                            # the shared safe options
        self.assertNotIn("%", command)

    def test_every_part_is_validated(self):
        for field, value in (("id", "UPPER123"), ("id", "ab"), ("id", "a" * 41), ("id", "ab cdef"), ("id", "abc;rm1"), ("id", "abc$(x)1"), ("cluster", "demo1_a"), ("cluster", "a"),
                             ("cluster", "demo1-a.evil.test"), ("cluster", "demo1 a"), ("cluster", "x" * 41)):
            with self.assertRaises(lease.Stop, msg=(field, value)):
                lease.ns_proxy_command({**self.FACTS, field: value})
        for field in ("key", "gateway_known_hosts", "known_hosts"):
            for bad in ("/p/with space/k", "/p/with'quote", '/p/with"dq', "/p/with\nnl", "/p/with\tnl", "/p/100%/k", "/p/$HOME/k", "/p/a;b", "/p/`x`", "relative/path", "/p/\\x"):
                with self.assertRaises(lease.Stop, msg=(field, bad)):
                    lease.ns_proxy_command({**self.FACTS, field: bad})
        with self.assertRaises(lease.Stop):
            lease.ns_gateway_argv({**self.FACTS, "id": "bad id"}, "true")

    def test_the_record_of_an_instance_is_validated_when_it_is_read(self):
        self.order()
        rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
        for field, value in (("server_id", "Bad;Id"), ("cluster", "evil.test/x"), ("server_id", "ab")):
            rows[0][field] = value
            (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))
            with self.assertRaises(lease.Stop, msg=field):
                lease.get_record(self.root, "lease-1a2b3c4d")
            rows = json.loads(json.dumps(rows))
            rows[0]["server_id"], rows[0]["cluster"] = INSTANCE, "demo1-a"

    def test_the_inner_hop_uses_runner_the_alias_key_and_its_own_known_hosts(self):
        argv = lease.ns_inner_argv(self.FACTS, "true")
        self.assertEqual(argv[0], "ssh")
        self.assertIn("HostKeyAlias=deepqa-lease-lease-1a2b3c4d", argv)
        self.assertEqual(argv[argv.index("-l") + 1], "runner")
        self.assertIn("UserKnownHostsFile=/p/.deep-qa/leases/l.known_hosts", argv)
        self.assertEqual(argv[argv.index("-i") + 1], "/keys/id_demo")
        self.assertIn("ProxyCommand=" + lease.ns_proxy_command(self.FACTS), argv)
        self.assertEqual(argv[-3:], ["--", "127.0.0.1", "true"])
        self.assertEqual(argv[1:3], ["-F", "/dev/null"])

    def test_the_gateway_call_is_a_plain_command_channel(self):
        argv = lease.ns_gateway_argv(self.FACTS, "nc -z 127.0.0.1 22")
        self.assertEqual(argv[-3:], ["--", "ssh.demo1-a.namespace.so", "nc -z 127.0.0.1 22"])
        self.assertEqual(argv[argv.index("-l") + 1], INSTANCE)
        self.assertNotIn("-L", argv)
        self.assertNotIn("-R", argv)
        self.assertNotIn("-W", argv)


class Prepare(NsBase):
    def test_prepare_goes_through_the_gateway_first_then_the_inner_hop(self):
        self.prepared()
        ssh = [a for a in self.runner.calls if a[0] == "ssh"]
        gateway = [a for a in ssh if a[-2] == "ssh.demo1-a.namespace.so"]
        commands = [a[-1] for a in gateway]
        self.assertEqual(commands[0], "sudo -n launchctl enable system/com.openssh.sshd")
        self.assertEqual(commands[1], "sudo -n launchctl bootstrap system /System/Library/LaunchDaemons/ssh.plist")
        self.assertIn(lease.AUTHORIZED_FILE, commands[2])
        self.assertIn("chmod 700", commands[2])
        self.assertIn("chmod 600", commands[2])
        self.assertEqual(commands[3], "nc -z 127.0.0.1 22")
        inner = [a for a in ssh if a[-2] == "127.0.0.1"]
        self.assertTrue(inner)
        self.assertLess(self.runner.calls.index(gateway[-1]), self.runner.calls.index(inner[0]))     # the sshd is checked before the inner hop is tried
        script = [a for a in inner if "prepare-macos.sh" in a[-1]]
        self.assertEqual(len(script), 1)
        self.assertTrue(script[0][-1].endswith("--sudo-n"))                                          # no password on a Namespace Mac
        tools = [a[-1] for a in inner if "provision.py install" in a[-1]]
        self.assertEqual(len(tools), 6, tools)                                                       # the pinned Node first, the darwin-arm64 JDK and Maestro, then the package managers of an app's lockfile (jadx and mitmproxy run on this machine)
        self.assertTrue("--tool node" in tools[0] and "--tool temurin-jdk" in tools[1] and "--tool maestro" in tools[2] and "--tool pnpm-10" in tools[3] and "--tool pnpm-11" in tools[4] and "--tool yarn" in tools[5], tools)
        self.assertTrue(all("provision.py which --tool node --bin node" in t for t in tools[3:]), tools)   # the package managers run with the pinned Node on PATH
        self.assertIn("prepared_at", self.record())

    def test_a_namespace_mac_has_no_key_file_and_its_prepare_is_not_vouched(self):             # rr-lease: the one kind reached through the provider by instance id, not by an address
        self.order()
        self.assertFalse(lease._env_path(self.root, "lease-1a2b3c4d", self.environ).exists())        # create writes no key file for it, so there is nothing that could vouch
        with mock.patch.object(lease, "vouch_record", side_effect=AssertionError("a Namespace Mac is not vouched")):
            code, out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 0, err + out)
        self.assertIn("prepared_at", self.record())
        gateway = [a for a in self.runner.calls if a[0] == "ssh" and "-l" in a and a[a.index("-l") + 1] == INSTANCE]
        self.assertTrue(gateway)                                                                     # the machine was reached by its instance id through the gateway
        self.assertFalse(lease._env_path(self.root, "lease-1a2b3c4d", self.environ).exists())        # and prepare did not make one

    def test_the_lease_public_key_goes_on_standard_input_of_the_authorize_step(self):
        self.prepared()
        index = next(i for i, a in enumerate(self.runner.calls) if a[0] == "ssh" and lease.AUTHORIZED_FILE in a[-1])
        self.assertEqual(self.runner.inputs[index], PUBKEY + "\n")
        self.assertNotIn(PUBKEY, " ".join(self.runner.calls[index]))

    def test_an_already_loaded_sshd_is_no_failure_but_a_dead_one_is(self):
        self.runner.fail(lambda a: a[0] == "ssh" and "launchctl bootstrap" in a[-1], [37])           # "already loaded" style exit
        self.order()
        self.assertEqual(self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")[0], 0)

    def test_a_failed_prepare_destroys_the_instance(self):
        self.order()
        self.runner.fail(lambda a: a[0] == "ssh" and a[-1] == "nc -z 127.0.0.1 22", [1])
        code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 4)
        self.assertIn("instance was destroyed", err)
        self.assertEqual(self.nsc.instances, {})
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_a_failure_message_never_carries_the_machine(self):                                       # fix round 1: the stderr tail is masked
        self.order()
        rec = self.record()
        sid, cluster = rec["server_id"], rec["cluster"]
        gateway = "%s@ssh.%s.namespace.so" % (sid, cluster)
        through = lease.RUNNER                                                                        # the fakes of the test class

        def speak(argv, **kw):
            if argv[0] == "ssh" and argv[-2] == "127.0.0.1" and "prepare-macos.sh" in argv[-1]:
                return 1, "", "ssh: connect to %s failed; host ssh.%s.namespace.so; instance %s in cluster %s" % (gateway, cluster, sid, cluster)
            return through(argv, **kw)
        with mock.patch.object(lease, "RUNNER", speak):
            code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 4)
        self.assertIn("failed (exit 1)", err)
        for value in (sid, cluster, gateway):
            self.assertNotIn(value, err)
        self.assertIn("<hidden>", err)

    def test_an_id_that_straddles_the_cut_of_the_message_leaves_no_fragment(self):               # fix round 2: hide first, then slice
        self.order()
        rec = self.record()
        sid, cluster = rec["server_id"], rec["cluster"]
        through = lease.RUNNER
        gateway = "%s@ssh.%s.namespace.so" % (sid, cluster)
        for pad in range(0, 60):                                                                      # the name starts the text and the cut falls at every place inside it
            noise = gateway + "y" * (200 - len(gateway) + pad)
            def speak(argv, noise=noise, **kw):
                if argv[0] == "ssh" and argv[-2] == "127.0.0.1" and "prepare-macos.sh" in argv[-1]:
                    return 1, "", noise
                return through(argv, **kw)
            with mock.patch.object(lease, "RUNNER", speak):
                code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
            self.assertEqual(code, 4)
            for part in (sid[:5], sid[-5:], cluster, "namespace.so"):
                self.assertNotIn(part, err, (pad, part))
            self.nsc.instances.setdefault(sid, {"labels": {"app": "deep-qa", "deepqa-run": self.run_id}})        # prepare destroyed it: bring it back for the next try
            rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
            rows[0]["deleted_at"] = None
            (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))

    def test_hide_replaces_the_longest_form_first(self):
        rec = {"server_id": "xx0000000001", "cluster": "demo1-a", "ip": "203.0.113.9", "ssh_user": "m1"}
        text = "to xx0000000001" + chr(64) + "ssh.demo1-a.namespace.so via ssh.demo1-a.namespace.so id xx0000000001 cluster demo1-a ip 203.0.113.9 user m1 pw hunter2"       # (the @ is built: a gateway name is not a mailbox)
        out = lease._hide(text, rec, ["hunter2"])
        for gone in ("xx0000000001", "demo1-a", "203.0.113.9", "hunter2", "namespace.so"):
            self.assertNotIn(gone, out)
        upper = lease._hide("host SSH.DEMO1-A.NAMESPACE.SO id XX0000000001 cluster Demo1-A", rec)        # an upper-case name is the same name
        for gone in ("XX0000000001", "DEMO1-A", "Demo1-A", "NAMESPACE.SO"):
            self.assertNotIn(gone, upper)

    def test_prepare_refuses_the_android_surface_and_another_runs_lease(self):
        self.order()
        self.assertEqual(self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")[0], 2)
        other = state.new_run(self.root, "standard")
        self.assertEqual(self.lease("prepare", "--run", other, "--lease", "lease-1a2b3c4d", "--surface", "ios")[0], 2)
        self.assertEqual(len(self.nsc.instances), 1)


class HostModel(NsBase):
    def host(self):
        self.prepared()
        return macssh.host_from_lease(self.root, self.run_id, "lease-1a2b3c4d", self.environ)

    def test_the_alias_config_carries_the_proxy_command_and_the_host_key_alias(self):
        host = self.host()
        config = host.alias_config()
        self.assertIn("Host deepqa-lease-lease-1a2b3c4d", config)
        self.assertIn("    HostKeyAlias deepqa-lease-lease-1a2b3c4d", config)
        self.assertIn("    User runner", config)
        proxy = [l for l in config.splitlines() if l.strip().startswith("ProxyCommand ")]
        self.assertEqual(len(proxy), 1)
        self.assertIn("nc 127.0.0.1 22", proxy[0])
        self.assertIn("-i %s " % self.environ["DEEP_QA_SSH_KEY"], proxy[0])
        self.assertIn("    UserKnownHostsFile %s" % (self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts"), config)         # the inner hop's own file
        self.assertIn(".gateway_known_hosts", proxy[0])
        self.assertEqual(host.target, kvm.LOOPBACK)

    def test_a_host_without_a_gateway_has_no_such_lines(self):
        self.assertEqual(kvm.Host("lease", "lease-x", [], "192.0.2.1", {"user": "u", "key": "/k", "known_hosts": "/h"}).alias_extra(), [])

    def test_a_gateway_host_is_reached_through_its_configuration_only(self):
        host = self.host()
        with self.assertRaises(lease.Stop):
            host.command("true")                                                                      # `ssh 127.0.0.1` would reach this machine's own sshd
        with self.assertRaises(lease.Stop):
            host.tunnel([3000], adb=False)
        with self.assertRaises(lease.Stop):
            host.tunnel([3000], adb=True, config="/c")
        words = host.alias_command("/c", "true")
        self.assertEqual(words, ["ssh", "-F", "/c", "--", "deepqa-lease-lease-1a2b3c4d", "true"])

    def test_the_tunnel_goes_through_the_alias_and_is_ours(self):
        host = self.host()
        words = host.tunnel([3000, 3001], adb=False, config="/c")
        self.assertEqual(words[:3], ["ssh", "-F", "/c"])
        self.assertIn("-N", words)
        self.assertIn("ExitOnForwardFailure=yes", words)
        self.assertIn("ClearAllForwardings=no", words)                                                # the configuration's own `yes` would clear the -R
        self.assertEqual([words[i + 1] for i in range(len(words)) if words[i] == "-R"], [kvm.forward(3000), kvm.forward(3001)])
        self.assertNotIn("-L", words)
        self.assertEqual(words[-2:], ["--", "deepqa-lease-lease-1a2b3c4d"])
        self.assertTrue(macssh.is_our_tunnel(words))

    def test_an_unprepared_or_deleted_or_foreign_lease_gives_no_host(self):
        self.order()
        with self.assertRaises(lease.Stop):
            macssh.host_from_lease(self.root, self.run_id, "lease-1a2b3c4d", self.environ)
        self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        with self.assertRaises(lease.Stop):
            macssh.host_from_lease(self.root, "20261210-999999-ffff", "lease-1a2b3c4d", self.environ)
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        with self.assertRaises(lease.Stop):
            macssh.host_from_lease(self.root, self.run_id, "lease-1a2b3c4d", self.environ)

    def test_a_path_that_cannot_be_put_into_the_proxy_command_is_refused_when_the_host_is_built(self):
        self.order()
        self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        env = dict(self.environ, DEEP_QA_SSH_KEY=str(self.keys / "id demo"))                           # a blank in the key's path
        with self.assertRaises(lease.Stop):
            macssh.host_from_lease(self.root, self.run_id, "lease-1a2b3c4d", env)


class Doctor(unittest.TestCase):
    def check(self, environ, which, probe):
        import doctor
        return doctor._namespace_check(environ, which, probe)

    def test_without_probe_nothing_is_looked_at(self):
        self.assertEqual(self.check({}, lambda n: None, False)["detail"], "not probed (use --probe)")

    def test_with_probe_nsc_and_a_token_file_are_reported_and_a_token_never(self):
        token = make_project(self, {"t.json": "SECRET-TOKEN-VALUE-0001"}) / "t.json"
        row = self.check({"NSC_TOKEN_FILE": str(token)}, lambda n: "/x/nsc", True)
        self.assertEqual(row["status"], "ok")
        self.assertIn("token file present", row["detail"])
        self.assertNotIn("SECRET-TOKEN-VALUE-0001", json.dumps(row))
        self.assertNotIn(str(token), json.dumps(row))
        self.assertEqual(self.check({}, lambda n: None, True)["status"], "missing")
        self.assertEqual(self.check({"NSC_TOKEN_FILE": "/no/such/file"}, lambda n: "/x/nsc", True)["status"], "fail")
        self.assertIn("login", self.check({}, lambda n: "/x/nsc", True)["detail"])


class LiveShapes(unittest.TestCase):
    """What `nsc` printed on 2026-12-12 (`tests/fixtures/namespace/live/`, rewritten to demo values): the list names an instance by `cluster_id`, carries `labels` as an object and the cluster as the first label
    of `ingress_domain`; `describe` printed `null` for a running ephemeral instance and for a destroyed one."""

    def fixture(self, name):
        return json.loads((Path(__file__).resolve().parent / "fixtures" / "namespace" / "live" / name).read_text(encoding="utf-8"))

    def test_the_recorded_list_is_read_by_the_parsers(self):
        items = lease.ns_items(self.fixture("list.json"))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(lease.ns_item_id(item), "xx0000000001")
        self.assertEqual(lease.ns_cluster(item), "demo1-a")
        self.assertEqual(lease.ns_labels(item), {"app": "deep-qa", "deepqa-run": "20260101-000000-0000"})
        self.assertTrue(lease.ns_has_labels(lease.ns_labels(item), "20260101-000000-0000"))
        self.assertFalse(lease.ns_has_labels(lease.ns_labels(item), "20260101-000000-0001"))

    def test_null_means_no_instance(self):
        self.assertEqual(lease.ns_items(self.fixture("describe.json")), [])
        self.assertEqual(lease.ns_items(lease._ns_json("null")), [])
        self.assertEqual(lease.ns_items(lease._ns_json("")), [])

    def test_the_recorded_files_hold_no_account_instance_or_cluster_of_ours(self):
        root = Path(__file__).resolve().parent / "fixtures"
        for path in [p for folder in root.glob("*/live") for p in folder.iterdir() if p.is_file()]:
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertNotRegex(text, r"user_01[0-9a-z]{20,}", path.name)                         # an account
            self.assertNotRegex(text, r"[a-z0-9]{13}\.nscluster", path.name)
            self.assertNotRegex(text, r"nscluster", path.name)                                    # the vendor's cluster domain: a recording uses the demo one
            self.assertNotRegex(text, r"\b[a-z]{3}\d+-[a-z]\b", path.name)                      # a region cluster name such as the ones `ingress_domain` starts with
        listed = self.fixture("list.json")[0]
        self.assertTrue(listed["ingress_domain"].endswith(".example.test"))
        self.assertEqual(lease.ns_cluster(listed), "demo1-a")
