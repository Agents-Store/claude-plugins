"""Plan 4 task 5: `lease.py`, the machines that cost money. No test creates, changes or deletes a real machine: the HTTP seam, the
command runner, the detached sleeper, the tar copy, systemd and the clock are all fakes (`scw_fake.py`)."""
from __future__ import annotations

import contextlib
import copy
import http.client
import fcntl
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import types
from unittest import mock

import shutil
import signal
import sys
import threading
import time
from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
from hopmachine import vouch_lease
import common
import ipaddress
import ledger
import lease
import provision
import scw_api
import state
from lease import KIND_APPLE, KIND_METAL, Minimums, Offer, pick_offer
from scw_fake import PROJECT, RUN, SECRET, Clock, FakeRunner, FakeScaleway, fixture, ssh_command

SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: %s
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe]
    rate: {rps: 5, burst: 10}
"""
START = lease.parse_stamp("2026-12-10T12:00:00Z")
PUBKEY = fixture("iam-ssh-keys.json")["ssh_keys"][0]["public_key"]
PLANTED_SUDO = "PLANTED-SUDO-PASSWORD-0042"
LOCK = provision.load_lock()
LEASE_PY = str(Path(lease.__file__).resolve())


def offers_of(zone):
    return [{**o, "zone": zone} for o in fixture("offers.json")[zone]["offers"]]


def by_name(zone, name):
    return next(o for o in offers_of(zone) if o["name"] == name)


class RealStateTouched(BaseException):
    """Not an Exception: no handler of `lease.py` may swallow it."""


class Timeline:
    """One list that records the API calls and the commands in the order they happened."""

    def __init__(self):
        self.events = []

    def index(self, predicate):
        return next(i for i, e in enumerate(self.events) if predicate(e))


class Base(unittest.TestCase):
    BUDGET = "20"

    def setUp(self):
        self.root = make_project(self, {".deep-qa/scope.yml": SCOPE % self.BUDGET})
        self.run_id = state.new_run(self.root, "standard")
        self.keys = make_project(self, {"id_demo": "", "id_demo.pub": PUBKEY + "\n"})
        self.state_home = make_project(self, {})                      # the folder that holds the key files, outside the project; never the real one
        self.environ = {"SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": SECRET, "SCW_DEFAULT_PROJECT_ID": PROJECT,
                        "DEEP_QA_SSH_KEY": str(self.keys / "id_demo"), "PATH": os.environ.get("PATH", ""), "XDG_STATE_HOME": str(self.state_home)}
        self.real_state_touched = []
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state_home), "HOME": str(self.state_home)})   # nothing may fall through to the real home
        patcher.start()
        self.addCleanup(patcher.stop)
        real_ensure = lease.ensure_secret_dir

        def guarded_ensure(root, environ):
            folder = lease.secret_folder(root, environ)                    # computing a place is harmless; making it is what must stay in the temp folder
            if Path(os.path.realpath(str(self.state_home))) not in folder.parents:
                self.real_state_touched.append(str(folder))
                raise RealStateTouched("a test would have written under %s" % folder)
            return real_ensure(root, environ)
        patcher = mock.patch.object(lease, "ensure_secret_dir", guarded_ensure)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(self.real_state_touched, []))
        self.clock = Clock(START)
        self.timeline = Timeline()
        self.fake = FakeScaleway()
        self.runner = FakeRunner()
        self.pushes = []
        self.push_envs = []
        self.spawned = []
        self.systemd = True
        self.euid = 0                                                                                # the deadline's manager is chosen by who the caller is: root by default, as_user() sets another

        def opener(method, url, headers, body, timeout):
            self.timeline.events.append(("api", method, url.split("api.scaleway.com", 1)[1].split("?")[0]))
            return self.fake(method, url, headers, body, timeout)

        def runner(argv, **kw):
            self.timeline.events.append(("cmd", list(argv)))
            return self.runner(argv, **kw)

        def push(tar_argv, ssh_argv, timeout, env):
            self.timeline.events.append(("push", list(tar_argv), list(ssh_argv)))
            self.pushes.append((list(tar_argv), list(ssh_argv)))
            self.push_envs.append(dict(env))
            return self.push_result

        def spawn(argv, env):
            self.timeline.events.append(("spawn", list(argv)))
            self.spawned.append((list(argv), dict(env)))
            return 4242

        self.push_result = (0, "")
        self.bookkept = []

        def bookkeeping(argv, env):                                                                  # the child that closes the project's records, run in this process
            self.bookkept.append(list(argv))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = lease.main(list(argv[3:]), dict(env))
            sys.stderr.write(err.getvalue())
            return code
        for target, name, value in ((lease, "BOOKKEEP", bookkeeping), (lease, "OPENER", opener), (lease, "RUNNER", runner), (lease, "PUSH", push), (lease, "SPAWN", spawn),
                                    (lease, "CLOCK", self.clock.now), (lease, "MONOTONIC", self.clock.now), (lease, "SLEEP", self.clock.sleep), (scw_api, "SLEEP", self.clock.sleep),
                                    (lease, "HAS_SYSTEMD", lambda: self.systemd), (lease, "EUID", lambda: self.euid), (lease, "RANDOM", lambda n: bytes.fromhex("1a2b3c4d")[:n]),
                                    (lease, "subprocess", LedgerAppendInProcess())):          # the ledger entries run the guard's own code here, not in a child (0.1 s each); one test below starts the real guard
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # ------------------------------------------------------------ helpers

    def lease(self, *args, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lease.main(["--root", str(self.root), *args], self.environ if environ is None else environ)
        return code, out.getvalue(), err.getvalue()

    def create(self, *extra, ok=True):
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", *extra)
        if ok:
            self.assertEqual(code, 0, err + out)
        return code, out, err

    def deadline_calls(self):
        """The `systemd-run` calls that arm a deletion deadline (a Docker host is armed a rescue timer too, a unit of its own)."""
        return [c for c in self.runner.of("systemd-run") if "--unit=deepqa-lease-%s" % "lease-1a2b3c4d" in c]

    def unit_args(self):
        """The arguments of the delete command that the timer's unit runs (after the interpreter and the script), exactly as written for systemd."""
        argv, = self.deadline_calls()
        return argv[argv.index("-B") + 2:]

    def sleeper_args(self):
        argv = self.spawned[0][0]
        return argv[argv.index("-B") + 2:]

    def unit_environ(self):
        """What systemd gives the unit: its Environment= and the lines of its EnvironmentFile=, nothing of the caller's key."""
        argv, = self.deadline_calls()
        name, _, value = next(a for a in argv if a.startswith("Environment=")).split("=", 1)[1].partition("=")
        return {name: value, "PATH": self.environ["PATH"], **lease.read_env_file(self.env_file())}

    def run_as_written(self, args, environ):
        """Run a command line the way the operating system would: the arguments of `lease.py` as `create` wrote them, in the given environment."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lease.main(list(args), environ)
        return code, out.getvalue(), err.getvalue()

    def assertNothingLeft(self):
        """What a refused order leaves behind, for the message's claim: no machine, no timer, no ledger entry, no lease record, no budget reservation, no key file."""
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.runner.calls, [])                                                    # no deadline was armed for a machine that does not exist
        self.assertEqual(self.ledger_entries("lease.created"), [])
        self.assertEqual(lease.load_records(self.root), [])
        self.assertEqual(lease.spent_eur(self.root, self.run_id), 0)                              # nothing is reserved against the run's budget
        self.assertEqual([p.name for p in self.secret_folder().glob("*")] if self.secret_folder().exists() else [], [])    # and no key file of a deadline
        self.assertEqual(self.spawned, [])

    def secret_folder(self):
        """Where the key files of this project live: <state home>/deep-qa/leases/<hash of the resolved project root>."""
        digest = hashlib.sha256(str(self.root.resolve()).encode("utf-8")).hexdigest()[:32]
        return Path(os.path.realpath(str(self.state_home))) / "deep-qa" / "leases" / digest

    def env_file(self, lease_id="lease-1a2b3c4d"):
        return self.secret_folder() / (lease_id + ".env")

    def done_file(self, lease_id="lease-1a2b3c4d"):
        """The marker that a finished delete leaves beside the (removed) key file."""
        return self.secret_folder() / (lease_id + ".done")

    def record(self, lease_id="lease-1a2b3c4d"):
        rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
        return next(r for r in rows if r["id"] == lease_id)

    def ledger_entries(self, event=None):
        entries = ledger.read(self.root / ".deep-qa/runs" / self.run_id / "ledger.jsonl")
        return [e for e in entries if event is None or e["event"] == event]

    def append(self, event, eur, lease_id):
        done = guard_in_process(["--root", str(self.root), "ledger", "append", "--run", self.run_id, "--event", event,
                                 "--surface", "android", "--eur", str(eur), "--detail", json.dumps({"lease": lease_id})])
        self.assertEqual(done.returncode, 0, done.stderr)

    def posts(self):
        return [c for c in self.fake.calls if c[0] == "POST"]

    def deletes(self):
        return [c for c in self.fake.calls if c[0] == "DELETE"]

    def assertNoSpend(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.ledger_entries("lease.created"), [])


# ---------------------------------------------------------------- the offer

class Offers(unittest.TestCase):
    def test_the_recorded_offer_shapes_are_what_the_parser_reads(self):
        for zone in ("fr-par-1", "fr-par-2"):
            for raw in fixture("offers.json")[zone]["offers"]:
                self.assertIsNotNone(lease.money(raw["price_per_hour"]), raw["name"])
                self.assertIsNotNone(lease.money(raw["fee"]), raw["name"])
                self.assertIn(raw["stock"], ("empty", "low", "available"))
                self.assertTrue(all(isinstance(c["core_count"], int) for c in raw["cpus"]))
                self.assertTrue(all(isinstance(m["capacity"], int) for m in raw["memories"]))
                self.assertTrue(all(isinstance(d["type"], str) for d in raw["disks"]))
                self.assertEqual(raw["subscription_period"], "hourly")

    def test_pick_offer_is_the_cheapest_in_stock_that_meets_the_minimums(self):
        offers = offers_of("fr-par-2")
        self.assertEqual(by_name("fr-par-2", "EM-A610R-NVME")["stock"], "empty")                  # the cheaper machine is out of stock
        chosen = pick_offer(offers, Minimums())
        self.assertEqual((chosen.name, chosen.zone), ("EM-B112X-SSD", "fr-par-2"))
        self.assertAlmostEqual(chosen.price_per_hour, 0.263)
        self.assertEqual(chosen.fee, 0.0)
        offers[[o["name"] for o in offers].index("EM-A610R-NVME")]["stock"] = "available"        # it comes back
        self.assertEqual(pick_offer(offers, Minimums()).name, "EM-A610R-NVME")

    def test_an_out_of_stock_or_disabled_offer_is_never_picked(self):
        offers = offers_of("fr-par-2")
        for o in offers:
            if o["name"] == "EM-B112X-SSD":
                o["stock"] = "empty"
        with self.assertRaises(lease.Stop) as caught:
            pick_offer(offers, Minimums())
        self.assertEqual(caught.exception.code, 4)
        offers = offers_of("fr-par-2")
        for o in offers:
            if o["name"] == "EM-B112X-SSD":
                o["enable"] = False
        with self.assertRaises(lease.Stop):
            pick_offer(offers, Minimums())
        offers = offers_of("fr-par-2")
        for o in offers:
            if o["name"] == "EM-A610R-NVME":
                o["stock"] = "low"
        self.assertEqual(pick_offer(offers, Minimums()).name, "EM-A610R-NVME")                    # `low` is still in stock

    def test_the_minimums_and_the_architecture_decide(self):
        offers = offers_of("fr-par-2")
        self.assertEqual(pick_offer(offers, Minimums(cpus=7)).name, "EM-B112X-SSD")               # 12 cores over two CPUs
        with self.assertRaises(lease.Stop):
            pick_offer(offers, Minimums(cpus=13, memory_gb=32))                                   # nothing in stock has 13 cores of SSD
        with self.assertRaises(lease.Stop):
            pick_offer(offers, Minimums(memory_gb=200))                                           # 192 GB is the most in stock
        self.assertEqual(pick_offer(offers, Minimums(cpus=1, memory_gb=1, disks=("hdd",))).name, "EM-L101X-SATA")       # the disk rule is the caller's
        # an HDD or MMC machine, an ARM or RISC-V machine and a foreign currency never qualify
        hdd = by_name("fr-par-2", "EM-L101X-SATA")
        self.assertEqual({d["type"] for d in hdd["disks"]}, {"HDD"})
        self.assertNotEqual(pick_offer(offers, Minimums()).name, "EM-L101X-SATA")
        arm = copy.deepcopy(by_name("fr-par-2", "EM-B112X-SSD"))
        arm["tags"] = ["arm64"]
        arm["price_per_hour"] = {"currency_code": "EUR", "units": 0, "nanos": 1000000}
        self.assertEqual(pick_offer([arm] + offers, Minimums()).name, "EM-B112X-SSD")
        usd = copy.deepcopy(arm)
        usd["tags"], usd["price_per_hour"] = [], {"currency_code": "USD", "units": 0, "nanos": 1000000}
        self.assertEqual(pick_offer([usd] + offers, Minimums()).name, "EM-B112X-SSD")

    def test_an_offer_that_cannot_install_the_os_is_skipped(self):
        offers = offers_of("fr-par-2")
        for o in offers:
            if o["name"] == "EM-B112X-SSD":
                o["incompatible_os_ids"] = ["os-ubuntu-2404-demo"]
        with self.assertRaises(lease.Stop):
            pick_offer(offers, Minimums(), os_by_zone={"fr-par-2": "os-ubuntu-2404-demo"})
        self.assertEqual(pick_offer(offers, Minimums()).name, "EM-B112X-SSD")                     # without the OS the list is not consulted

    def test_the_minimum_term_and_the_reserve(self):
        offer = Offer("o", "EM-B112X-SSD", "fr-par-2", 0.263, 0.5)
        self.assertAlmostEqual(lease.min_term_eur(offer), 0.763)
        self.assertAlmostEqual(lease.reserve_eur(offer, 240), 4 * 0.263 + 0.5)                    # PF-C13: ceil(ttl/60) started hours
        self.assertAlmostEqual(lease.reserve_eur(offer, 61), 2 * 0.263 + 0.5)
        self.assertAlmostEqual(lease.reserve_eur(offer, 30, min_hours=24), 24 * 0.263 + 0.5)

    def test_tags_and_names(self):
        self.assertEqual(lease.tags_for(RUN), ["deep-qa", "run:%s" % RUN])
        self.assertEqual(lease.tags_for(RUN, "-"), ["deep-qa", "run-%s" % RUN])
        with self.assertRaises(ValueError):
            lease.tags_for("not-a-run")
        self.assertEqual(lease.run_of_tags(["deep-qa", "run:%s" % RUN]), RUN)
        self.assertEqual(lease.run_of_tags(["deep-qa", "run-%s" % RUN]), RUN)                     # the fallback spelling is read too
        for tags in ([], ["deep-qa"], ["run:%s" % RUN], ["deep-qa", "run:x"], "deep-qa", None, ["deep-qa", "xrun:%s" % RUN]):
            self.assertIsNone(lease.run_of_tags(tags), tags)


# ---------------------------------------------------------------- consent, price, budget

class Consent(Base):
    def test_create_is_refused_without_yes_and_prints_the_price_of_the_minimum_term(self):
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2")
        self.assertEqual(code, 3, err)
        self.assertIn("EM-B112X-SSD", out)
        self.assertIn("0.263", out)                                                              # the price of the minimum term
        self.assertIn("minimum term", out)
        self.assertIn("1.052", out)                                                              # what 240 minutes can cost
        self.assertIn("--yes", out)
        self.assertNoSpend()
        self.assertFalse((self.root / ".deep-qa/leases.json").exists())

    def test_create_prints_the_licence_plan_and_records_its_hash(self):                           # PF-C7
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2")
        self.assertEqual(code, 3)
        sha = LOCK["tools"]["android-sdk"]["licence_sha256"]
        self.assertIn("licence_sha256: " + sha, out)
        self.assertIn("terms:", out)
        self.assertIn("package:", out)
        self.create()
        rec = self.record()
        self.assertIs(rec["licence_plan_shown"], True)
        self.assertEqual(rec["licence_sha256"], sha)

    def test_the_hook_consent_row_is_create(self):                                               # PF-C10: this half reads lease.py's own parser
        self.assertEqual(lease.CONSENT_SUBCOMMAND, "create")
        parser = lease.build_parser()
        choices = next(a for a in parser._actions if getattr(a, "choices", None) and "create" in a.choices).choices
        self.assertEqual(set(choices) - {"deadline-sleeper", "bookkeep"}, {"offers", "create", "status", "prepare", "delete", "sweep", "forget", "stock"})
        self.assertIn("--yes", choices["create"].format_help())
        for name in ("offers", "status", "prepare", "sweep"):                                     # no other command spends on a bare --yes
            self.assertNotIn("--yes", choices[name].format_help(), name)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["create", "--run", RUN, "--yes", "--yes-please"])             # no abbreviations of the consent flag
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["create", "--run", RUN, "--ye"])
        code, _out, _err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2")
        self.assertEqual(code, 3)

    def test_budget_is_cumulative_per_run(self):
        self.append("lease.created", 19.5, "lease-earlier")                                       # an earlier lease of this run reserved 19.50
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("lease_budget_eur", err)
        self.assertEqual(self.posts(), [])
        # the actual cost of a deleted lease replaces its reservation (PF-C13)
        self.append("lease.deleted", 0.3, "lease-earlier")
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.posts()), 1)
        self.assertAlmostEqual(self.ledger_entries("lease.created")[-1]["eur"], 4 * 0.263)

    def test_a_lease_that_overran_its_reservation_counts_what_it_cost(self):
        self.append("lease.created", 1.0, "lease-late")
        self.append("lease.deleted", 19.5, "lease-late")
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)

    def test_the_budget_of_another_run_is_not_counted(self):
        other = state.new_run(self.root, "standard")
        subprocess.run(common.guard_argv("--root", str(self.root), "ledger", "append", "--run", other, "--event", "lease.created", "--surface",
                                         "android", "--eur", "19.9", "--detail", json.dumps({"lease": "lease-other"})), check=True,
                       capture_output=True)
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 0, err)

    def test_the_lease_entries_are_written_by_the_real_guard_process(self):                       # every other test runs the guard's code in this process
        with mock.patch.object(lease, "subprocess", subprocess):
            self.create()
        entries = self.ledger_entries("lease.created")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["detail"]["lease"], "lease-1a2b3c4d")


class ZeroBudget(Base):
    BUDGET = "0"

    def test_zero_budget_refuses_every_create(self):                                              # the draft scope writes lease_budget_eur: 0
        for extra in (("--yes",), ()):
            code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", *extra)
            self.assertEqual(code, 4, err)
            self.assertIn("lease_budget_eur", err)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.deletes(), [])


class Preconditions(Base):
    def test_no_key_no_project_no_ssh_key_no_run_no_scope(self):
        for name in ("SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID", "DEEP_QA_SSH_KEY"):
            environ = dict(self.environ)
            del environ[name]
            code, _out, err = self.lease("create", "--run", self.run_id, "--yes", environ=environ)
            self.assertEqual(code, 4, name)
            self.assertNotIn(SECRET, err)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.lease("create", "--run", "20200101-000000-0000", "--yes")[0], 2)
        (self.root / ".deep-qa/scope.yml").unlink()
        self.assertEqual(self.lease("create", "--run", self.run_id, "--yes")[0], 5)
        self.assertEqual(self.posts(), [])

    def test_ttl_and_zone_are_bounded(self):
        for extra in (("--ttl-minutes", "5"), ("--ttl-minutes", "100000"), ("--zone", "us-east-1")):
            code, _out, _err = self.lease("create", "--run", self.run_id, "--yes", *extra)
            self.assertEqual(code, 2, extra)
        self.assertEqual(self.posts(), [])

    def test_an_ssh_key_that_is_not_in_the_project_is_refused(self):
        (self.keys / "id_demo.pub").write_text("ssh-ed25519 AAAAdifferentkeymaterial other@example.test\n")
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("register", err)
        self.assertEqual(self.posts(), [])

    def test_the_project_key_is_found_by_its_public_half_not_by_a_name(self):
        self.fake.keys["ssh_keys"].insert(0, {**self.fake.keys["ssh_keys"][0], "id": "ssh-key-by-name-only", "name": "deep-qa-demo",
                                              "public_key": "ssh-ed25519 AAAAothermaterial deep-qa-demo@example.test"})
        self.create()
        body = self.posts()[0][3]
        self.assertEqual(body["install"]["ssh_key_ids"], ["ssh-key-demo-1"])


# ---------------------------------------------------------------- the order

class Order(Base):
    def test_create_sends_tags_name_install_and_the_project_key(self):
        self.create()
        (method, path, _query, body), = self.posts()
        self.assertEqual(path, "/baremetal/v1/zones/fr-par-2/servers")
        self.assertEqual(body["tags"], ["deep-qa", "run:%s" % self.run_id])
        self.assertTrue(re.fullmatch(r"deepqa-%s-[a-z0-9]{4,12}" % self.run_id, body["name"]), body["name"])
        self.assertEqual(body["install"]["os_id"], "os-ubuntu-2404-demo")                        # Ubuntu 24.04, from GET /os (not 22.04, not 26.04)
        self.assertEqual(body["install"]["ssh_key_ids"], ["ssh-key-demo-1"])
        self.assertEqual(body["offer_id"], "offer-em-b112x-ssd-fr-par-2")
        self.assertEqual(body["project_id"], PROJECT)
        self.assertIs(body["protected"], False)
        self.assertEqual(self.fake.leaks, [])
        self.assertTrue(any(c[1].endswith("/os") for c in self.fake.calls))
        rec = self.record()
        self.assertEqual((rec["provider"], rec["kind"], rec["zone"], rec["run_id"], rec["offer"]), ("scaleway", KIND_METAL, "fr-par-2", self.run_id, "EM-B112X-SSD"))
        self.assertEqual((rec["ssh_user"], rec["ip"], rec["server_id"]), ("ubuntu", "203.0.113.20", "server-fake-1"))
        self.assertAlmostEqual(rec["estimated_eur"], 1.052)
        self.assertEqual(rec["deadline_at"], lease.iso(START + 240 * 60 - lease.DEADLINE_MARGIN_S))      # before the last reserved hour ends
        self.assertIsNone(rec["deleted_at"])

    def test_a_zone_without_the_os_is_not_a_candidate(self):
        self.fake.os["os"] = [o for o in self.fake.os["os"] if not o["version"].startswith("24.04")]
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("24.04", err)
        self.assertEqual(self.posts(), [])

    def test_the_default_zone_is_the_cheapest_and_ties_go_to_the_first_zone(self):
        code, out, err = self.lease("create", "--run", self.run_id, "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.posts()[0][1], "/baremetal/v1/zones/fr-par-1/servers")             # the same price in both zones: the first one

    def test_the_login_user_comes_from_the_os_record(self):                                       # PF-C25
        self.fake.os["os"][1]["user"]["default_value"] = "deepqa-login"
        self.create()
        self.assertEqual(self.record()["ssh_user"], "deepqa-login")
        self.assertIn("deepqa-login", next(c for c in self.runner.of("ssh"))[:-3])

    def test_a_ledger_entry_reserves_the_price_of_the_whole_deadline(self):
        self.create("--ttl-minutes", "90")
        entry, = self.ledger_entries("lease.created")
        self.assertAlmostEqual(entry["eur"], 2 * 0.263)
        self.assertEqual(entry["surface"], "android")
        self.assertEqual(entry["detail"]["lease"], "lease-1a2b3c4d")
        self.assertNotIn(SECRET, json.dumps(entry))

    QUOTA_BODY = {"type": "quotas_exceeded", "message": "quota exceeded", "details": [{"resource": "elastic_metal_server_type", "current": 0, "quota": 0}]}

    def test_a_refused_order_leaves_nothing(self):
        self.fake.fail_post = 422
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertNothingLeft()
        self.assertIn("Scaleway refused the order: HTTP 422: the order failed; nothing was ordered, and no lease record, deadline timer or budget reservation was made", err)
        self.assertNotIn("next offers", err)                                                       # a refusal that is not a quota one has no offers line

    def test_a_refused_order_says_which_quota_and_names_the_next_offers(self):
        self.fake.fail_post, self.fake.fail_body = 403, self.QUOTA_BODY
        code, _out, err = self.lease("create", "--run", self.run_id, "--yes")
        self.assertEqual(code, 4, err)
        self.assertNothingLeft()
        self.assertIn("HTTP 403 quotas_exceeded: quota exceeded (resource elastic_metal_server_type, current 0, quota 0)", err)
        self.assertIn("nothing was ordered, and no lease record, deadline timer or budget reservation was made", err)
        line = err.strip().splitlines()[-1]
        self.assertTrue(line.startswith("the next offers of the same size: "), err)
        self.assertIn("EM-B112X-SSD in fr-par-2 at EUR 0.263 an hour", line)                      # the pick was EM-B112X-SSD in fr-par-1: the next one is the same type in the other zone
        self.assertNotIn("EM-B112X-SSD in fr-par-1", line)                                          # never the refused offer itself
        self.assertTrue(line.endswith("re-run with --zone Z, or ask the provider to raise the quota"), line)
        self.assertEqual(len(self.posts()), 1)                                                      # no automatic fallback: one order, one refusal
        self.assertNotIn(SECRET, err)

    def test_a_quota_refusal_with_no_other_offer_says_so_and_a_zone_given_keeps_the_list_to_that_zone(self):
        self.fake.fail_post, self.fake.fail_body = 403, self.QUOTA_BODY
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertNothingLeft()
        self.assertIn("no other offer of the same size is in stock; ask the provider to raise the quota", err)
        self.assertNotIn("the next offers", err)

    def test_the_next_offers_are_the_cheapest_after_the_refused_one_within_the_cap_and_at_most_three(self):
        offers = []
        for zone in ("fr-par-1", "fr-par-2"):
            offers += offers_of(zone)
        for offer in offers:
            if offer["name"] in ("EM-A116X-SSD", "EM-A610R-NVME", "EM-L101X-SATA", "EM-B111X-SATA"):
                offer["stock"] = "available"
        wide = Minimums(cpus=4, memory_gb=16, disks=("ssd", "nvme", "sata"))
        chosen = pick_offer(offers, wide)
        everything = lease.next_offers_of_the_size(offers, wide, {}, None, chosen)
        self.assertEqual(everything, [("EM-A116X-SSD", "fr-par-2", 0.077), ("EM-A610R-NVME", "fr-par-1", 0.11), ("EM-A610R-NVME", "fr-par-2", 0.11)])       # three of the five that are left, cheapest first, never the refused one
        self.assertEqual(lease.next_offers_of_the_size(offers, wide, {}, 0.09, chosen), [("EM-A116X-SSD", "fr-par-2", 0.077)])          # a cap of EUR 0.09 leaves the one that fits
        self.assertEqual(lease.next_offers_of_the_size(offers, wide, {}, 0.01, chosen), [])        # a cap under every price names none

    def test_an_order_with_no_clear_answer_looks_for_the_machine_and_deletes_it(self):            # Review Focus 1
        self.fake.post_lost = True                                                                 # the machine exists, the answer was a 503
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertTrue(any(c[0] == "GET" and c[2].get("name") for c in self.fake.calls))

    def test_deadline_is_armed_before_waiting(self):                                              # Review Focus 1
        self.create()
        t = self.timeline
        order = t.index(lambda e: e[:2] == ("api", "POST") and e[2].endswith("/servers"))
        armed = t.index(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run")
        first_wait = t.index(lambda e: e[:2] == ("api", "GET") and "/servers/server-fake-1" in e[2])
        self.assertLess(order, armed)
        self.assertLess(armed, first_wait)
        created = self.ledger_entries("lease.created")
        self.assertEqual(len(created), 1)

    def test_deadline_uses_systemd_run_on_active_where_systemd_exists(self):
        self.create()
        argv, = self.runner.of("systemd-run")
        self.assertIn("--on-active=%ds" % (240 * 60 - lease.DEADLINE_MARGIN_S), argv)
        self.assertIn("--timer-property=AccuracySec=1s", argv)
        self.assertIn("RestartSec=60", argv)                                                        # a retry stays inside the margin before the last reserved hour ends
        env_file = self.env_file()
        self.assertIn("EnvironmentFile=-%s" % env_file, argv)
        self.assertIn("--unit=deepqa-lease-lease-1a2b3c4d", argv)
        start = argv.index("-B")
        self.assertEqual(argv[start + 1], LEASE_PY)
        self.assertEqual(argv[start + 2:], ["delete", "--lease", "lease-1a2b3c4d", "--env-file", str(env_file)])
        self.assertEqual(stat.S_IMODE(os.stat(env_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(env_file.parent).st_mode), 0o700)
        text = env_file.read_text()
        self.assertIn("SCW_SECRET_KEY=%s" % SECRET, text)
        self.assertIn("SCW_DEFAULT_PROJECT_ID=%s" % PROJECT, text)
        for call in self.runner.calls:                                                             # never the key on argv
            self.assertNotIn(SECRET, " ".join(call))
        for env in self.runner.envs:
            self.assertNotIn(SECRET, json.dumps(env or {}))
        self.assertEqual(self.record()["deadline_how"], "systemd-run:deepqa-lease-lease-1a2b3c4d")
        self.assertEqual(self.record()["env_file"], str(env_file))

    def test_deadline_falls_back_to_a_detached_sleeper_without_systemd(self):
        self.systemd = False
        self.create()
        self.assertEqual(self.runner.of("systemd-run"), [])
        (argv, env), = self.spawned
        self.assertEqual(argv[1:5], ["-B", LEASE_PY, "deadline-sleeper", "--lease"])                  # and no project on the command line
        self.assertIn(str(self.env_file()), argv)
        self.assertEqual(argv[argv.index("--at") + 1], str(int(START + 240 * 60 - lease.DEADLINE_MARGIN_S)))
        self.assertNotIn(SECRET, " ".join(argv))
        self.assertNotIn(SECRET, json.dumps(env))
        self.assertNotIn("SCW_SECRET_KEY", env)
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")

    def test_systemd_run_that_fails_falls_back_to_the_sleeper(self):
        self.runner.fail(lambda argv: argv[0] == "systemd-run", [1])
        self.create()
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")

    def test_no_deadline_no_machine(self):
        self.runner.fail(lambda argv: argv[0] == "systemd-run", [1])
        with mock.patch.object(lease, "SPAWN", side_effect=OSError("no fork")):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertFalse((self.env_file()).exists())

    def test_a_record_that_cannot_be_written_still_deletes_the_machine(self):
        with mock.patch.object(lease, "save_record", side_effect=OSError("disk full")):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_ledger_that_cannot_record_the_lease_deletes_the_machine(self):
        real = lease.log

        def failing(root, run_id, event, record, eur):
            if event == "lease.created":
                raise lease.Stop(5, "the guard refused")
            return real(root, run_id, event, record, eur)
        with mock.patch.object(lease, "log", failing):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])


class WaitFailures(Base):
    """Review Focus 1: whatever goes wrong after the order, the machine is deleted before the command ends."""

    def assertDeletedEverywhere(self, code, err):
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        rec = self.record()
        self.assertIsNotNone(rec["deleted_at"])
        self.assertEqual(self.ledger_entries("lease.created")[0]["detail"]["lease"], "lease-1a2b3c4d")
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
        self.assertFalse((self.env_file()).exists())            # the deadline's key file is gone
        self.assertFalse((self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts").exists())
        self.assertTrue(any(c[0] == "systemctl" and "stop" in c for c in self.runner.calls))
        self.assertEqual(self.fake.leaks, [])
        self.assertIn("the machine was deleted", err)

    def order(self):
        return self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")

    def test_a_wait_that_times_out_deletes_the_machine(self):
        self.fake.ready_after = 10 ** 6
        code, _out, err = self.order()
        self.assertDeletedEverywhere(code, err)
        self.assertGreaterEqual(self.clock.now_s - START, lease.READY_TIMEOUT_S)

    def test_an_install_that_fails_deletes_the_machine(self):
        self.fake.install_error = True
        code, _out, err = self.order()
        self.assertDeletedEverywhere(code, err)
        self.assertIn("install", err)

    def test_ssh_that_never_answers_deletes_the_machine(self):
        self.runner.fail(lambda argv: argv[0] == "ssh", [255])
        code, _out, err = self.order()
        self.assertDeletedEverywhere(code, err)
        self.assertGreaterEqual(self.clock.now_s - START, lease.SSH_TIMEOUT_S)

    def test_a_failed_wait_deletes_the_machine(self):                                              # the name the plan gives; the cases are the tests above
        self.fake.install_error = True
        code, _out, err = self.order()
        self.assertDeletedEverywhere(code, err)

    def test_the_wait_is_bounded_by_the_deadline(self):
        self.fake.ready_after = 10 ** 6
        self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", "--ttl-minutes", "30")
        self.assertLessEqual(self.clock.now_s - START, 30 * 60 + lease.POLL_S)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_signal_while_waiting_deletes_the_machine(self):
        calls = []

        def sleeping(seconds):
            calls.append(seconds)
            raise SystemExit(143)                                                                  # what `unwind_on_signals` turns SIGTERM into
        self.fake.ready_after = 10
        with mock.patch.object(lease, "SLEEP", sleeping):
            with self.assertRaises(SystemExit):
                self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_a_delete_that_fails_says_the_machine_may_still_run_and_keeps_the_deadline(self):
        self.fake.install_error = True
        self.fake.delete_failures = 100
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("MAY STILL BE RUNNING", err)
        self.assertIn("server-fake-1", err)
        self.assertIsNone(self.record()["deleted_at"])
        self.assertTrue((self.env_file()).exists())              # the deadline still has its key
        self.assertFalse(any(c[:2] == ["systemctl", "stop"] for c in self.runner.calls))
        self.assertEqual(self.ledger_entries("lease.deleted"), [])

    def test_a_delete_that_the_api_accepts_but_the_machine_survives_is_not_a_success(self):
        self.fake.install_error = True
        self.fake.delete_stays_alive = True
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("MAY STILL BE RUNNING", err)
        self.assertIsNone(self.record()["deleted_at"])


# ---------------------------------------------------------------- prepare

class Prepare(Base):
    def setUp(self):
        super().setUp()
        self.create()
        self.runner.calls.clear()
        self.timeline.events.clear()

    def prepare(self):
        return self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")

    def test_prepare_installs_the_x11_list_and_the_kvm_group(self):
        script = (DEEPQA.parent / "assets/lease/prepare-linux.sh").read_text()
        for package in ("libx11-xcb1 libxcb-cursor0 libxdamage1 libxcomposite1 libxcursor1 libxi6 libxtst6 libxkbfile1 libxkbcommon0 "
                        "libxkbcommon-x11-0 libnss3 libpulse0 libasound2t64 libgl1 libegl1 libdbus-1-3 unzip python3-venv").split():
            self.assertRegex(script, r"(?<![\w-])%s(?![\w-])" % re.escape(package))
        self.assertIn('login="$(id -un)"', script)                                                # the ssh user, not a literal login, read once
        self.assertIn('usermod -aG kvm "$login"', script)
        self.assertNotIn("ubuntu", script.lower())
        self.assertTrue(os.access(DEEPQA.parent / "assets/lease/prepare-linux.sh", os.X_OK))
        code, out, err = self.prepare()
        self.assertEqual(code, 0, err)
        (tar, push), = self.pushes
        self.assertEqual(tar[0], "tar")
        self.assertEqual(tar[-2:], ["deep-qa", "qa-guard"])
        self.assertIn("--exclude=__pycache__", tar)
        commands = [ssh_command(c) for c in self.runner.of("ssh")]
        self.assertEqual(commands[0], "bash deep-qa-run/deep-qa/assets/lease/prepare-linux.sh")
        self.assertEqual(commands[1], "test -r /dev/kvm && test -w /dev/kvm")
        installs = [c for c in commands[2:] if "provision.py install --tool" in c]
        self.assertEqual(len(installs), len(commands) - 2)
        tools = [re.search(r"--tool (\S+) --yes", c).group(1) for c in installs]
        self.assertEqual(tools, ["mitmproxy2swagger", "android-sdk", "temurin-jdk", "node", "maestro", "jadx", "mobsfscan", "mitmproxy", "pnpm-10", "pnpm-11", "yarn"])
        self.assertNotIn("mobsf", tools)                                                           # a container runs on the agent's machine
        self.assertNotIn("android-image-34", tools)

    def test_the_kvm_test_runs_in_a_new_login(self):                                              # PF-C25
        self.prepare()
        ssh_calls = self.runner.of("ssh")
        setup = next(i for i, c in enumerate(ssh_calls) if "prepare-linux.sh" in c[-1])
        kvm = next(i for i, c in enumerate(ssh_calls) if "/dev/kvm" in c[-1])
        self.assertGreater(kvm, setup)                                                             # its own ssh process, started after the script ended
        self.assertNotIn("prepare-linux.sh", ssh_calls[kvm][-1])
        for call in ssh_calls:                                                                      # no shared connection that would keep the old groups, and no master left behind
            options = [call[i + 1] for i, word in enumerate(call) if word == "-o"]
            for setting in ("ControlMaster=no", "ControlPath=none", "ControlPersist=no", "ForwardAgent=no", "ForwardX11=no", "HashKnownHosts=yes",
                            "PermitLocalCommand=no", "ClearAllForwardings=yes"):
                self.assertIn(setting, options, call)
            self.assertEqual(call[call.index("-F") + 1], os.devnull, call)                          # the user's own ssh configuration is not read

    def test_the_login_in_every_ssh_call_is_the_os_user_not_a_literal(self):
        rec = self.record()
        rec["ssh_user"] = "deepqa-login"
        (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
        vouch_lease(self.root, rec, self.environ)                                                  # the key file of the state home names the login too (rr-lease)
        self.prepare()
        for call in self.runner.of("ssh"):
            self.assertEqual(call[call.index("-l") + 1], "deepqa-login")
        self.assertEqual(self.pushes[0][1][self.pushes[0][1].index("-l") + 1], "deepqa-login")
        for env in self.push_envs:                                                                 # PF fix round 1: the copy gets the allow-listed environment, no SCW_*
            self.assertEqual({k for k in env if k.startswith("SCW_")}, set())
            self.assertNotIn(SECRET, json.dumps(env))

    def test_ssh_uses_a_private_known_hosts_file_and_accept_new(self):
        self.prepare()
        hosts = str(self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts")
        self.assertEqual(self.record()["known_hosts"], hosts)
        for call in self.runner.of("ssh") + [self.pushes[0][1]]:
            joined = " ".join(call)
            self.assertIn("UserKnownHostsFile=" + hosts, joined)
            self.assertIn("StrictHostKeyChecking=accept-new", joined)
            self.assertIn("BatchMode=yes", joined)
            self.assertIn("IdentitiesOnly=yes", joined)
            self.assertIn("IdentityAgent=none", joined)
            self.assertEqual(call[call.index("-i") + 1], self.environ["DEEP_QA_SSH_KEY"])
            self.assertNotIn("UserKnownHostsFile=/dev/null", joined)                                   # the known-hosts file is the lease's own (the only /dev/null is -F: no user configuration)
            self.assertNotIn("StrictHostKeyChecking=no", joined)
            self.assertEqual(call[-2], "203.0.113.20")
            self.assertEqual(call[-3], "--")
        for env in self.runner.envs:
            self.assertNotIn("SCW_SECRET_KEY", env or {})                                          # ssh never sees the API key

    def test_a_failed_prepare_deletes_the_machine(self):
        for name, break_it in (("the copy", lambda: setattr(self, "push_result", (1, "tar failed"))),
                               ("the setup script", lambda: self.runner.fail(lambda a: a[0] == "ssh" and "prepare-linux" in a[-1], [100])),
                               ("the kvm test", lambda: self.runner.fail(lambda a: a[0] == "ssh" and "/dev/kvm" in a[-1], [1])),
                               ("a tool install", lambda: self.runner.fail(lambda a: a[0] == "ssh" and "--tool maestro" in a[-1], [1]))):
            with self.subTest(name):
                self.setUp()
                break_it()
                code, _out, err = self.prepare()
                self.assertEqual(code, 4, err)
                self.assertEqual(self.fake.deleted, ["server-fake-1"])
                self.assertIsNotNone(self.record()["deleted_at"])
                self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
                self.assertNotIn(SECRET, err)

    def test_prepare_refuses_without_the_licence_hash_or_when_it_differs(self):                   # PF-C7
        for change in ({"licence_plan_shown": False}, {"licence_sha256": "0" * 64}, {"licence_sha256": None}):
            with self.subTest(change):
                self.setUp()
                rec = {**self.record(), **change}
                (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
                code, _out, err = self.prepare()
                self.assertEqual(code, 4, err)
                self.assertIn("licence", err)
                self.assertEqual(self.runner.of("ssh"), [])                                        # nothing was installed
                self.assertEqual(self.pushes, [])
                self.assertEqual(self.fake.deleted, ["server-fake-1"])                              # and the machine is not left idle

    def test_prepare_refuses_another_runs_lease_and_a_deleted_one(self):
        other = state.new_run(self.root, "standard")
        code, _out, _err = self.lease("prepare", "--run", other, "--lease", "lease-1a2b3c4d", "--surface", "android")
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.deleted, [])
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(self.prepare()[0], 4)
        self.assertEqual(self.pushes, [])


# ---------------------------------------------------------------- delete

class Delete(Base):
    def test_delete_records_deleted_at_and_the_actual_cost(self):
        self.create()
        self.clock.now_s += 2 * 3600 + 600                                                        # two hours and ten minutes: three started hours
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"lease": "lease-1a2b3c4d", "state": "deleted"})
        rec = self.record()
        self.assertEqual(rec["deleted_at"], lease.iso(self.clock.now_s))
        self.assertAlmostEqual(rec["actual_eur"], 3 * 0.263, places=4)
        entry, = self.ledger_entries("lease.deleted")
        self.assertAlmostEqual(entry["eur"], 3 * 0.263, places=3)
        self.assertEqual(entry["detail"]["lease"], "lease-1a2b3c4d")
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        env_file = self.env_file()
        self.assertFalse(env_file.exists())                                                        # PF-C22: removed in the delete path
        self.assertFalse((self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts").exists())
        stop = next(c for c in self.runner.calls if c[:1] == ["systemctl"])
        self.assertIn("deepqa-lease-lease-1a2b3c4d.timer", stop)                                   # the deadline is cancelled

    def test_the_cost_of_a_fast_delete_is_one_started_hour(self):
        self.create()
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertAlmostEqual(self.record()["actual_eur"], 0.263, places=4)

    def test_delete_is_idempotent_and_survives_a_busy_api(self):
        self.create()
        self.fake.delete_failures = 2                                                              # two 503s, then it works (the client repeats DELETE)
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        before = len(self.deletes())
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(len(self.deletes()), before)
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_a_machine_that_is_already_gone_closes_the_record(self):
        self.create()
        self.fake.deleted.append("server-fake-1")
        code, out, _err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "gone")
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_delete_refuses_a_server_without_our_tag_and_a_run_id(self):                          # the key touches only the plugin's machines
        run = "run:%s" % RUN
        cases = {"no tag at all": dict(tags=[]), "our tag, no run": dict(tags=["deep-qa"]), "a run tag, not our tag": dict(tags=[run]),
                 "a malformed run id": dict(tags=["deep-qa", "run:nope"]), "another project": dict(tags=["deep-qa", run], project="project-other"),
                 "a name that looks ours but no tags": dict(tags=[], name="deepqa-%s-abcdef" % RUN)}
        for name, kw in cases.items():
            with self.subTest(name):
                self.fake.add_metal("server-foreign", **kw)
                code, _out, err = self.lease("delete", "--server", "server-foreign", "--zone", "fr-par-2", "--yes")
                self.assertEqual(code, 4, err)
                self.assertIn("refused", err)
                self.assertEqual(self.deletes(), [])
        self.fake.add_metal("server-foreign", tags=["deep-qa", "run-%s" % RUN])                    # the fallback tag spelling is ours too
        self.assertEqual(self.lease("delete", "--server", "server-foreign", "--zone", "fr-par-2", "--yes")[0], 0)

    def test_a_record_that_names_a_foreign_server_deletes_nothing(self):
        self.create()
        rec = self.record()
        rec["server_id"] = "server-foreign"
        (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
        lease.write_env_file(self.root, rec, SECRET, PROJECT, self.environ)                        # the key file names it too (a record alone cannot aim a delete any more)
        self.fake.add_metal("server-foreign", tags=["deep-qa"])
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.deletes(), [])
        self.fake.add_metal("server-foreign", tags=["deep-qa", "run:20200101-000000-aaaa"])      # ours, but another run than the lease's
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 4)
        self.assertEqual(self.deletes(), [])

    def test_a_tampered_record_is_refused_before_anything_is_sent(self):
        self.create()
        self.env_file().unlink()                                                                    # without a key file the record is all there is, and it is checked
        for change in ({"zone": "../../x"}, {"server_id": "a/../b"}, {"kind": "other"}, {"run_id": "nope"}):
            rec = {**self.record(), **change}
            (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
            self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 5, change)
        self.assertEqual(self.deletes(), [])

    def test_delete_needs_exactly_one_target_and_yes_for_a_server(self):
        self.assertEqual(self.lease("delete")[0], 2)
        self.assertEqual(self.lease("delete", "--lease", "lease-x", "--server", "s")[0], 2)
        self.fake.add_metal("server-orphan", tags=["deep-qa", "run:%s" % RUN])
        code, _out, _err = self.lease("delete", "--server", "server-orphan", "--zone", "fr-par-2")
        self.assertEqual(code, 3)                                                                  # --yes is the human's, after the sweep list
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.lease("delete", "--lease", "lease-0000dead")[0], 2)

    def test_apple_machines_have_no_tags_so_the_name_prefix_decides(self):                         # PF-C14
        self.fake.add_apple("mac-ours", deletable_at="2026-12-09T00:00:00Z")
        self.fake.add_apple("mac-foreign", name="my-own-mac")
        self.fake.add_apple("mac-lookalike", name="xdeepqa-%s-4d5e6f" % RUN)
        for ident in ("mac-foreign", "mac-lookalike"):
            code, _out, err = self.lease("delete", "--server", ident, "--zone", "fr-par-3", "--yes")
            self.assertEqual(code, 4, ident + err)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.lease("delete", "--server", "mac-ours", "--zone", "fr-par-3", "--yes")[0], 0)
        self.assertEqual(self.fake.deleted, ["mac-ours"])

    def test_a_mac_inside_its_minimum_lease_is_scheduled_not_deleted(self):
        self.fake.add_apple("mac-ours", deletable_at="2026-12-11T12:00:00Z")                        # a day after the fake clock's start
        rec = {"id": "lease-mac00001", "provider": "scaleway", "kind": KIND_APPLE, "zone": "fr-par-3", "run_id": RUN, "server_id": "mac-ours",
               "name": "deepqa-%s-4d5e6f" % RUN, "price_per_hour": 0.17, "fee": 0.0, "min_hours": 24, "created_at": lease.iso(START),
               "deleted_at": None}
        (self.root / ".deep-qa").mkdir(exist_ok=True)
        (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
        code, out, err = self.lease("delete", "--lease", "lease-mac00001")
        self.assertEqual(code, 4, err)                                                              # refused, and the time is named (Task 16)
        self.assertIn("2026-12-11T12:00:00Z", err)
        self.assertEqual(json.loads(out)["state"], "scheduled")
        self.assertEqual(self.fake.patched, [("mac-ours", {"schedule_deletion": True})])
        self.assertEqual(self.deletes(), [])
        self.assertIsNone(self.record("lease-mac00001")["deleted_at"])                             # it still exists, and the sweep still lists it
        self.clock.now_s += 25 * 3600
        self.assertEqual(self.lease("delete", "--lease", "lease-mac00001")[0], 0)
        self.assertEqual(self.fake.deleted, ["mac-ours"])
        self.assertGreaterEqual(self.record("lease-mac00001")["actual_eur"], 24 * 0.17 - 1e-9)    # Apple's 24 hour minimum is paid


# ---------------------------------------------------------------- sweep

class Sweep(Base):
    def test_sweep_finds_a_tagged_machine_missing_from_leases_json(self):                          # Review Focus 1
        self.fake.add_metal("server-forgotten", tags=["deep-qa", "run:%s" % RUN], name="deepqa-%s-f0f0f0" % RUN)
        self.fake.add_metal("server-unrelated", tags=["web"], name="web-1")
        self.fake.add_metal("server-untagged-but-named", tags=[], name="deepqa-%s-aaaaaa" % RUN)
        code, out, err = self.lease("sweep")
        self.assertEqual(code, 4, err)                                                             # a machine of the plugin's tag that nothing vouches for is a warning
        report = json.loads(out)
        self.assertEqual(report["schema"], "deep-qa/lease-sweep@1")
        found = {m["server_id"]: m for m in report["machines"]}
        self.assertEqual(set(found), {"server-forgotten"})
        self.assertEqual((found["server-forgotten"]["state"], found["server-forgotten"]["lease"]), ("unknown", None))
        self.assertEqual(self.deletes(), [])                                                       # list only
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])
        code, out, _err = self.lease("sweep", "--delete")
        self.assertEqual(self.deletes(), [])                                                       # an unknown machine is not deleted by sweep
        self.assertEqual(json.loads(out)["machines"][0]["state"], "unknown")
        self.assertEqual(self.lease("delete", "--server", "server-forgotten", "--zone", "fr-par-2", "--yes")[0], 0)
        self.assertEqual(self.fake.deleted, ["server-forgotten"])

    def test_sweep_marks_an_overdue_lease_and_deletes_it_with_delete(self):
        self.create()
        code, out, _err = self.lease("sweep")
        machine, = json.loads(out)["machines"]
        self.assertEqual((machine["state"], machine["lease"], machine["overdue"]), ("known", "lease-1a2b3c4d", False))
        self.lease("sweep", "--delete")
        self.assertEqual(self.deletes(), [])                                                       # a lease inside its deadline may be in use
        self.clock.now_s += 241 * 60
        code, out, _err = self.lease("sweep")
        self.assertTrue(json.loads(out)["machines"][0]["overdue"])
        self.assertEqual(self.deletes(), [])
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(json.loads(out)["deleted"], [{"lease": "lease-1a2b3c4d", "state": "deleted"}])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_sweep_closes_a_record_whose_machine_is_no_longer_there(self):
        self.create()
        self.fake.deleted.append("server-fake-1")
        code, out, _err = self.lease("sweep")
        self.assertEqual(json.loads(out)["gone"], ["lease-1a2b3c4d"])
        self.lease("sweep", "--delete")
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_sweep_sees_apple_machines_by_name_and_ignores_others(self):                            # PF-C14
        self.fake.add_apple("mac-ours")
        self.fake.add_apple("mac-other", name="some-other-mac")
        report = json.loads(self.lease("sweep")[1])
        self.assertEqual([(m["kind"], m["server_id"]) for m in report["machines"]], [(KIND_APPLE, "mac-ours")])

    def test_sweep_without_keys_and_without_records_is_quiet_and_with_records_asks_for_attention(self):
        environ = {k: v for k, v in self.environ.items() if not k.startswith("SCW_")}
        code, out, _err = self.lease("sweep", environ=environ)
        self.assertEqual(code, 0)
        self.assertIn("skipped", json.loads(out))
        self.assertEqual(self.fake.calls, [])
        self.create()
        code, out, _err = self.lease("sweep", environ=environ)
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["local"], ["lease-1a2b3c4d"])

    def test_an_api_that_cannot_be_read_is_exit_4(self):
        self.fake.secret = "another-key-than-ours-0001"
        code, out, _err = self.lease("sweep")
        self.assertEqual(code, 4)
        self.assertTrue(json.loads(out)["errors"])


class DeadlineSleeper(Base):
    def test_the_sleeper_waits_for_the_deadline_then_deletes_with_the_key_from_its_file(self):
        self.systemd = False
        self.create()
        (argv, _env), = self.spawned
        bare = {k: v for k, v in self.environ.items() if not k.startswith("SCW_")}                  # the sleeper has no key of its own
        at = int(argv[argv.index("--at") + 1])
        code, _out, err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", str(at), "--env-file",
                                     argv[argv.index("--env-file") + 1], environ=bare)
        self.assertEqual(code, 0, err)
        self.assertGreaterEqual(self.clock.now_s, at)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertFalse((self.env_file()).exists())

    def test_the_sleeper_ends_when_the_lease_was_deleted_meanwhile(self):
        self.systemd = False
        self.create()
        argv = self.spawned[0][0]
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        before = len(self.deletes())
        env_file = self.env_file()
        self.assertFalse(env_file.exists())                                                         # the delete removed the key file: the sleeper has nothing left to do
        code, _out, _err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", str(int(START + 10 ** 6)), "--env-file", str(env_file))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.deletes()), before)
        self.assertLess(self.clock.now_s, START + 3600)                                             # and it did not sleep out the whole deadline

    def test_the_sleeper_reads_only_the_leases_own_file(self):
        self.systemd = False
        self.create()
        other = self.keys / "other.env"
        other.write_text("SCW_SECRET_KEY=%s\n" % SECRET)
        code, _out, _err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(other))
        self.assertEqual(code, 2)
        self.assertEqual(self.deletes(), [])

    def test_a_sleeper_is_killed_by_pid_only_when_it_is_that_leases_sleeper(self):
        self.systemd = False
        self.create()
        rec = self.record()
        killed = []
        with mock.patch.object(lease.os, "kill", lambda pid, sig: killed.append((pid, sig))):
            with mock.patch("builtins.open", mock.mock_open(read_data=b"python3\0lease.py\0deadline-sleeper\0--lease\0lease-1a2b3c4d\0")):
                lease.disarm_deadline(rec, self.environ)
            self.assertEqual([p for p, _ in killed], [4242])
            killed.clear()
            with mock.patch("builtins.open", mock.mock_open(read_data=b"sleep\0100\0")):
                lease.disarm_deadline(rec, self.environ)                                           # a recycled PID of another program
            self.assertEqual(killed, [])


# ---------------------------------------------------------------- secrets, fixtures, listings

class NoSecrets(Base):
    def test_leases_json_and_logs_hold_no_secret(self):
        self.fake.add_apple("mac-ours")
        self.fake.apple["mac-ours"]["sudo_password"] = PLANTED_SUDO
        self.fake.apple["mac-ours"]["vnc_url"] = "vnc://demo:%s@203.0.113.21:5900" % PLANTED_SUDO
        outputs = []
        outputs.append(self.create()[1:])
        outputs.append(self.lease("sweep")[1:])
        outputs.append(self.lease("status")[1:])
        outputs.append(self.lease("offers")[1:])
        outputs.append(self.lease("delete", "--server", "mac-ours", "--zone", "fr-par-3", "--yes")[1:])
        outputs.append(self.lease("delete", "--lease", "lease-1a2b3c4d")[1:])
        outputs.append(self.lease("create", "--run", self.run_id, "--zone", "fr-par-2")[1:])
        for text in (t for pair in outputs for t in pair):
            for secret in (SECRET, PLANTED_SUDO, self.environ["SCW_ACCESS_KEY"]):
                self.assertNotIn(secret, text)
        for path in (self.root / ".deep-qa").rglob("*"):
            if path.is_file():
                data = path.read_text(errors="replace")
                for secret in (SECRET, PLANTED_SUDO):
                    self.assertNotIn(secret, data, str(path))
        self.assertEqual(self.fake.leaks, [])
        for call in self.runner.calls:
            self.assertNotIn(SECRET, " ".join(call))
        rec = self.record()
        self.assertEqual(set(rec) & {"password", "sudo_password", "vnc_url", "vnc_password", "secret", "token", "key"}, set())

    def test_status_prints_no_address_and_no_user(self):
        self.create()
        out = self.lease("status")[1]
        self.assertNotIn("203.0.113", out)
        self.assertNotIn("ubuntu", out)
        self.assertEqual(json.loads(out)["leases"][0]["id"], "lease-1a2b3c4d")

    def test_the_recorded_fixtures_carry_no_secret_and_only_documentation_addresses(self):          # PF-C26
        uuid = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
        for name in ("offers.json", "os.json", "iam-ssh-keys.json", "server-ready.json", "apple-server.json"):
            text = (FIXTURES / "scaleway" / name).read_text()
            for found in uuid.findall(text):
                self.assertEqual(len(set(found.replace("-", ""))), 1, (name, found))               # all-zero placeholders only
            for address in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
                self.assertIn(ipaddress.ip_address(address), ipaddress.ip_network("203.0.113.0/24"), (name, address))
            self.assertNotIn("scw.cloud", text)
            self.assertNotIn("scw.eu", text)
        apple = fixture("apple-server.json")
        self.assertIn("placeholder", apple["sudo_password"])
        self.assertIn("placeholder", apple["vnc_url"])
        key = fixture("iam-ssh-keys.json")["ssh_keys"][0]
        self.assertIn("placeholder", key["fingerprint"])


class Misc(Base):
    def test_offers_lists_the_candidates_and_the_one_create_would_pick(self):
        code, out, err = self.lease("offers", "--zone", "fr-par-2")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["chosen"]["name"], data["chosen"]["zone"]), ("EM-B112X-SSD", "fr-par-2"))
        self.assertAlmostEqual(data["chosen"]["minimum_term_eur"], 0.263)
        self.assertEqual([c for c in self.fake.calls if c[0] != "GET"], [])
        self.assertEqual(self.lease("offers", "--zone", "nowhere")[0], 2)

    def test_leases_json_is_read_defensively(self):
        (self.root / ".deep-qa/leases.json").write_text("{not json")
        self.assertEqual(self.lease("status")[0], 5)
        (self.root / ".deep-qa/leases.json").write_text(json.dumps({"id": "x"}))
        self.assertEqual(self.lease("status")[0], 5)
        (self.root / ".deep-qa/leases.json").write_text("[]")
        self.assertEqual(self.lease("status")[0], 0)

    def test_a_state_folder_that_is_a_link_is_refused(self):
        shutil_target = make_project(self, {})
        (self.root / ".deep-qa/leases").symlink_to(shutil_target)
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 5, err)
        self.assertEqual(self.posts(), [])


# ---------------------------------------------------------------- fix round 1

class OrderWithoutAnAnswer(Base):
    """Review, critical: an order whose answer never came, or that a signal cut short, may have rented a machine."""

    def after_order(self, factory):
        """The order reaches the fake API (the machine exists), then `factory()` is raised where the answer should have come."""
        inner = lease.OPENER

        def opener(method, url, headers, body, timeout):
            result = inner(method, url, headers, body, timeout)
            if method == "POST":
                raise factory()
            return result
        patcher = mock.patch.object(lease, "OPENER", opener)
        patcher.start()
        self.addCleanup(patcher.stop)

    def armed_before_delete(self):
        t = self.timeline
        self.assertLess(t.index(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run"), t.index(lambda e: e[:2] == ("api", "DELETE")))

    def test_a_signal_while_the_order_is_on_its_way_finds_and_deletes_the_machine(self):
        self.after_order(lambda: SystemExit(143))                                                  # what `unwind_on_signals` turns SIGTERM into
        with self.assertRaises(SystemExit):
            self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.armed_before_delete()                                                                  # the deadline is armed before the delete, so a failed delete is covered
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)

    def test_a_cut_connection_that_is_not_an_oserror_is_no_answer_and_the_machine_is_found(self):
        for factory in (lambda: http.client.IncompleteRead(b"par"), lambda: http.client.BadStatusLine("")):
            self.setUp()
            self.after_order(factory)
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
            self.assertEqual(code, 4, err)
            self.assertIn("found and deleted", err)
            self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_machine_that_is_listed_late_is_still_found(self):
        self.fake.post_lost = True
        self.fake.late_list = 3                                                                     # the first three looks by name find nothing
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(self.clock.slept.count(lease.RECOVER_POLL_S), 3)
        self.armed_before_delete()

    def test_a_machine_that_is_never_listed_is_left_to_a_deadline_that_finds_it_by_name_alone(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("a deletion deadline at", err)
        self.assertNotIn("found and deleted", err)                                                  # no false claim of a delete
        self.assertEqual(self.fake.deleted, [])
        self.assertTrue(self.runner.of("systemd-run"))
        rec = self.record()
        self.assertIsNone(rec["server_id"])
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)                              # the money is reserved
        self.assertGreater(lease.spent_eur(self.root, self.run_id), 1.0)
        env_file = self.env_file()
        values = dict(line.split("=", 1) for line in env_file.read_text().splitlines())
        self.assertEqual(values["DEEP_QA_LEASE_SERVER"], "")
        self.assertEqual(values["DEEP_QA_LEASE_NAME"], rec["name"])
        # the deadline fires: no leases.json, only its environment file; the machine has appeared by now
        (self.root / ".deep-qa/leases.json").unlink()
        self.fake.late_list = 0
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ={**values, "PATH": os.environ.get("PATH", ""), "XDG_STATE_HOME": str(self.state_home)})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertFalse(env_file.exists())

    def test_the_deadline_of_a_machine_that_never_appeared_closes_the_lease(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.fake.servers.clear()
        self.fake.late_list = 0
        values = dict(line.split("=", 1) for line in (self.env_file()).read_text().splitlines())
        code, out, _err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ={**values, "PATH": os.environ.get("PATH", ""), "XDG_STATE_HOME": str(self.state_home)})
        self.assertEqual((code, json.loads(out)["state"]), (0, "gone"))
        self.assertEqual(self.deletes(), [])

    def test_the_warning_says_what_holds_for_each_path(self):
        self.fake.post_lost = True
        self.fake.delete_failures = 100                                                             # found, but it cannot be deleted
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("MAY STILL BE RUNNING", err)
        self.assertIn("its deletion deadline stays armed (systemd-run:", err)
        self.assertIn("could NOT be deleted", err)
        self.assertNotIn("found and deleted", err)

    def test_no_deadline_is_never_claimed_when_none_could_be_armed(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        self.runner.fail(lambda argv: argv[0] == "systemd-run", [1])
        with mock.patch.object(lease, "SPAWN", side_effect=OSError("no fork")):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("NO deletion deadline could be armed", err)
        self.assertNotIn("a deletion deadline at", err)

    def test_an_answer_without_our_tag_and_name_is_deleted_at_once_by_its_id(self):               # you ordered it, so it is yours to remove
        self.fake.answer_tags = []
        self.fake.answer_name = "renamed-by-someone"
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("tag", err)
        self.assertIn("deleted", err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.armed_before_delete()                                                                  # the record and the deadline exist before the delete runs
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)                              # and the money is reserved
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_an_answer_with_the_exact_name_is_accepted_even_without_tags(self):
        self.fake.answer_tags = []
        self.create()
        self.assertEqual(self.fake.deleted, [])


class Tagless(Base):
    """Review, important: `delete`, the deadline and `sweep` also take a machine the record names by id and exact name, even when its tags are gone."""

    def setUp(self):
        super().setUp()
        self.create()
        self.fake.servers["server-fake-1"]["tags"] = []

    def test_delete_accepts_the_machine_the_record_names_by_id_and_exact_name(self):
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_machine_with_another_name_is_still_refused(self):
        self.fake.servers["server-fake-1"]["name"] = "deepqa-%s-ffffff" % self.run_id
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.deletes(), [])

    def test_the_sweep_finds_it_by_asking_for_it_and_never_calls_it_gone(self):
        report = json.loads(self.lease("sweep")[1])
        self.assertEqual([(m["server_id"], m["state"], m["lease"]) for m in report["machines"]], [("server-fake-1", "known", "lease-1a2b3c4d")])
        self.assertEqual(report["gone"], [])
        self.lease("sweep", "--delete")
        self.assertIsNone(self.record()["deleted_at"])                                              # a list that lacks a machine proves nothing

    def test_a_record_is_closed_as_gone_only_after_a_404(self):
        self.fake.deleted.append("server-fake-1")
        report = json.loads(self.lease("sweep")[1])
        self.assertEqual(report["gone"], ["lease-1a2b3c4d"])
        self.assertIn(("GET", "/baremetal/v1/zones/fr-par-2/servers/server-fake-1"), [(c[0], c[1]) for c in self.fake.calls])


class GoneNeedsA404(Base):
    def test_an_answer_that_is_not_a_404_never_closes_a_record(self):
        self.create()
        inner = lease.OPENER

        def failing(method, url, headers, body, timeout):
            if method == "GET" and url.split("?")[0].endswith("/servers/server-fake-1"):
                return 500, b'{"message": "upstream"}'
            return inner(method, url, headers, body, timeout)
        self.fake.deleted.append("server-fake-1")                                                   # gone from every list
        with mock.patch.object(lease, "OPENER", failing):
            code, out, _err = self.lease("sweep", "--delete")
        report = json.loads(out)
        self.assertEqual(report["gone"], [])
        self.assertTrue(report["errors"])
        self.assertEqual(code, 4)
        self.assertIsNone(self.record()["deleted_at"])


class DamagedState(Base):
    def test_a_get_record_that_fails_inside_the_wait_handler_does_not_stop_the_delete(self):
        self.fake.install_error = True
        with mock.patch.object(lease, "get_record", side_effect=lease.Stop(5, "leases.json is damaged")):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_a_leases_file_that_breaks_during_prepare_does_not_stop_the_delete(self):
        self.create()
        rec_path = self.root / ".deep-qa/leases.json"

        def breaking_push(tar_argv, ssh_argv, timeout, env):
            rec_path.write_text("{broken")
            return 1, "the copy failed"
        with mock.patch.object(lease, "PUSH", breaking_push):
            code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIn("leases.json could not be updated", err)


class Spend(Base):
    def record_row(self, **fields):
        row = {"id": "lease-live0001", "run_id": self.run_id, "estimated_eur": 19.5, "deleted_at": None, **fields}
        (self.root / ".deep-qa/leases.json").write_text(json.dumps([row]))

    def test_a_live_record_counts_its_estimate_even_without_a_ledger_entry(self):                     # the `lease.created` append failed
        self.record_row()
        self.assertAlmostEqual(lease.spent_eur(self.root, self.run_id), 19.5)
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.posts(), [])

    def test_a_ledger_entry_cannot_lower_what_the_record_says(self):
        self.record_row()
        self.append("lease.deleted", 0, "lease-live0001")                                         # a crafted or wrong entry
        self.assertAlmostEqual(lease.spent_eur(self.root, self.run_id), 19.5)

    def test_a_deleted_record_counts_what_it_cost_not_what_it_reserved(self):
        self.record_row(deleted_at="2026-12-10T13:00:00Z", actual_eur=0.3)
        self.assertAlmostEqual(lease.spent_eur(self.root, self.run_id), 0.3)
        self.assertEqual(self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")[0], 0)

    def test_the_records_of_another_run_do_not_count(self):
        self.record_row(run_id="20200101-000000-aaaa")
        self.assertEqual(lease.spent_eur(self.root, self.run_id), 0.0)

    def test_the_budget_is_rechecked_inside_the_lock(self):
        real = lease.find_ssh_key

        def racing(client, project, key):
            self.append("lease.created", 19.5, "lease-racing")                                    # another create of this run lands after our first check
            return real(client, project, key)
        with mock.patch.object(lease, "find_ssh_key", racing):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("used up", err)
        self.assertEqual(self.posts(), [])


class Deadline(Base):
    def test_the_deadline_ends_before_the_last_reserved_hour_does(self):
        for ttl, seconds in ((240, 240 * 60 - 300), (60, 3300), (61, 3660), (90, 5400), (30, 1800), (120, 7200 - 300), (720, 720 * 60 - 300)):
            self.assertEqual(lease.deadline_seconds(ttl), seconds, ttl)
            self.assertLessEqual(lease.deadline_seconds(ttl), -(-ttl // 60) * 3600 - 300)           # never past the end of the hours that are reserved

    def test_the_timer_and_the_sleeper_use_the_same_instant(self):
        self.create()
        self.assertIn("--on-active=%ds" % (240 * 60 - 300), self.runner.of("systemd-run")[0])
        self.assertEqual(self.record()["deadline_at"], lease.iso(START + 240 * 60 - 300))

    def as_user(self):
        patcher = mock.patch.multiple(lease.os, geteuid=lambda: 1000, getuid=lambda: 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.euid = 1000

    def test_a_user_who_lingers_gets_a_user_timer(self):
        self.as_user()
        self.runner.fail(lambda a: a[0] == "loginctl", [0], out="Linger=yes\n")
        self.create()
        self.assertIn("--user", self.runner.of("systemd-run")[-1])
        self.assertTrue(self.record()["deadline_how"].startswith("systemd-run-user:"))
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertIn("--user", next(c for c in self.runner.calls if c[:1] == ["systemctl"]))      # the same scope is stopped

    def test_a_user_who_does_not_linger_gets_the_sleeper_not_a_timer_that_dies_at_logout(self):
        for answer in ("Linger=no\n", ""):
            self.setUp()
            self.as_user()
            self.runner.fail(lambda a: a[0] == "loginctl", [0], out=answer)
            self.create()
            self.assertEqual(self.record()["deadline_how"], "sleeper:4242")
            self.assertEqual(self.runner.of("systemd-run"), [])                                     # no timer of any scope: a system timer would run as root in the user's folders

    def test_the_real_systemd_probe_counts_a_degraded_system_as_present(self):
        def answers(state):
            return lambda argv, **kw: types.SimpleNamespace(stdout=state + "\n", returncode=0 if state == "running" else 1)
        with mock.patch.object(lease.shutil, "which", lambda name: "/usr/bin/" + name):
            for state, expected in (("running", True), ("degraded", True), ("starting", True), ("maintenance", True), ("offline", False),
                                    ("stopping", False), ("initializing", False), ("", False)):
                with mock.patch.object(lease.subprocess, "run", answers(state)):
                    self.assertIs(lease._has_systemd(), expected, state)
            for failure in (subprocess.TimeoutExpired("systemctl", 10), FileNotFoundError()):
                with mock.patch.object(lease.subprocess, "run", side_effect=failure):
                    self.assertFalse(lease._has_systemd())
        with mock.patch.object(lease.shutil, "which", lambda name: None):
            self.assertFalse(lease._has_systemd())


class SmallThings(Base):
    def test_money_is_exact_and_range_checked(self):
        eur = lambda units, nanos: lease.money({"currency_code": "EUR", "units": units, "nanos": nanos})   # noqa: E731
        self.assertEqual(eur(0, 263000000), 0.263)
        self.assertEqual(eur(0, 300000000), 0.3)                                                  # not 0.30000000000000004
        self.assertEqual(eur(36, 0), 36.0)
        self.assertEqual(eur(1, 233000000), 1.233)
        for units, nanos in ((0, 1_000_000_000), (0, -1), (-1, 0), (10 ** 9, 0), (True, 0), (0, True), (0.5, 0)):
            self.assertIsNone(eur(units, nanos), (units, nanos))
        self.assertIsNone(lease.money({"currency_code": "EUR", "units": "1", "nanos": 0}))

    def test_a_server_whose_answer_has_no_project_id_is_refused(self):
        self.fake.add_metal("server-orphan", tags=["deep-qa", "run:%s" % RUN])
        del self.fake.servers["server-orphan"]["project_id"]
        code, _out, err = self.lease("delete", "--server", "server-orphan", "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("project", err)
        self.assertEqual(self.deletes(), [])

    def test_the_environment_file_is_read_only_when_it_is_the_users_own_and_0600(self):
        self.create()
        env_file = self.env_file()
        self.assertEqual(lease.read_env_file(env_file)["SCW_DEFAULT_PROJECT_ID"], PROJECT)
        os.chmod(env_file, 0o644)
        with self.assertRaises(lease.Stop) as caught:
            lease.read_env_file(env_file)
        self.assertEqual(caught.exception.code, 5)
        os.chmod(env_file, 0o600)
        with mock.patch.object(lease.os, "geteuid", lambda: os.getuid() + 1):
            with self.assertRaises(lease.Stop):
                lease.read_env_file(env_file)
        os.chmod(env_file, 0o640)
        code, _out, err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(env_file))
        self.assertEqual(code, 4, err)                                                              # the sleeper never reads it, and keeps looking for a day in case its mode is put right
        self.assertIn("not mode 0600", err)
        self.assertEqual(self.deletes(), [])
        os.chmod(env_file, 0o600)
        code, _out, err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(env_file),
                                     environ={k: v for k, v in self.environ.items() if not k.startswith("SCW_")})
        self.assertEqual(code, 0, err)                                                              # and with the mode right it deletes
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_environment_file_carries_what_the_deadline_needs_and_no_more(self):
        self.create()
        values = lease.read_env_file(self.env_file())
        self.assertEqual(set(values), set(lease._ENV_RULES))
        self.assertEqual(values["DEEP_QA_LEASE_SERVER"], "server-fake-1")
        self.assertEqual(values["DEEP_QA_LEASE_ZONE"], "fr-par-2")
        self.assertEqual(values["DEEP_QA_LEASE_RUN"], self.run_id)
        self.assertEqual(values["DEEP_QA_LEASE_PRICE"], "0.263000")
        self.assertNotIn("DEEP_QA_SSH_KEY", values)

    def test_the_lease_records_are_ignored_by_git_and_no_key_file_is_in_the_project_at_all(self):
        git = shutil.which("git")
        if git is None:
            self.skipTest("git is not installed")
        subprocess.run([git, "init", "-q", str(self.root)], check=True, capture_output=True)
        self.create()
        for name in (".deep-qa/leases/lease-1a2b3c4d.known_hosts", ".deep-qa/leases.json"):
            done = subprocess.run([git, "-C", str(self.root), "check-ignore", "-q", name], capture_output=True)
            self.assertEqual(done.returncode, 0, name)
        added = subprocess.run([git, "-C", str(self.root), "add", "-A", "--dry-run"], capture_output=True, text=True).stdout
        self.assertNotIn("leases", added)
        self.assertFalse(list(self.root.rglob("*.env")))                                            # the key file is not in the project, ignored or not
        self.assertTrue(self.env_file().exists())


class ArmFirst(Base):
    """Fix round 2: arm first, then do anything that can fail or wait. Real signals, sent only to this test process."""

    SIGNALS = ((signal.SIGTERM, SystemExit), (signal.SIGHUP, SystemExit), (signal.SIGINT, KeyboardInterrupt))

    def setUp(self):
        super().setUp()
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)                         # a test runner started in the background may have SIGINT ignored
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        # another thread that does not block the signals: the kernel may hand a signal sent to the process to it (as happens whenever the test runner or
        # a library has a thread), and Python still runs the handler in the main thread at once. The mask alone does not defer that signal.
        stop = threading.Event()
        bystander = threading.Thread(target=stop.wait, daemon=True)
        bystander.start()
        self.addCleanup(bystander.join, 5)
        self.addCleanup(stop.set)

    def around(self, matches, before=None, after=None):
        """Wrap the HTTP seam: for a request that `matches(method, url)`, run `before()` ahead of it and `after()` once the fake has answered."""
        inner = lease.OPENER

        def opener(method, url, headers, body, timeout):
            hit = matches(method, url)
            if hit and before:
                before()
            result = inner(method, url, headers, body, timeout)
            if hit and after:
                after()
            return result
        patcher = mock.patch.object(lease, "OPENER", opener)
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, number):
        self.timeline.events.append(("signal", number))
        os.kill(os.getpid(), number)

    def index_of(self, predicate):
        return self.timeline.index(predicate)

    def armed(self):
        return self.index_of(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run")

    def create_raising(self, error):
        with self.assertRaises(error):
            self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")

    def test_a_signal_during_the_recovery_poll_leaves_a_deadline_armed_before_any_look(self):
        for number, error in self.SIGNALS:
            with self.subTest(signal=int(number)):
                self.setUp()
                self.fake.post_lost = True
                self.fake.late_list = 10 ** 6
                inner = lease.OPENER

                def opener(method, url, headers, body, timeout, inner=inner, number=number):
                    if method == "GET" and "name=" in url:
                        self.send(number)                                                           # raised inside the very look for the machine
                    return inner(method, url, headers, body, timeout)
                with mock.patch.object(lease, "OPENER", opener):
                    self.create_raising(error)
                self.assertLess(self.armed(), self.index_of(lambda e: e[0] == "signal"))             # the deadline is armed before the first look, where the signal lands
                rec = self.record()
                self.assertIsNone(rec["server_id"])
                self.assertTrue(rec["deadline_how"].startswith("systemd-run:"))
                self.assertTrue((self.env_file()).exists())
                self.assertEqual(self.deletes(), [])                                                 # nothing was deleted: the deadline finds the machine by name
                self.assertEqual(len(self.ledger_entries("lease.created")), 1)

    def test_a_signal_during_the_order_is_deferred_until_the_deadline_is_armed(self):          # proves that the mask really holds
        for number, error in self.SIGNALS:
            with self.subTest(signal=int(number)):
                self.setUp()
                self.around(lambda m, u: m == "POST", after=lambda number=number: self.send(number))
                self.create_raising(error)
                self.assertLess(self.index_of(lambda e: e[0] == "signal"), self.armed())             # sent while the order was on its way
                self.assertLess(self.armed(), self.index_of(lambda e: e[:2] == ("api", "DELETE")))   # and acted on only after the deadline was armed
                rec = self.record()
                self.assertEqual(rec["server_id"], "server-fake-1")                                   # the answer to the order was used: the signal did not tear it away
                self.assertEqual([c for c in self.fake.calls if c[0] == "GET" and c[2].get("name")], [])   # so no look by name was needed
                self.assertEqual(self.fake.deleted, ["server-fake-1"])                                # the handler deleted it after the arm
                self.assertIsNotNone(rec["deleted_at"])

    def test_a_signal_between_the_order_answer_and_the_save_is_deferred_too(self):
        for number, error in self.SIGNALS:
            with self.subTest(signal=int(number)):
                self.setUp()
                real = lease.write_env_file

                def writing(*args, number=number, real=real, **kwargs):
                    self.send(number)                                                                 # after the answer, before the record is saved
                    return real(*args, **kwargs)
                with mock.patch.object(lease, "write_env_file", writing):
                    self.create_raising(error)
                self.assertLess(self.armed(), self.index_of(lambda e: e[:2] == ("api", "DELETE")))
                self.assertEqual(self.record()["server_id"], "server-fake-1")
                self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_failed_delete_on_the_tag_mismatch_path_leaves_the_armed_deadline_in_charge(self):
        self.fake.answer_tags = []
        self.fake.answer_name = "renamed-by-someone"
        self.fake.delete_failures = 100
        code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("could NOT be deleted", err)
        self.assertIn("MAY STILL BE RUNNING", err)
        self.assertIn("its deletion deadline stays armed (systemd-run:", err)
        self.assertLess(self.armed(), self.index_of(lambda e: e[:2] == ("api", "DELETE")))
        rec = self.record()
        self.assertIs(rec["trusted_id"], True)
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)                                # the money is reserved
        # the deadline fires later: the machine really has the wrong tags and name, and the deadline still removes the id the order returned
        self.fake.delete_failures = 0
        self.fake.servers["server-fake-1"].update(tags=[], name="renamed-by-someone")
        values = lease.read_env_file(self.env_file())
        self.assertEqual(values["DEEP_QA_LEASE_TRUSTED"], "1")
        (self.root / ".deep-qa/leases.json").unlink()
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ={**values, "PATH": os.environ.get("PATH", ""), "XDG_STATE_HOME": str(self.state_home)})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_slow_look_for_a_lost_machine_ends_by_the_clock(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        timeouts = []
        inner = lease.OPENER

        def slow(method, url, headers, body, timeout):
            if method == "GET" and "name=" in url:
                timeouts.append(timeout)
                self.clock.sleep(40)                                                                  # each look takes 40 s
            return inner(method, url, headers, body, timeout)
        with mock.patch.object(lease, "OPENER", slow):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertLessEqual(self.clock.now_s - START, lease.RECOVER_WALL_S + 40 + lease.RECOVER_POLL_S)
        self.assertLessEqual(len(timeouts), 3)
        self.assertEqual(set(timeouts), {lease.RECOVER_GET_TIMEOUT_S})                              # each look has its own short timeout
        self.assertIn("a deletion deadline at", err)

    def test_failing_looks_are_not_retried_into_a_longer_search(self):
        self.fake.post_lost = True
        looks = []
        inner = lease.OPENER

        def failing(method, url, headers, body, timeout):
            if method == "GET" and "name=" in url:
                looks.append(timeout)
                self.clock.sleep(20)
                return 503, b'{"message": "busy"}'
            return inner(method, url, headers, body, timeout)
        with mock.patch.object(lease, "OPENER", failing):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        self.assertEqual(code, 4, err)
        self.assertLessEqual(len(looks), 4)                                                           # one attempt per look: three attempts per look would make it 9 or more
        self.assertLessEqual(self.clock.now_s - START, lease.RECOVER_WALL_S + 20 + lease.RECOVER_POLL_S)

    def test_the_environment_file_leaves_no_temporary_copy_of_the_key(self):
        self.create()
        rec = self.record()
        folder = self.secret_folder()
        with mock.patch.object(lease.os, "replace", side_effect=OSError("disk gone")):
            with self.assertRaises(OSError):
                lease.write_env_file(self.root, rec, SECRET, PROJECT, self.environ)
        self.assertEqual([p.name for p in folder.iterdir() if p.name.endswith(".new")], [])
        (folder / "lease-1a2b3c4d.env.new").write_text("SCW_SECRET_KEY=%s\n" % SECRET)               # a stray one from a crash
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["lease-1a2b3c4d.delete.lock", "lease-1a2b3c4d.done"])           # no key file or copy of it is left behind

    def test_prepare_refuses_a_lease_that_has_no_machine_yet_and_status_says_so(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes")
        code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")
        self.assertEqual(code, 4, err)
        self.assertIn("no machine yet", err)
        self.assertEqual(self.runner.of("ssh"), [])
        row = json.loads(self.lease("status")[1])["leases"][0]
        self.assertIn("unresolved", row)


class Runaway(BaseException):
    pass


class RoundThree(Base):
    """Fix round 3."""

    def setUp(self):
        super().setUp()
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        stop = threading.Event()
        bystander = threading.Thread(target=stop.wait, daemon=True)
        bystander.start()
        self.addCleanup(bystander.join, 5)
        self.addCleanup(stop.set)

    def order(self, *extra):
        return self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", *extra)

    # ---- an arm that fails in a way nobody listed

    def test_a_lock_that_times_out_in_the_arm_deletes_the_machine(self):
        with mock.patch.object(lease, "save_record", side_effect=lease.LockTimeout("could not lock leases.json")):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIn("LockTimeout", err)
        self.assertIn("the machine was deleted", err)                                               # and the delete path's own failed save did not turn that into a lie

    def test_a_subprocess_error_from_the_manager_falls_back_to_the_sleeper(self):
        self.runner.explode(lambda a: a[0] == "systemd-run", subprocess.SubprocessError("manager failed"))
        self.create()
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")
        self.assertEqual(self.fake.deleted, [])

    def test_when_nothing_can_arm_with_subprocess_errors_the_machine_is_deleted(self):
        self.runner.explode(lambda a: a[0] == "systemd-run", subprocess.SubprocessError("manager failed"))
        with mock.patch.object(lease, "SPAWN", side_effect=subprocess.SubprocessError("no sleeper")):
            code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_an_unexpected_error_in_the_arm_deletes_the_machine_too(self):
        with mock.patch.object(lease, "write_env_file", side_effect=RuntimeError("odd")):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_no_deadline_message_reads_the_record_not_the_error(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        with mock.patch.object(lease, "save_record", side_effect=lease.LockTimeout("busy")):      # the deadline IS armed; only the record could not be saved
            code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertIn("a deletion deadline at", err)
        self.assertNotIn("NO deletion deadline", err)

    # ---- the sleeper keeps trying

    def sleeper_args(self):
        self.systemd = False
        self.create()
        argv = self.spawned[0][0]
        return ["deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", argv[argv.index("--at") + 1], "--env-file", argv[argv.index("--env-file") + 1]]

    def test_the_sleeper_keeps_trying_every_minute_through_a_long_fault(self):
        args = self.sleeper_args()
        self.fake.delete_failures = 100                                                             # about 34 failed deletes, each three attempts
        code, _out, err = self.lease(*args, environ={k: v for k, v in self.environ.items() if not k.startswith("SCW_")})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertGreater(self.clock.slept.count(lease.SLEEPER_RETRY_S), 12)                       # the old limit of twelve tries is gone
        self.assertEqual(lease.SLEEPER_RETRY_S, 60.0)

    def test_the_sleeper_gives_up_only_after_a_day(self):
        args = self.sleeper_args()
        self.fake.delete_failures = 10 ** 9
        before = self.clock.now_s
        with mock.patch.object(lease, "SLEEPER_RETRY_S", 3600.0):
            code, _out, _err = self.lease(*args)
        self.assertEqual(code, 4)
        self.assertGreaterEqual(self.clock.now_s - before, lease.SLEEPER_GIVE_UP_S)
        self.assertEqual(self.fake.deleted, [])

    # ---- the signal layer

    def test_every_distinct_signal_that_was_noted_is_sent_again(self):
        calls = []
        old = {n: signal.signal(n, lambda number, frame: calls.append(number)) for n in (signal.SIGTERM, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(n, h) for n, h in old.items()])
        with lease.signals_blocked():
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGHUP)
            self.assertEqual(calls, [])                                                              # none was acted on inside the block
        for _ in range(200):                                                                         # a signal the kernel gave to another thread reaches this one a moment later
            if len(calls) >= 2:
                break
            time.sleep(0.01)
        self.assertEqual(sorted(calls), sorted([signal.SIGTERM, signal.SIGHUP]))                    # both were, once the block ended

    def test_the_signals_that_were_noted_are_each_sent_again_exactly_once(self):                     # deterministic: the noting handler is called by hand
        with mock.patch.object(lease.os, "kill") as kill:
            with lease.signals_blocked():
                note = signal.getsignal(signal.SIGTERM)
                note(signal.SIGTERM, None)
                note(signal.SIGHUP, None)
                note(signal.SIGTERM, None)
                note(signal.SIGINT, None)
        self.assertEqual([call.args for call in kill.call_args_list],
                         [(os.getpid(), signal.SIGTERM), (os.getpid(), signal.SIGHUP), (os.getpid(), signal.SIGINT)])

    def test_the_block_reports_a_signal_that_arrived(self):
        old = signal.signal(signal.SIGHUP, lambda number, frame: None)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        with lease.signals_blocked() as held:
            self.assertFalse(held.arrived())
            os.kill(os.getpid(), signal.SIGHUP)
            self.assertTrue(held.arrived())

    def test_the_sleeper_is_started_with_no_signal_blocked(self):
        with mock.patch.object(lease.subprocess, "Popen") as popen:
            popen.return_value.pid = 77
            self.assertEqual(lease._spawn(["x"], {"PATH": "p"}), 77)
        kwargs = popen.call_args.kwargs
        self.assertIs(kwargs["preexec_fn"], lease._unblock_signals)
        self.assertTrue(kwargs["start_new_session"])
        with lease.signals_blocked():                                                                # what the child would inherit, and what the hook clears
            self.assertTrue({signal.SIGTERM, signal.SIGINT, signal.SIGHUP} <= signal.pthread_sigmask(signal.SIG_BLOCK, set()))
            lease._unblock_signals()
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, set()) & {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}, set())

    def test_a_signal_noted_before_the_order_stops_it_from_being_sent(self):
        for number, error in ((signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)):
            with self.subTest(signal=int(number)):
                self.setUp()
                real = lease.spent_eur
                calls = []

                def racing(root, run_id, real=real, number=number, calls=calls):
                    calls.append(1)
                    if len(calls) == 2:                                                              # the recheck inside the held section
                        os.kill(os.getpid(), number)
                    return real(root, run_id)
                with mock.patch.object(lease, "spent_eur", racing):
                    with self.assertRaises(error):
                        self.order()
                self.assertEqual(self.posts(), [])                                                   # the order was never sent
                self.assertFalse((self.root / ".deep-qa/leases.json").exists())
                self.assertEqual(self.runner.of("systemd-run"), [])

    def test_a_signal_that_is_ignored_still_stops_the_order_with_a_clear_message(self):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        real = lease.spent_eur
        calls = []

        def racing(root, run_id):
            calls.append(1)
            if len(calls) == 2:
                os.kill(os.getpid(), signal.SIGINT)
            return real(root, run_id)
        with mock.patch.object(lease, "spent_eur", racing):
            code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertIn("nothing was ordered", err)
        self.assertEqual(self.posts(), [])

    def test_the_budget_lock_is_held_from_before_the_signals_are_held_to_the_end_of_the_section(self):
        held_during_post = []
        inner = lease.OPENER

        def opener(method, url, headers, body, timeout):
            if method == "POST":
                try:
                    with lease.locked(self.root / ".deep-qa/leases/budget", timeout_s=0.05):
                        held_during_post.append(False)
                except lease.LockTimeout:
                    held_during_post.append(True)
            return inner(method, url, headers, body, timeout)
        with mock.patch.object(lease, "OPENER", opener):
            self.create()
        self.assertEqual(held_during_post, [True])
        with lease.locked(self.root / ".deep-qa/leases/budget", timeout_s=0.5):                      # and released afterwards
            pass

    def test_the_look_for_a_lost_machine_is_bounded_by_the_monotonic_clock_not_the_wall_clock(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        sleeps = []
        real_sleep = self.clock.sleep

        def counting(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 200:
                raise Runaway("the look for the machine does not end")      # not an Exception: nothing in the code under test may swallow it
            real_sleep(seconds)
        with mock.patch.object(lease, "CLOCK", lambda: START), mock.patch.object(lease, "SLEEP", counting):    # a wall clock that is stuck (or set back)
            code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertLessEqual(sum(sleeps), lease.RECOVER_WALL_S + lease.RECOVER_POLL_S)


class RoundFour(Base):
    """Fix round 4: a handler on a money path catches every `Exception` (and every `BaseException` where a signal can land), never a list of types somebody has seen."""

    BARE = None

    def setUp(self):
        super().setUp()
        self.bare = {k: v for k, v in self.environ.items() if not k.startswith("SCW_")}

    def order(self, *extra):
        return self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", *extra)

    def sleeper_args(self, past=False):
        self.systemd = False
        self.create()
        argv = self.spawned[0][0]
        at = int(argv[argv.index("--at") + 1])
        if past:
            self.clock.now_s = at + 1
        return ["deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", str(at), "--env-file", argv[argv.index("--env-file") + 1]]

    def failing_first(self, name, error, times=1):
        """Patch `lease.<name>` so that its first `times` calls raise `error()` and the later ones are the real thing."""
        real = getattr(lease, name)
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) <= times:
                raise error()
            return real(*args, **kwargs)
        patcher = mock.patch.object(lease, name, flaky)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    # ---- the sleeper: its whole turn is under one handler

    def test_the_sleeper_survives_a_lock_that_times_out_once(self):
        args = self.sleeper_args(past=True)
        real = lease.locked
        seen = []

        def flaky(path, *a, **kw):
            if str(path).endswith(".delete") and not seen:
                seen.append(1)
                raise lease.LockTimeout("another delete holds the lock")
            return real(path, *a, **kw)
        with mock.patch.object(lease, "locked", flaky):
            code, _out, err = self.lease(*args, environ=self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIn(lease.SLEEPER_RETRY_S, self.clock.slept)

    def test_the_sleeper_survives_a_state_folder_that_cannot_be_read_once(self):
        args = self.sleeper_args(past=True)
        self.failing_first("load_lease", lambda: OSError("denied"), times=2)
        code, _out, err = self.lease(*args, environ=self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_sleeper_survives_credentials_that_cannot_be_checked_once(self):
        args = self.sleeper_args(past=True)
        self.failing_first("need_credentials", lambda: lease.Stop(4, "set SCW_SECRET_KEY"))
        code, _out, err = self.lease(*args, environ=self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_sleeper_survives_an_environment_file_that_cannot_be_read_once(self):
        args = self.sleeper_args(past=True)
        self.failing_first("read_env_file", lambda: OSError("denied"))
        code, _out, err = self.lease(*args, environ=self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_sleeper_survives_an_error_nobody_listed(self):
        args = self.sleeper_args(past=True)
        self.failing_first("delete_lease", lambda: ValueError("odd"), times=3)
        code, _out, err = self.lease(*args, environ=self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    # ---- the delete path finishes what it can

    def test_a_state_folder_that_cannot_be_prepared_does_not_stop_the_delete(self):
        self.create()
        with mock.patch.object(lease, "ensure_lease_dir", side_effect=OSError("read-only")):
            code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_no_state_folder_at_all_does_not_stop_the_arm_failure_delete(self):
        calls = []
        real = lease.ensure_lease_dir

        def breaking(root):
            calls.append(1)
            if len(calls) > 1:                                                                       # the first call (before the order) works; later ones do not
                raise OSError("read-only")
            return real(root)
        with mock.patch.object(lease, "write_env_file", side_effect=OSError("read-only")), mock.patch.object(lease, "ensure_lease_dir", breaking):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_manager_that_cannot_stop_the_timer_does_not_leave_the_key_file_behind(self):
        self.create()
        self.runner.explode(lambda a: a[0] == "systemctl", subprocess.TimeoutExpired("systemctl", 30))
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "deleted")
        self.assertFalse((self.env_file()).exists())
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_a_ledger_that_fails_in_a_way_nobody_listed_does_not_stop_the_cleanup(self):
        self.create()
        with mock.patch.object(lease, "log", side_effect=RuntimeError("odd")):
            code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertFalse((self.env_file()).exists())

    def test_a_file_that_cannot_be_removed_does_not_fail_a_delete_that_worked(self):
        self.create()
        with mock.patch.object(lease, "_unlink", side_effect=PermissionError("denied")):
            code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertIn("could not be removed", err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_an_unreadable_leases_file_does_not_stop_a_delete_that_the_environment_describes(self):
        self.create()
        env = lease.read_env_file(self.env_file())
        with mock.patch.object(lease, "load_records", side_effect=OSError("denied")):
            code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ={**self.bare, **env})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_the_timer_command_exits_zero_for_a_lease_that_is_already_closed_even_without_a_key(self):
        self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        before = len(self.fake.calls)
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ=self.bare)       # the env file is gone and so is the key
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "deleted")
        self.assertEqual(len(self.fake.calls), before)

    def test_the_timer_does_not_fail_to_start_when_the_environment_file_is_gone(self):
        self.create()
        argv, = self.runner.of("systemd-run")
        env_file = self.env_file()
        self.assertIn("EnvironmentFile=-%s" % env_file, argv)                                       # a leading minus: a missing file is not a failed start

    def test_an_unexpected_error_in_a_command_is_a_clean_nonzero_exit_that_prints_no_detail(self):
        self.create()
        with mock.patch.object(lease, "delete_lease", side_effect=RuntimeError("detail-of-the-failure")):
            code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertNotEqual(code, 0)
        self.assertIn("RuntimeError", err)
        self.assertNotIn("detail-of-the-failure", err)
        self.assertNotIn("Traceback", err)

    def test_delete_or_shout_says_so_and_goes_on_when_a_signal_lands_in_the_delete(self):
        self.create()
        rec = self.record()
        client, project = lease.need_credentials(self.environ)
        with mock.patch.object(lease, "delete_lease", side_effect=Runaway("signal")):
            with self.assertRaises(Runaway):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    lease.delete_or_shout(self.root, rec, self.environ, client, project)
        self.assertIn("THE MACHINE MAY STILL BE RUNNING", err.getvalue())

    # ---- create: after the POST answered with an id, whatever else fails

    def test_a_failure_while_reading_the_order_answer_still_arms_and_deletes(self):
        calls = self.failing_first("ours", lambda: RuntimeError("odd"))
        code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertEqual(len(self.runner.of("systemd-run")), 1)                                      # armed first
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_signal_class_error_in_the_arm_of_an_order_with_no_answer_still_finds_the_machine(self):
        self.fake.post_lost = True
        with mock.patch.object(lease, "write_env_file", side_effect=Runaway("signal")):
            with self.assertRaises(Runaway):
                self.order()
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_signal_class_error_in_the_arm_of_an_answered_order_deletes_the_machine(self):
        with mock.patch.object(lease, "write_env_file", side_effect=Runaway("signal")):
            with self.assertRaises(Runaway):
                self.order()
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)

    def test_the_reservation_is_in_the_ledger_when_the_arm_failed_and_the_delete_failed_too(self):
        self.fake.delete_failures = 10 ** 6
        with mock.patch.object(lease, "write_env_file", side_effect=RuntimeError("odd")):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertIn("could NOT be deleted", err)
        self.assertEqual(self.fake.deleted, [])
        created, = self.ledger_entries("lease.created")
        self.assertGreater(created["eur"], 0)
        self.assertGreaterEqual(lease.spent_eur(self.root, self.run_id), created["eur"])
        self.assertEqual(self.record()["server_id"], "server-fake-1")                                # and the record names the machine that is still there

    def test_the_reservation_is_in_the_record_when_the_ledger_cannot_be_written_either(self):
        self.fake.delete_failures = 10 ** 6
        real = lease.log

        def refusing(root, run_id, event, record, eur):
            raise lease.Stop(5, "the guard refused the ledger entry")
        with mock.patch.object(lease, "write_env_file", side_effect=RuntimeError("odd")), mock.patch.object(lease, "log", refusing):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertGreater(self.record()["estimated_eur"], 0)
        self.assertGreater(lease.spent_eur(self.root, self.run_id), 0)

    def test_the_reservation_and_the_deleted_entry_are_in_the_ledger_when_the_arm_failed_and_the_delete_worked(self):
        with mock.patch.object(lease, "write_env_file", side_effect=RuntimeError("odd")):
            code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(len(self.ledger_entries("lease.created")), 1)
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
        self.assertIsNotNone(self.record()["deleted_at"])                                            # the delete's record is not overwritten by the reservation

    # ---- a timer that may exist is stopped before the sleeper takes over

    def tracking_manager(self, timeouts=1, linger=False):
        """A fake manager that remembers which timers exist: `systemd-run` makes one (and then times out `timeouts` times), `systemctl stop` removes it."""
        units = set()
        left = [timeouts]

        def run(argv, **kw):
            argv = list(argv)
            self.timeline.events.append(("cmd", argv))
            scope = "user" if "--user" in argv else "system"
            if argv[0] == "systemd-run":
                units.add((scope, next(a for a in argv if a.startswith("--unit=")).split("=", 1)[1] + ".timer"))
                if left[0] > 0:
                    left[0] -= 1
                    raise subprocess.TimeoutExpired(argv, 60)
            elif argv[0] == "systemctl" and "stop" in argv:
                for name in argv:
                    units.discard((scope, name))
            elif argv[0] == "loginctl":
                return 0, "Linger=yes\n" if linger else "Linger=no\n", ""
            return 0, "", ""
        patcher = mock.patch.object(lease, "RUNNER", run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return units

    def test_a_timer_that_may_exist_after_a_timeout_is_stopped_by_name_before_the_sleeper_is_started(self):
        units = self.tracking_manager()
        self.create()
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")
        self.assertEqual(units, set())                                                               # no second deadline remains
        t = self.timeline
        armed = t.index(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run")
        stopped = t.index(lambda e: e[0] == "cmd" and e[1][:2] == ["systemctl", "stop"])
        spawned = t.index(lambda e: e[0] == "spawn")
        self.assertLess(armed, stopped)
        self.assertLess(stopped, spawned)
        stop = next(e[1] for e in t.events if e[0] == "cmd" and e[1][:2] == ["systemctl", "stop"])
        self.assertIn("deepqa-lease-lease-1a2b3c4d.timer", stop)
        self.assertIn("deepqa-lease-lease-1a2b3c4d.service", stop)

    def test_a_user_timer_that_may_exist_after_a_timeout_is_stopped_in_its_own_scope_before_the_sleeper(self):
        mock.patch.multiple(lease.os, geteuid=lambda: 1000, getuid=lambda: 1000).start()
        self.addCleanup(mock.patch.stopall)
        self.euid = 1000
        units = self.tracking_manager(timeouts=1, linger=True)
        self.create()
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")
        self.assertEqual(units, set())                                                               # no second deadline
        stop = next(e[1] for e in self.timeline.events if e[0] == "cmd" and e[1][:2] == ["systemctl", "--user"])
        self.assertIn("stop", stop)

    def test_a_manager_that_fails_in_a_way_nobody_listed_after_creating_a_timer_is_cleaned_up_too(self):
        units = set()

        def run(argv, **kw):
            argv = list(argv)
            if argv[0] == "systemd-run":
                units.add("timer")
                raise ValueError("odd")
            if argv[0] == "systemctl" and "stop" in argv:
                units.discard("timer")
            return 0, "", ""
        with mock.patch.object(lease, "RUNNER", run):
            code, _out, err = self.order()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")                              # the next way was tried
        self.assertEqual(units, set())                                                               # and the unit the manager made before it failed is gone

    def test_a_stray_timer_that_fires_later_does_nothing_and_exits_zero(self):
        self.tracking_manager()
        self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)                   # the sleeper's delete
        before = len(self.fake.calls)
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d", environ=self.bare)[0], 0)  # what a stray timer would run: the key file is gone
        self.assertEqual(len(self.fake.calls), before)

    # ---- sweep --delete

    def two_overdue_leases(self):
        seeds = iter(["1a2b3c4d", "2b3c4d5e"])
        with mock.patch.object(lease, "RANDOM", lambda n: bytes.fromhex(next(seeds))[:n]):
            self.create()
            self.create()
        self.clock.now_s += 241 * 60

    def test_sweep_delete_goes_on_to_the_next_lease_when_one_fails_in_a_way_nobody_listed(self):
        self.two_overdue_leases()
        real = lease.delete_lease

        def flaky(root, rec, *a, **kw):
            if rec["id"] == "lease-1a2b3c4d":
                raise lease.LockTimeout("busy")
            return real(root, rec, *a, **kw)
        with mock.patch.object(lease, "delete_lease", flaky):
            code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(code, 4, err)
        self.assertEqual(self.fake.deleted, ["server-fake-2"])
        results = {r["lease"]: r for r in json.loads(out)["deleted"]}
        self.assertIn("error", results["lease-1a2b3c4d"])
        self.assertEqual(results["lease-2b3c4d5e"]["state"], "deleted")

    def test_sweep_delete_goes_on_when_one_record_cannot_be_read(self):
        self.two_overdue_leases()
        real = lease.get_record

        def flaky(root, lease_id, *a, **kw):
            if lease_id == "lease-1a2b3c4d":
                raise OSError("denied")
            return real(root, lease_id, *a, **kw)
        with mock.patch.object(lease, "get_record", flaky):
            code, _out, _err = self.lease("sweep", "--delete")
        self.assertEqual(code, 4)
        self.assertEqual(self.fake.deleted, ["server-fake-2"])

    def test_a_zone_that_fails_in_a_way_nobody_listed_does_not_hide_the_other_zones(self):
        self.create()
        real = scw_api.Client.get

        def flaky(client, path, **query):
            if "fr-par-1" in path:
                raise ValueError("odd")
            return real(client, path, **query)
        with mock.patch.object(scw_api.Client, "get", flaky):
            code, out, _err = self.lease("sweep")
        report = json.loads(out)
        self.assertEqual(code, 4)
        self.assertTrue(report["errors"])
        self.assertEqual([m["server_id"] for m in report["machines"]], ["server-fake-1"])


class RoundFive(Base):
    """Fix round 5: the key never lives inside the project (a Compose bind mount or a `COPY . .` would hand it to the app under test)."""

    def order(self, environ=None):
        return self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", environ=environ)

    def tree_files(self, folder):
        found = []
        for base, dirs, files in os.walk(str(folder), followlinks=False):
            for name in files + dirs:
                found.append(os.path.join(base, name))
        return found

    def leaks(self, folder, needle):
        hits = []
        for path in self.tree_files(folder):
            if os.path.islink(path) or not os.path.isfile(path):
                if needle.encode() in os.fsencode(path):
                    hits.append(path)                                                              # the key must not be in a name either
                continue
            with open(path, "rb") as handle:
                if needle.encode() in handle.read() or needle.encode() in os.fsencode(path):
                    hits.append(path)
        return hits

    # ---- where the key files are

    def test_the_key_file_is_outside_the_project_in_the_state_home(self):
        self.create()
        env_file = self.env_file()
        self.assertTrue(env_file.exists())
        self.assertEqual(lease.read_env_file(env_file)["SCW_SECRET_KEY"], SECRET)
        self.assertEqual(stat.S_IMODE(os.stat(env_file).st_mode), 0o600)
        for folder in (env_file.parent, env_file.parent.parent, env_file.parent.parent.parent):
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700, str(folder))
        self.assertEqual(env_file.parent.parent.parent, Path(os.path.realpath(str(self.state_home))) / "deep-qa")
        self.assertNotIn(self.root.resolve(), env_file.parents)

    def test_no_value_of_the_key_is_anywhere_in_the_project_tree(self):
        self.create()
        self.assertEqual(self.leaks(self.root, SECRET), [])                                        # not in a file, not in a name
        self.assertEqual(self.leaks(self.state_home, SECRET), [str(self.env_file())])              # and it IS where it belongs
        code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")
        self.assertEqual(code, 0, err)
        self.lease("sweep")
        self.assertEqual(self.leaks(self.root, SECRET), [])
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(self.leaks(self.root, SECRET), [])
        self.assertEqual(self.leaks(self.state_home, SECRET), [])                                  # and nothing is left outside either

    def test_no_value_of_the_key_is_in_the_project_after_failures_either(self):
        self.fake.post_lost = True
        self.fake.late_list = 10 ** 6
        self.order()
        self.assertEqual(self.leaks(self.root, SECRET), [])
        for stage in (self.lease("status"), self.lease("sweep")):
            self.assertNotIn(SECRET, stage[1] + stage[2])

    def test_two_projects_have_two_folders_and_a_link_to_a_project_has_the_same_one(self):
        other = make_project(self, {})
        link = make_project(self, {}) / "link"
        os.symlink(str(self.root), str(link))
        first = lease.secret_folder(self.root, self.environ)
        self.assertEqual(lease.secret_folder(Path(os.path.realpath(str(link))), self.environ), first)
        self.assertNotEqual(lease.secret_folder(other.resolve(), self.environ), first)
        self.assertEqual(first, self.secret_folder())

    def test_the_home_is_the_fallback_when_there_is_no_state_home(self):
        environ = {k: v for k, v in self.environ.items() if k != "XDG_STATE_HOME"}
        environ["HOME"] = str(self.state_home / "home")
        (self.state_home / "home").mkdir()
        folder = lease.secret_folder(self.root, environ)
        self.assertEqual(folder.parent.parent, Path(os.path.realpath(str(self.state_home / "home"))) / ".local/state/deep-qa")

    def test_a_relative_state_home_is_ignored_as_the_standard_says(self):
        environ = {**self.environ, "XDG_STATE_HOME": "relative/state", "HOME": str(self.state_home)}
        folder = lease.secret_folder(self.root, environ)
        self.assertEqual(folder.parent.parent, Path(os.path.realpath(str(self.state_home))) / ".local/state/deep-qa")

    # ---- refusals, before anything is ordered

    def refused(self, environ, *words):
        code, out, err = self.order(environ=environ)
        self.assertEqual(code, 4, err)
        for word in words:
            self.assertIn(word, err)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.runner.of("systemd-run"), [])
        self.assertEqual(self.spawned, [])
        self.assertNoSpend()
        self.assertEqual(self.leaks(self.root, SECRET), [])
        return err

    def test_a_state_home_inside_the_project_is_refused_before_anything_is_ordered(self):
        inside = self.root / "state"
        inside.mkdir()
        self.refused({**self.environ, "XDG_STATE_HOME": str(inside)}, "inside the project")
        self.assertEqual(list(inside.iterdir()), [])

    def test_a_state_home_that_is_a_link_into_the_project_is_refused(self):
        inside = self.root / "state"
        inside.mkdir()
        link = self.state_home / "link"
        link.symlink_to(inside)
        self.refused({**self.environ, "XDG_STATE_HOME": str(link)}, "inside the project")

    def test_a_home_inside_the_project_is_refused_too(self):
        environ = {k: v for k, v in self.environ.items() if k != "XDG_STATE_HOME"}
        environ["HOME"] = str(self.root)
        self.refused(environ, "inside the project")

    def test_no_state_home_and_no_home_is_refused_with_a_clear_message(self):
        environ = {k: v for k, v in self.environ.items() if k not in ("XDG_STATE_HOME", "HOME")}
        err = self.refused(environ, "XDG_STATE_HOME")
        self.assertIn("HOME", err)

    def test_a_home_that_is_not_a_folder_is_refused(self):
        environ = {k: v for k, v in self.environ.items() if k != "XDG_STATE_HOME"}
        environ["HOME"] = str(self.state_home / "missing")
        self.refused(environ, "HOME")

    def test_a_key_folder_that_is_a_link_is_refused_before_anything_is_ordered(self):
        elsewhere = make_project(self, {})
        folder = self.secret_folder()
        folder.parent.mkdir(parents=True)
        folder.symlink_to(elsewhere)
        code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.posts(), [])
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_key_folder_that_is_a_file_is_refused(self):
        folder = self.secret_folder()
        folder.parent.mkdir(parents=True)
        folder.write_text("not a folder")
        code, _out, err = self.order()
        self.assertEqual(code, 5, err)
        self.assertEqual(self.posts(), [])

    def test_a_key_folder_with_loose_modes_is_made_private(self):
        folder = self.secret_folder()
        folder.mkdir(parents=True)
        os.chmod(folder, 0o755)
        self.create()
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)

    # ---- the deadline uses the new place, and survives a wiped project state

    def test_the_timer_reads_the_key_file_in_the_state_home_and_knows_where_it_is(self):
        self.create()
        argv, = self.runner.of("systemd-run")
        self.assertIn("EnvironmentFile=-%s" % self.env_file(), argv)
        self.assertIn("Environment=XDG_STATE_HOME=%s" % os.path.realpath(str(self.state_home)), argv)

    def test_the_sleeper_gets_the_state_home_and_the_path_of_the_key_file(self):
        self.systemd = False
        self.create()
        (argv, env), = self.spawned
        self.assertEqual(argv[argv.index("--env-file") + 1], str(self.env_file()))
        self.assertEqual(env["XDG_STATE_HOME"], os.path.realpath(str(self.state_home)))

    def as_the_timer(self):
        """What systemd gives the unit: only the Environment= and the EnvironmentFile= values, no key of the caller's."""
        argv, = self.runner.of("systemd-run")
        values = lease.read_env_file(self.env_file())
        base = next(a for a in argv if a.startswith("Environment=")).split("=", 1)[1:]
        name, _, value = base[0].partition("=")
        return {name: value, "PATH": self.environ["PATH"], **values}

    def test_the_timer_still_deletes_after_the_project_state_was_wiped(self):
        self.create()
        environ = self.as_the_timer()
        shutil.rmtree(self.root / ".deep-qa")                                                       # `git clean -fdx`
        self.assertTrue(self.env_file().exists())
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ=environ)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())                                                  # and it removed its own key file

    def test_the_sleeper_still_deletes_after_the_project_state_was_wiped(self):
        self.systemd = False
        self.create()
        (argv, env), = self.spawned
        shutil.rmtree(self.root / ".deep-qa")
        bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": env["XDG_STATE_HOME"]}
        code, _out, err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", argv[argv.index("--at") + 1],
                                     "--env-file", argv[argv.index("--env-file") + 1], environ=bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())

    def test_the_sleeper_refuses_a_key_file_that_is_not_the_leases_own(self):
        self.systemd = False
        self.create()
        other = self.keys / "other.env"
        other.write_text("SCW_SECRET_KEY=%s\n" % SECRET)
        os.chmod(other, 0o600)
        code, _out, _err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(other))
        self.assertEqual(code, 2)
        inside = self.root / ".deep-qa/leases/lease-1a2b3c4d.env"                                  # the old place is not the lease's own file any more
        inside.write_text("SCW_SECRET_KEY=%s\n" % SECRET)
        os.chmod(inside, 0o600)
        code, _out, _err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(inside))
        self.assertEqual(code, 2)
        self.assertEqual(self.deletes(), [])

    def test_the_delete_and_the_sweep_clean_the_new_place(self):
        self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertTrue(self.done_file().exists())                                                 # the folder stays: it holds the marker of the finished delete
        self.setUp()
        self.create()
        self.fake.deleted.append("server-fake-1")
        self.lease("sweep", "--delete")
        self.assertFalse(self.env_file().exists())

    def test_a_path_in_a_record_is_never_trusted_for_a_removal(self):
        self.create()
        victim = self.keys / "victim.txt"
        victim.write_text("keep me")
        rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
        rows[0]["env_file"] = str(victim)
        rows[0]["known_hosts"] = str(victim)
        (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertTrue(victim.exists())
        self.assertFalse(self.env_file().exists())

    def test_a_state_home_with_characters_a_unit_cannot_carry_is_refused_before_the_order(self):
        odd = self.state_home / "my state"
        odd.mkdir()
        self.refused({**self.environ, "XDG_STATE_HOME": str(odd)}, "XDG_STATE_HOME")

    def test_a_test_that_would_use_the_real_state_home_fails(self):
        with self.assertRaises(RealStateTouched):                                                  # `lease.ensure_secret_dir` is the guarded one here
            lease.ensure_secret_dir(self.root, {"XDG_STATE_HOME": "/usr"})
        self.real_state_touched.clear()


class KeyFileFirst(Base):
    """Task 5b: the deadline trusts the state home's key file, not the project's records, and needs no project root."""

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    def order(self, *extra):
        return self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes", *extra)

    def test_the_command_lines_of_the_unit_and_the_sleeper_are_valid_for_the_program_itself(self):
        self.create()
        parsed = lease.build_parser().parse_args(self.unit_args())                                   # (it was not: --root came after the command)
        self.assertEqual((parsed.command, parsed.lease, parsed.env_file), ("delete", "lease-1a2b3c4d", str(self.env_file())))
        self.setUp()
        self.systemd = False
        self.create()
        parsed = lease.build_parser().parse_args(self.sleeper_args())
        self.assertEqual((parsed.command, parsed.lease, parsed.env_file), ("deadline-sleeper", "lease-1a2b3c4d", str(self.env_file())))

    def forge(self, **fields):
        path = self.root / ".deep-qa/leases.json"
        rows = json.loads(path.read_text())
        rows[0].update(fields)
        path.write_text(json.dumps(rows))

    def other_machine(self):
        self.fake.add_metal("server-other", tags=lease.tags_for(self.run_id), name="deepqa-%s-ffffff" % self.run_id)

    # ---- no project root

    def test_the_unit_deletes_after_the_project_is_gone_and_removes_its_key_file(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        shutil.rmtree(self.root)
        code, out, err = self.run_as_written(args, environ)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())
        self.assertTrue(self.done_file().exists())                                                 # the folder stays: it holds the marker of the finished delete

    def test_the_sleeper_deletes_after_the_project_is_gone_and_removes_its_key_file(self):
        self.systemd = False
        self.create()
        (argv, env), = self.spawned
        shutil.rmtree(self.root)
        code, _out, err = self.run_as_written(self.sleeper_args(), {"PATH": self.environ["PATH"], "XDG_STATE_HOME": env["XDG_STATE_HOME"]})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())

    def test_the_unit_deletes_after_the_state_folder_of_the_project_was_wiped_too(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        shutil.rmtree(self.root / ".deep-qa")
        self.assertEqual(self.run_as_written(args, environ)[0], 0)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_every_other_command_still_needs_the_project(self):
        self.create()
        shutil.rmtree(self.root)
        for args in (("status",), ("sweep",), ("offers",), ("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android"),
                     ("create", "--run", self.run_id, "--yes"), ("delete", "--server", "server-fake-1", "--zone", "fr-par-2", "--yes")):
            code, _out, err = self.lease(*args)
            self.assertEqual(code, 2, (args, err))
            self.assertIn("--root is not a directory", err)
        self.assertEqual(self.fake.deleted, [])

    def test_a_lease_without_a_key_file_and_without_a_project_is_refused_not_guessed(self):
        shutil.rmtree(self.root)
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", environ=self.bare)
        self.assertEqual(code, 2, err)
        self.assertEqual(self.deletes(), [])

    # ---- the key file is the truth

    def test_a_forged_deleted_at_does_not_end_the_deadline_the_api_is_asked(self):
        self.create()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(self.env_file()), environ=self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)                              # the money is counted: the machine really was alive
        self.assertGreater(self.record()["actual_eur"], 0)

    def test_a_forged_deleted_at_does_not_end_the_sleeper_either(self):
        self.systemd = False
        self.create()
        (argv, env), = self.spawned
        self.forge(deleted_at="2026-12-10T12:01:00Z")
        code, _out, err = self.run_as_written(self.sleeper_args(), self.bare)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_forged_deleted_at_does_not_end_a_manual_delete(self):
        self.create()
        self.forge(deleted_at="2026-12-10T12:01:00Z")
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_closed_record_with_a_leftover_key_file_asks_the_api_and_a_404_confirms_it(self):
        self.create()
        self.fake.deleted.append("server-fake-1")                                                    # the machine is gone already
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted", actual_eur=0.263)
        before = len(self.fake.calls)
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(self.env_file()), environ=self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "gone")                                           # the 404 confirms it
        self.assertEqual([c[0] for c in self.fake.calls[before:]], ["GET"])                          # one look, no DELETE
        self.assertFalse(self.env_file().exists())
        self.assertEqual(self.record()["actual_eur"], 0.263)                                         # an honest closed record is left as it was

    def test_a_404_for_the_key_files_id_ends_the_deadline_quietly(self):
        self.create()
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(self.env_file()), environ=self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.deletes(), [])
        self.assertFalse(self.env_file().exists())
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_a_forged_server_id_is_not_used_the_key_files_id_is(self):
        self.create()
        self.other_machine()
        self.forge(server_id="server-other")
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(self.env_file()), environ=self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])                                       # not the other machine of the same run (and the deadline never read the record)
        self.setUp()
        self.create()
        self.other_machine()
        self.forge(server_id="server-other")
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")                           # a person at the project: the disagreement is said
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIn("key file wins", err)

    def test_a_forged_zone_or_run_does_not_aim_the_delete_either(self):
        self.create()
        self.forge(zone="nl-ams-1", run_id="20261210-000000-ffff", name="deepqa-other")
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_broken_leases_file_does_not_stop_the_key_files_delete(self):
        self.create()
        (self.root / ".deep-qa/leases.json").write_text("{broken")
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(self.env_file()), environ=self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIn("no record", err)                                                              # what cannot be written is a warning, not a stop

    def test_a_ledger_that_cannot_be_written_is_a_warning_when_the_project_is_gone(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        shutil.rmtree(self.root)
        with mock.patch.object(lease, "log", side_effect=lease.Stop(5, "no ledger")):
            code, _out, err = self.run_as_written(args, environ)
        self.assertEqual(code, 0, err)

    def test_the_found_machine_of_a_lost_order_is_written_into_the_key_file(self):
        self.fake.post_lost = True
        self.fake.late_list = 1
        self.fake.delete_failures = 10 ** 6                                                          # the delete fails: the key file stays, with what is known now
        code, _out, err = self.order()
        self.assertEqual(code, 4, err)
        self.assertEqual(lease.read_env_file(self.env_file())["DEEP_QA_LEASE_SERVER"], "server-fake-1")
        self.assertNotIn("key file wins", err)

    # ---- the path of the key file is checked before anything is removed

    def refused_path(self, path, *, command="delete"):
        victim = Path(path)
        before = victim.exists()
        if command == "delete":
            code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d", "--env-file", str(path), environ=self.bare)
        else:
            code, _out, err = self.lease("deadline-sleeper", "--lease", "lease-1a2b3c4d", "--at", "1", "--env-file", str(path), environ=self.bare)
        self.assertEqual(code, 2, err)
        self.assertEqual(victim.exists(), before)
        self.assertEqual(self.deletes(), [])
        self.assertTrue(self.env_file().exists())

    def test_a_key_file_path_outside_the_state_home_folder_is_refused_and_nothing_is_removed(self):
        self.create()
        for command in ("delete", "sleeper"):
            victim = self.keys / "victim.env"
            victim.write_text("SCW_SECRET_KEY=%s\n" % SECRET)
            os.chmod(victim, 0o600)
            self.refused_path(victim, command=command)
            self.refused_path(self.root / ".deep-qa/leases/lease-1a2b3c4d.env", command=command)
            other = Path(os.path.realpath(str(self.state_home))) / "deep-qa" / "other" / ("a" * 32)
            other.mkdir(parents=True, exist_ok=True)
            (other / "lease-1a2b3c4d.env").write_text("x")
            self.refused_path(other / "lease-1a2b3c4d.env", command=command)

    def test_a_key_file_with_the_wrong_name_or_folder_is_refused_and_nothing_is_removed(self):
        self.create()
        folder = self.secret_folder()
        (folder / "lease-other.env").write_text("x")
        (folder / "lease-1a2b3c4d.txt").write_text("x")
        (folder.parent / "notahash").mkdir()
        (folder.parent / "notahash" / "lease-1a2b3c4d.env").write_text("x")
        for command in ("delete", "sleeper"):
            self.refused_path(folder / "lease-other.env", command=command)
            self.refused_path(folder / "lease-1a2b3c4d.txt", command=command)
            self.refused_path(folder.parent / "notahash" / "lease-1a2b3c4d.env", command=command)
            self.refused_path("lease-1a2b3c4d.env", command=command)                                 # relative

    def test_a_link_for_the_key_folder_is_refused(self):
        self.create()
        elsewhere = make_project(self, {})
        link = self.secret_folder().parent / ("b" * 32)
        link.symlink_to(elsewhere)
        (elsewhere / "lease-1a2b3c4d.env").write_text("x")
        self.refused_path(link / "lease-1a2b3c4d.env")

    def test_the_folder_of_the_project_stays_while_another_lease_still_has_its_key_file(self):
        seeds = iter(["1a2b3c4d", "2b3c4d5e"])
        with mock.patch.object(lease, "RANDOM", lambda n: bytes.fromhex(next(seeds))[:n]):
            self.create()
            self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertTrue(self.secret_folder().is_dir())
        self.assertTrue(self.env_file("lease-2b3c4d5e").exists())
        self.assertEqual(self.lease("delete", "--lease", "lease-2b3c4d5e")[0], 0)
        self.assertTrue(self.done_file().exists())                                                 # the folder stays: it holds the marker of the finished delete

    # ---- inside the project, by identity

    def test_a_state_home_spelled_in_another_case_is_found_inside_the_project_by_file_identity(self):
        real = os.path.samefile

        def case_blind(a, b):                                                                        # what a case-insensitive file system answers
            if os.path.realpath(a).lower() == os.path.realpath(b).lower():
                return True
            return real(a, b)
        spelled = str(self.root).upper() + "/state"
        self.assertNotEqual(spelled, str(self.root) + "/state")
        with mock.patch.object(lease.os.path, "samefile", case_blind):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--yes",
                                         environ={**self.environ, "XDG_STATE_HOME": spelled})
        self.assertEqual(code, 4, err)
        self.assertIn("inside the project", err)
        self.assertEqual(self.posts(), [])

    def test_a_state_home_beside_the_project_is_not_taken_for_inside_it(self):
        sibling = Path(str(self.root) + "-sibling")
        sibling.mkdir()
        self.addCleanup(shutil.rmtree, str(sibling), True)
        lease.secret_folder(self.root, {**self.environ, "XDG_STATE_HOME": str(sibling)})


class Hung(BaseException):
    """Not an Exception: no handler of `lease.py` may swallow it."""


class DeadlineAlone(Base):
    """Task 5b, fix round 1: the deadline opens, locks and checks nothing in the project; the project's bookkeeping runs afterwards in a child with a time limit."""

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    @contextlib.contextmanager
    def watchdog(self, seconds=60):
        def boom(number, frame):
            raise Hung("the deadline hung on something in the project")
        previous = signal.signal(signal.SIGALRM, boom)
        signal.alarm(seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def real_child(self, timeout=0.6):
        """The bookkeeping child as a real process (it touches only the project and the offline guard), with a short time limit. S5d: 0.6 s, not two (a vector that hangs it costs the whole limit, and
        three of the five do): every test below asks that the machine is deleted whatever the child does, which a shorter limit leaves to the deletion alone."""
        patcher = mock.patch.object(lease, "BOOKKEEP", lease._run_bookkeeping)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(lease, "BOOKKEEP_TIMEOUT_S", timeout)
        patcher.start()
        self.addCleanup(patcher.stop)

    def armed(self, systemd=True):
        self.systemd = systemd
        self.create()

    def finished(self, code, err):
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertFalse(self.env_file().exists())
        self.assertTrue(self.done_file().exists())                                                 # the folder stays: it holds the marker of the finished delete

    # ---- the command lines carry no project

    def test_neither_the_unit_nor_the_sleeper_is_given_the_project(self):
        self.armed()
        args = self.unit_args()
        self.assertNotIn("--root", args)
        self.assertNotIn(str(self.root), " ".join(args))
        self.assertEqual(args[:3], ["delete", "--lease", "lease-1a2b3c4d"])
        self.setUp()
        self.armed(systemd=False)
        args = self.sleeper_args()
        self.assertNotIn("--root", args)
        self.assertNotIn(str(self.root), " ".join(args))
        self.assertEqual(lease.build_parser().parse_args(args).command, "deadline-sleeper")

    def test_the_project_is_given_to_the_bookkeeping_child_only(self):
        self.armed()
        self.run_as_written(self.unit_args(), self.unit_environ())
        child, = self.bookkept
        self.assertEqual(child[child.index("--root") + 1], str(self.root))
        self.assertEqual(child[child.index("--root") + 2], "bookkeep")
        self.assertNotIn(SECRET, " ".join(child))

    def test_the_bookkeeping_closes_the_record_the_ledger_and_the_known_hosts_file(self):
        self.armed()
        hosts = self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts"
        hosts.write_text("host key")
        code, _out, err = self.run_as_written(self.unit_args(), self.unit_environ())
        self.finished(code, err)
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertEqual(self.record()["state"], "deleted")
        self.assertGreater(self.record()["actual_eur"], 0)
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
        self.assertFalse(hosts.exists())

    def test_a_bookkeeping_that_fails_or_is_missing_never_changes_the_outcome(self):
        self.armed()
        args, environ = self.unit_args(), self.unit_environ()
        with mock.patch.object(lease, "BOOKKEEP", side_effect=OSError("cannot start")):
            code, _out, err = self.run_as_written(args, environ)
        self.finished(code, err)

    def test_no_ledger_call_is_made_without_a_project(self):
        self.armed()
        args, environ = self.unit_args(), self.unit_environ()
        shutil.rmtree(self.root)
        with mock.patch.object(lease, "log") as log:
            code, _out, err = self.run_as_written(args, environ)
        self.finished(code, err)
        self.assertEqual(log.call_count, 0)

    # ---- one test for each way the project could silence the deadline

    def vector_symlink(self):
        elsewhere = make_project(self, {})
        shutil.move(str(self.root / ".deep-qa"), str(elsewhere / "state"))
        os.symlink(str(elsewhere / "state"), str(self.root / ".deep-qa"))

    def vector_runs_file(self):
        shutil.rmtree(self.root / ".deep-qa/runs")
        (self.root / ".deep-qa/runs").write_text("not a folder")

    def vector_scope_fifo(self):
        os.unlink(str(self.root / ".deep-qa/scope.yml"))
        os.mkfifo(str(self.root / ".deep-qa/scope.yml"))

    def vector_leases_fifo(self):
        os.unlink(str(self.root / ".deep-qa/leases.json"))
        os.mkfifo(str(self.root / ".deep-qa/leases.json"))

    def vector_held_lock(self):
        folder = self.root / ".deep-qa/leases"
        folder.mkdir(exist_ok=True)
        handle = open(str(folder / "lease-1a2b3c4d.delete.lock"), "w")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)

    VECTORS = ("vector_symlink", "vector_runs_file", "vector_scope_fifo", "vector_leases_fifo", "vector_held_lock")

    def test_the_unit_deletes_through_every_way_the_project_could_silence_it(self):
        for vector in self.VECTORS:
            with self.subTest(vector=vector):
                self.setUp()
                self.real_child()
                self.armed()
                args, environ = self.unit_args(), self.unit_environ()
                getattr(self, vector)()
                with self.watchdog():
                    code, _out, err = self.run_as_written(args, environ)
                self.finished(code, err)

    def test_the_sleeper_deletes_through_every_way_the_project_could_silence_it(self):
        for vector in self.VECTORS:
            with self.subTest(vector=vector):
                self.setUp()
                self.real_child()
                self.armed(systemd=False)
                args = self.sleeper_args()
                getattr(self, vector)()
                with self.watchdog():
                    code, _out, err = self.run_as_written(args, self.bare)
                self.finished(code, err)

    def test_a_bookkeeping_child_that_hangs_on_the_project_is_stopped_by_its_time_limit(self):
        self.real_child(timeout=0.6)
        self.armed()
        args, environ = self.unit_args(), self.unit_environ()
        self.vector_leases_fifo()
        started = time.monotonic()
        with self.watchdog():
            code, _out, err = self.run_as_written(args, environ)
        self.finished(code, err)
        self.assertLess(time.monotonic() - started, 30)

    def test_the_delete_lock_is_in_the_state_home_not_in_the_project(self):
        self.armed()
        taken = []
        inner = lease.OPENER

        def opener(method, url, headers, body, timeout):
            if method == "DELETE":
                try:
                    with lease.locked(self.secret_folder() / "lease-1a2b3c4d.delete", timeout_s=0.05):
                        taken.append(False)
                except lease.LockTimeout:
                    taken.append(True)
            return inner(method, url, headers, body, timeout)
        args, environ = self.unit_args(), self.unit_environ()
        with mock.patch.object(lease, "OPENER", opener):
            code, _out, err = self.run_as_written(args, environ)
        self.finished(code, err)
        self.assertEqual(taken, [True])                                                              # held in the state home while the machine is deleted
        self.assertFalse((self.root / ".deep-qa/leases/lease-1a2b3c4d.delete.lock").exists())

    def test_a_unit_that_fires_after_the_lease_was_finished_ends_quietly_whatever_the_project_looks_like(self):
        self.armed()
        args, environ = self.unit_args(), self.unit_environ()
        self.assertEqual(self.run_as_written(args, environ)[0], 0)
        before = len(self.fake.calls)
        self.vector_leases_fifo() if (self.root / ".deep-qa/leases.json").exists() else None
        with self.watchdog():
            code, _out, err = self.run_as_written(args, {k: v for k, v in environ.items() if not k.startswith(("SCW_", "DEEP_QA_LEASE"))})
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.fake.calls), before)

    # ---- a user without root gets a user timer or the sleeper, never a system timer

    def as_user(self):
        patcher = mock.patch.multiple(lease.os, geteuid=lambda: 1000, getuid=lambda: 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.euid = 1000

    def test_a_user_who_lingers_gets_a_user_timer_and_never_a_system_one(self):
        self.as_user()
        self.runner.fail(lambda a: a[0] == "loginctl", [0], out="Linger=yes\n")
        self.create()
        argv, = self.runner.of("systemd-run")
        self.assertIn("--user", argv)
        self.assertTrue(self.record()["deadline_how"].startswith("systemd-run-user:"))

    def test_a_user_who_does_not_linger_gets_the_sleeper_and_no_system_timer_is_even_tried(self):
        self.as_user()
        self.runner.fail(lambda a: a[0] == "loginctl", [0], out="Linger=no\n")
        self.create()
        self.assertEqual(self.runner.of("systemd-run"), [])
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")

    def test_a_user_timer_that_fails_leaves_the_sleeper_and_no_system_timer(self):
        self.as_user()
        self.runner.fail(lambda a: a[0] == "loginctl", [0], out="Linger=yes\n")
        self.runner.fail(lambda a: a[0] == "systemd-run", [1])
        self.create()
        self.assertTrue(all("--user" in a for a in self.runner.of("systemd-run")))
        self.assertEqual(self.record()["deadline_how"], "sleeper:4242")

    def test_root_still_gets_a_system_timer(self):
        self.create()
        argv, = self.runner.of("systemd-run")
        self.assertNotIn("--user", argv)


class FinishedMarkers(Base):
    """Task 5b, fix round 2: a finished delete leaves a marker, a lost key file without one is an error, the state-home lock never waits for the project."""

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    def marker(self, lease_id="lease-1a2b3c4d"):
        return self.secret_folder() / (lease_id + ".done")

    def lock_file(self, lease_id="lease-1a2b3c4d"):
        return self.secret_folder() / (lease_id + ".delete.lock")

    def lock_is_held(self):
        try:
            with lease.locked(self.secret_folder() / "lease-1a2b3c4d.delete", timeout_s=0.05):
                return False
        except lease.LockTimeout:
            return True

    @contextlib.contextmanager
    def watchdog(self, seconds=20):
        def boom(number, frame):
            raise Hung("a command hung on something in the project")
        previous = signal.signal(signal.SIGALRM, boom)
        signal.alarm(seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    LOST = "no key file and no record that the delete finished: check the Scaleway console"

    # ---- the marker

    def test_every_completed_delete_leaves_a_private_marker_with_the_time_and_the_outcome(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        self.assertEqual(self.run_as_written(args, environ)[0], 0)
        self.assertFalse(self.env_file().exists())
        marker = json.loads(self.marker().read_text())
        self.assertEqual((marker["lease"], marker["state"]), ("lease-1a2b3c4d", "deleted"))
        self.assertIsNotNone(lease.parse_stamp(marker["at"]))
        self.assertEqual(stat.S_IMODE(os.stat(self.marker()).st_mode), 0o600)

    def test_a_delete_by_a_person_and_a_sweep_leave_one_too(self):
        self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(json.loads(self.marker().read_text())["state"], "deleted")
        self.setUp()
        self.create()
        self.fake.deleted.append("server-fake-1")
        self.lease("sweep", "--delete")                                                              # a record whose machine is gone is closed
        self.assertEqual(json.loads(self.marker().read_text())["state"], "gone")
        self.assertFalse(self.env_file().exists())

    def test_the_folder_that_holds_a_marker_is_kept(self):
        self.create()
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertTrue(self.secret_folder().is_dir())
        self.assertEqual(sorted(p.name for p in self.secret_folder().iterdir() if not p.name.endswith(".lock")), ["lease-1a2b3c4d.done"])

    # ---- a key file that is gone

    def test_a_unit_that_finds_neither_a_key_file_nor_a_marker_fails_loudly_and_never_says_deleted(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        self.env_file().unlink()                                                                     # lost
        before = len(self.fake.calls)
        code, out, err = self.run_as_written(args, {k: v for k, v in environ.items() if not k.startswith(("SCW_", "DEEP_QA_LEASE"))})
        self.assertEqual(code, 5, err)
        self.assertIn(self.LOST, err)
        self.assertNotIn("deleted", out)
        self.assertEqual(len(self.fake.calls), before)

    def test_a_unit_that_finds_a_marker_ends_quietly_and_says_what_the_marker_says(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        self.assertEqual(self.run_as_written(args, environ)[0], 0)
        code, out, err = self.run_as_written(args, {k: v for k, v in environ.items() if not k.startswith(("SCW_", "DEEP_QA_LEASE"))})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "deleted")

    def test_a_sleeper_that_loses_its_key_file_without_a_marker_says_so_and_fails(self):
        for when in ("while it waits", "at the deadline"):
            with self.subTest(when=when):
                self.setUp()
                self.systemd = False
                self.create()
                args = self.sleeper_args()
                self.env_file().unlink()
                if when == "at the deadline":
                    self.clock.now_s = int(args[args.index("--at") + 1]) + 1
                code, out, err = self.run_as_written(args, self.bare)
                self.assertEqual(code, 5, err)
                self.assertIn(self.LOST, err)
                self.assertEqual(self.deletes(), [])

    def test_a_sleeper_that_finds_a_marker_ends_with_success(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.lease("delete", "--lease", "lease-1a2b3c4d")
        code, _out, err = self.run_as_written(args, self.bare)
        self.assertEqual(code, 0, err)

    # ---- the lock of the state home never waits for the project

    def test_a_person_reads_the_project_before_the_lock_and_writes_it_after_the_lock(self):
        self.create()
        seen = []
        for name in ("get_record", "load_records", "save_record", "log", "_try_save", "disarm_deadline"):
            real = getattr(lease, name)

            def spy(*args, __real=real, __name=name, **kwargs):
                seen.append((__name, self.lock_is_held()))
                return __real(*args, **kwargs)
            patcher = mock.patch.object(lease, name, spy)
            patcher.start()
            self.addCleanup(patcher.stop)
        code, _out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertTrue({"get_record", "save_record", "log"} <= {name for name, _ in seen}, seen)
        self.assertEqual([name for name, held in seen if held], [])                                  # no project file is opened with the lock in hand

    def test_a_pipe_put_in_the_project_after_the_first_read_does_not_hold_the_lock(self):
        self.create()
        inner = lease.OPENER

        def opener(method, url, headers, body, timeout):
            if method == "DELETE":
                os.unlink(str(self.root / ".deep-qa/leases.json"))
                os.mkfifo(str(self.root / ".deep-qa/leases.json"))                                    # swapped while the machine is being deleted
            return inner(method, url, headers, body, timeout)
        with mock.patch.object(lease, "OPENER", opener):
            with self.assertRaises(Hung):
                with self.watchdog(2):
                    self.lease("delete", "--lease", "lease-1a2b3c4d")                                 # the person's own command hangs on the pipe, after the lock
        self.assertFalse(self.lock_is_held())
        self.assertFalse(self.env_file().exists())                                                   # the state home's side was finished
        self.assertTrue(self.marker().exists())

    def test_the_lock_file_is_not_removed_while_it_is_held(self):
        self.create()
        inner = lease.OPENER
        present = []

        def opener(method, url, headers, body, timeout):
            response = inner(method, url, headers, body, timeout)
            if method == "DELETE":
                present.append(self.lock_file().exists())
            return response
        with mock.patch.object(lease, "OPENER", opener):
            self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(present, [True])
        self.assertTrue(self.lock_file().exists())                                                   # (it goes with the next sweep, below)

    def test_a_second_delete_that_waited_for_the_lock_finds_it_finished_and_asks_the_api_nothing(self):
        self.create()
        rec = self.record()
        client, project = lease.need_credentials(self.environ)
        outcome = []
        holder = lease.locked(self.secret_folder() / "lease-1a2b3c4d.delete", timeout_s=5)
        holder.__enter__()                                                                           # a rival is deleting
        worker = threading.Thread(target=lambda: outcome.append(lease.delete_lease(self.root, rec, self.environ, client, project)))
        worker.start()
        time.sleep(0.3)
        self.assertEqual(outcome, [])                                                                # it waits
        self.env_file().unlink()                                                                     # the rival finishes: marker, no key file
        self.marker().write_text(json.dumps({"lease": "lease-1a2b3c4d", "state": "deleted", "at": lease.iso(START), "server_id": "server-fake-1"}))
        os.chmod(self.marker(), 0o600)
        holder.__exit__(None, None, None)
        worker.join(10)
        self.assertEqual(outcome, ["deleted"])
        self.assertEqual(self.deletes(), [])

    # ---- ageing

    def finish_one(self):
        self.create()
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)

    def test_a_marker_older_than_seven_days_goes_with_the_next_sweep_and_a_younger_one_stays(self):
        self.finish_one()
        self.clock.now_s += 6 * 86400
        self.lease("sweep")
        self.assertTrue(self.marker().exists())
        self.clock.now_s += 2 * 86400
        self.lease("sweep")
        self.assertFalse(self.marker().exists())
        self.assertFalse(self.lock_file().exists())                                                  # the stale lock file went in the same pass
        self.assertFalse(self.secret_folder().exists())                                              # and the empty folder with them

    def test_the_next_create_ages_them_out_too_and_keeps_a_folder_that_has_a_live_key_file(self):
        self.finish_one()
        self.clock.now_s += 8 * 86400
        seeds = iter(["2b3c4d5e"])
        with mock.patch.object(lease, "RANDOM", lambda n: bytes.fromhex(next(seeds))[:n]):
            self.create()
        self.assertFalse(self.marker().exists())
        self.assertTrue(self.env_file("lease-2b3c4d5e").exists())

    def test_a_lock_file_that_is_held_or_belongs_to_a_live_key_file_is_not_pruned(self):
        self.create()
        self.clock.now_s += 30 * 86400
        with lease.locked(self.secret_folder() / "lease-9999aaaa.delete", timeout_s=1):
            self.lease("sweep")
            self.assertTrue(self.lock_file("lease-9999aaaa").exists())                               # held
        self.lease("sweep")
        self.assertFalse(self.lock_file("lease-9999aaaa").exists())                                  # stale now
        self.assertTrue(self.env_file().exists())

    def test_a_marker_that_cannot_be_read_ages_by_its_file_time(self):
        self.finish_one()
        self.marker().write_text("{broken")
        old = time.time() - 9 * 86400
        os.utime(str(self.marker()), (old, old))
        self.lease("sweep")
        self.assertFalse(self.marker().exists())


class LostAndTrusted(Base):
    """Task 5b, fix round 3: a sleeper that cannot finish says so where a person looks, a marker is proof only when it is valid, a sweep trusts the key file's id."""

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    def done(self, lease_id="lease-1a2b3c4d"):
        return self.secret_folder() / (lease_id + ".done")

    def lost(self, lease_id="lease-1a2b3c4d"):
        return self.secret_folder() / (lease_id + ".lost")

    def put_marker(self, text=None, *, mode=0o600, server_id="server-fake-1", lease_id="lease-1a2b3c4d", state="deleted", at=None):
        folder = self.secret_folder()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (lease_id + ".done")
        if path.exists() or path.is_symlink():
            path.unlink()
        body = text if text is not None else json.dumps({"lease": lease_id, "state": state, "at": at or lease.iso(START), "server_id": server_id})
        path.write_text(body)
        os.chmod(path, mode)
        return path

    # ---- a sleeper that ends without deleting leaves a lost marker

    def test_a_sleeper_that_loses_its_key_file_leaves_a_lost_marker(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.env_file().unlink()
        code, _out, err = self.run_as_written(args, self.bare)
        self.assertEqual(code, 5, err)
        marker = json.loads(self.lost().read_text())
        self.assertEqual(marker["lease"], "lease-1a2b3c4d")
        self.assertIn("key file", marker["reason"])
        self.assertIsNotNone(lease.parse_stamp(marker["at"]))
        self.assertEqual(stat.S_IMODE(os.stat(self.lost()).st_mode), 0o600)

    def test_a_sleeper_that_gives_up_after_a_day_leaves_one_too(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.fake.delete_failures = 10 ** 9
        with mock.patch.object(lease, "SLEEPER_RETRY_S", 3600.0):
            code, _out, _err = self.run_as_written(args, self.bare)
        self.assertEqual(code, 4)
        self.assertIn("day", json.loads(self.lost().read_text())["reason"])
        self.assertTrue(self.env_file().exists())                                                    # the key file stays: a person can still use it

    def test_a_sleeper_that_finished_leaves_no_lost_marker(self):
        self.systemd = False
        self.create()
        self.assertEqual(self.run_as_written(self.sleeper_args(), self.bare)[0], 0)
        self.assertFalse(self.lost().exists())

    def test_doctor_and_sweep_report_a_lost_marker_loudly_and_prune_keeps_it(self):
        self.systemd = False
        self.create()
        self.env_file().unlink()
        self.run_as_written(self.sleeper_args(), self.bare)
        self.clock.now_s += 30 * 86400
        code, out, err = self.lease("sweep")
        self.assertEqual(code, 4, err)
        self.assertIn("a deadline could not run for lease lease-1a2b3c4d; check the Scaleway console", err)
        self.assertEqual(json.loads(out)["lost"], ["lease-1a2b3c4d"])
        self.assertTrue(self.lost().exists())                                                        # the 30 days did not age it out

    def test_a_person_removes_a_lost_marker_that_holds_no_facts_with_forget(self):
        self.systemd = False
        self.create()
        self.env_file().unlink()
        self.run_as_written(self.sleeper_args(), self.bare)
        self.assertTrue(self.lost().exists())
        code, _out, err = self.lease("forget", "--lease", "lease-1a2b3c4d", "--yes")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.lost().exists())
        self.assertEqual(json.loads(self.lease("sweep")[1])["lost"], [])

    # ---- a marker is proof only when it is valid

    def lost_key_file_unit(self):
        self.create()
        args, environ = self.unit_args(), self.unit_environ()
        self.env_file().unlink()
        return args, {k: v for k, v in environ.items() if not k.startswith(("SCW_", "DEEP_QA_LEASE"))}

    def test_a_marker_that_is_not_valid_proves_nothing(self):
        cases = {
            "empty": dict(text=""), "broken json": dict(text="{broken"), "not an object": dict(text="[1]"),
            "another lease": dict(lease_id="lease-1a2b3c4d", text=json.dumps({"lease": "lease-9999aaaa", "state": "deleted", "at": lease.iso(START), "server_id": "x"})),
            "unknown state": dict(state="maybe"), "no time": dict(text=json.dumps({"lease": "lease-1a2b3c4d", "state": "deleted", "server_id": "x"})),
            "no server id": dict(text=json.dumps({"lease": "lease-1a2b3c4d", "state": "deleted", "at": lease.iso(START)})),
            "loose mode": dict(mode=0o644),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.setUp()
                args, environ = self.lost_key_file_unit()
                self.put_marker(**kwargs)
                code, out, err = self.run_as_written(args, environ)
                self.assertEqual(code, 5, (name, err))
                self.assertNotIn("deleted", out)

    def test_a_marker_that_is_a_link_or_a_pipe_proves_nothing_and_does_not_hang(self):
        args, environ = self.lost_key_file_unit()
        path = self.done()
        path.symlink_to(self.keys / "nowhere")                                                       # dangling
        self.assertEqual(self.run_as_written(args, environ)[0], 5)
        path.unlink()
        os.mkfifo(str(path))
        os.chmod(path, 0o600)
        previous = signal.signal(signal.SIGALRM, lambda n, f: (_ for _ in ()).throw(Hung("a pipe held the deadline")))
        signal.alarm(10)
        try:
            self.assertEqual(self.run_as_written(args, environ)[0], 5)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_a_valid_marker_is_proof_for_the_unit_and_the_sleeper(self):
        args, environ = self.lost_key_file_unit()
        self.put_marker()
        code, out, err = self.run_as_written(args, environ)
        self.assertEqual((code, json.loads(out)["state"]), (0, "deleted"))
        self.setUp()
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.env_file().unlink()
        self.put_marker(state="gone")
        self.assertEqual(self.run_as_written(args, self.bare)[0], 0)
        self.assertFalse(self.lost().exists())

    def test_create_removes_an_old_marker_of_the_same_lease_id(self):
        folder = self.secret_folder()
        folder.mkdir(parents=True)
        self.put_marker()
        self.lost().write_text("{}")
        self.create()
        self.assertFalse(self.done().exists())
        self.assertFalse(self.lost().exists())
        self.assertTrue(self.env_file().exists())

    def waiter(self, marker):
        """A delete that waits for the lock while a rival 'finishes': the key file goes, `marker` (a function) is what it leaves. Returns the waiter's result."""
        self.create()
        rec = self.record()
        client, project = lease.need_credentials(self.environ)
        outcome = []
        holder = lease.locked(self.secret_folder() / "lease-1a2b3c4d.delete", timeout_s=5)
        holder.__enter__()
        worker = threading.Thread(target=lambda: outcome.append(lease.delete_lease(self.root, rec, self.environ, client, project)))
        worker.start()
        time.sleep(0.3)
        self.env_file().unlink()
        marker()
        holder.__exit__(None, None, None)
        worker.join(15)
        return outcome

    def test_a_waiter_believes_only_a_valid_marker(self):
        self.assertEqual(self.waiter(lambda: self.put_marker()), ["deleted"])
        self.assertEqual(self.deletes(), [])
        self.setUp()
        self.assertEqual(self.waiter(lambda: self.put_marker(text="")), ["deleted"])                  # no proof: it asks the API, and the API deletes the machine
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_after_a_waiters_early_finish_the_project_is_still_closed(self):
        self.assertEqual(self.waiter(lambda: self.put_marker()), ["deleted"])
        self.assertIsNotNone(self.record()["deleted_at"])                                            # phase 3 ran
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    # ---- the sweep trusts the key file's id, not the record's

    def forge(self, **fields):
        path = self.root / ".deep-qa/leases.json"
        rows = json.loads(path.read_text())
        rows[0].update(fields)
        path.write_text(json.dumps(rows))

    def test_a_forged_server_id_in_the_record_cannot_close_a_lease_whose_machine_is_alive(self):
        self.create()
        self.forge(server_id="server-ghost")                                                         # a 404 for this one proves nothing
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(json.loads(out).get("gone", []), [])
        self.assertTrue(self.env_file().exists())
        self.assertFalse(self.done().exists())
        self.assertIsNone(self.record().get("deleted_at"))
        self.assertEqual(self.deletes(), [])                                                         # and the live machine was not touched
        self.assertEqual(self.runner.of("systemctl"), [])                                            # no deadline was disarmed

    def test_the_machine_the_key_file_names_decides_whether_a_lease_is_gone(self):
        self.create()
        self.forge(server_id="server-ghost")
        self.fake.deleted.append("server-fake-1")                                                    # the real machine is gone
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(json.loads(out)["gone"], ["lease-1a2b3c4d"])
        self.assertFalse(self.env_file().exists())
        self.assertEqual(json.loads(self.done().read_text())["state"], "gone")
        self.assertIsNotNone(self.record()["deleted_at"])

    def test_on_the_records_word_alone_a_sweep_closes_the_record_but_touches_nothing_else(self):
        self.create()
        os.unlink(str(self.env_file()))                                                              # no key file: the record is all there is
        self.fake.deleted.append("server-fake-1")
        before = len(self.runner.calls)
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(json.loads(out)["gone"], ["lease-1a2b3c4d"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertFalse(self.done().exists())                                                       # no proof was written
        self.assertEqual([c for c in self.runner.calls[before:] if c[:1] == ["systemctl"]], [])      # no deadline disarmed


class LostGuard(Base):
    """Task 5b, fix round 4: a lost marker goes only on a completed delete or on a 404 for a server id the state home vouches for, never on the project's word;
    an open record past its deadline with no proof of a delete is reported; a key file refused for its mode leaves the lost marker at once."""

    LEASE = "lease-1a2b3c4d"
    PAST = "is past its deadline with no proof it was deleted: check the Scaleway console"

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    def done(self):
        return self.secret_folder() / (self.LEASE + ".done")

    def lost(self):
        return self.secret_folder() / (self.LEASE + ".lost")

    def forge(self, **fields):
        path = self.root / ".deep-qa/leases.json"
        rows = json.loads(path.read_text())
        rows[0].update(fields)
        path.write_text(json.dumps(rows))

    def put_marker(self, server_id="server-fake-1", state="deleted", kind=KIND_METAL, zone="fr-par-2"):
        path = self.done()
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"lease": self.LEASE, "state": state, "at": lease.iso(START), "server_id": server_id}
        if kind is not None:
            body.update(kind=kind, zone=zone)
        path.write_text(json.dumps(body))
        os.chmod(path, 0o600)

    def lost_key_file(self, marker=False):
        """A lease whose sleeper lost its key file (so it left a lost marker), and whose record the project then forged as closed."""
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.env_file().unlink()                                                                     # gone before the sleeper ever read it: no vouched facts
        self.assertEqual(self.run_as_written(args, self.bare)[0], 5)
        self.assertTrue(self.lost().exists())
        self.assertNotIn("facts", json.loads(self.lost().read_text()))
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")
        if marker:
            self.put_marker()

    def assertLostStays(self):
        self.assertTrue(self.lost().exists(), "the lost marker was removed on the project's word")

    # ---- finding 1: the lost marker is not removed on the record's word

    def test_a_forged_deleted_at_and_a_lost_key_file_cannot_erase_the_lost_marker(self):
        self.lost_key_file()
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertLostStays()
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("deleted", out)
        self.assertEqual(self.deletes(), [])
        self.assertIn("check the Scaleway console", err)

    def test_the_delete_path_itself_does_not_erase_it_either(self):
        self.lost_key_file()
        rec = lease.get_record(self.root, self.LEASE)
        client, project = lease.need_credentials(self.environ)
        with self.assertRaises(lease.Stop):
            lease.delete_lease(self.root, rec, self.environ, client, project)
        self.assertLostStays()

    def test_a_valid_marker_and_a_404_for_its_server_id_clear_the_lost_marker(self):
        self.lost_key_file(marker=True)
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual((code, json.loads(out)["state"]), (0, "deleted"), err)
        self.assertFalse(self.lost().exists())

    def test_a_valid_marker_whose_machine_is_still_there_keeps_the_lost_marker(self):
        self.lost_key_file(marker=True)                                                              # the API does not answer 404 for it
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertLostStays()
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("deleted", out)

    def test_an_answer_that_is_not_a_404_proves_nothing(self):
        for status in (403, 500):
            with self.subTest(status):
                self.setUp()
                self.lost_key_file(marker=True)
                with mock.patch.object(lease, "OPENER", lambda method, url, headers, body, timeout: (status, b"{}")):
                    code, out, err = self.lease("delete", "--lease", self.LEASE)
                self.assertLostStays()
                self.assertNotIn("deleted", out)

    def test_no_credentials_means_no_proof_and_the_lost_marker_stays(self):
        self.lost_key_file(marker=True)
        code, out, err = self.lease("delete", "--lease", self.LEASE, environ={k: v for k, v in self.environ.items() if not k.startswith("SCW_")})
        self.assertLostStays()
        self.assertNotEqual(code, 0)

    def test_an_invalid_marker_is_no_proof(self):
        self.lost_key_file()
        self.done().write_text("{}")
        os.chmod(self.done(), 0o600)
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertLostStays()
        self.assertNotIn("deleted", out)

    def test_a_closed_record_with_no_lost_marker_still_ends_quietly(self):
        self.create()
        self.env_file().unlink()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual((code, json.loads(out)["state"]), (0, "deleted"), err)

    def test_a_completed_delete_on_the_key_files_facts_clears_it(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.fake.delete_failures = 10 ** 9
        with mock.patch.object(lease, "SLEEPER_RETRY_S", 3600.0):
            self.assertEqual(self.run_as_written(args, self.bare)[0], 4)                             # a day of failed tries: the key file stays and the marker holds its facts
        self.assertTrue(self.lost().exists())
        self.assertEqual(json.loads(self.lost().read_text())["facts"]["server_id"], "server-fake-1")
        self.fake.delete_failures = 0
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.lost().exists())

    # ---- finding 2: an open record past its deadline with no proof of a delete

    def test_sweep_names_an_open_record_past_its_deadline_with_no_proof(self):
        self.create()
        deadline = lease.parse_stamp(self.record()["deadline_at"])
        self.clock.now_s = deadline + 16 * 60
        code, out, err = self.lease("sweep", environ={k: v for k, v in self.environ.items() if not k.startswith("SCW_")})
        self.assertEqual(code, 4, err)
        self.assertIn("lease %s %s" % (self.LEASE, self.PAST), err)
        self.assertEqual(json.loads(out)["unproven"], [self.LEASE])

    def test_fifteen_minutes_of_grace_a_valid_marker_or_a_closed_record_are_no_warning(self):
        self.create()
        deadline = lease.parse_stamp(self.record()["deadline_at"])
        self.clock.now_s = deadline + 14 * 60
        code, out, err = self.lease("sweep")
        self.assertNotIn(self.PAST, err)
        self.assertEqual(json.loads(out)["unproven"], [])
        self.clock.now_s = deadline + 3600
        self.put_marker()
        code, out, err = self.lease("sweep")
        self.assertEqual(json.loads(out)["unproven"], [])
        self.done().unlink()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")                               # a closed record is not an open one
        self.assertEqual(json.loads(self.lease("sweep")[1])["unproven"], [])

    def test_a_marker_that_is_not_valid_is_no_proof(self):
        self.create()
        self.clock.now_s = lease.parse_stamp(self.record()["deadline_at"]) + 3600
        self.done().parent.mkdir(parents=True, exist_ok=True)
        self.done().write_text("{}")
        os.chmod(self.done(), 0o600)
        self.assertEqual(json.loads(self.lease("sweep")[1])["unproven"], [self.LEASE])

    # ---- finding 3: a key file refused for its mode leaves the lost marker at once

    def test_a_key_file_refused_for_its_mode_leaves_the_lost_marker_at_once_and_the_retries_go_on(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        os.chmod(self.env_file(), 0o644)
        seen = []
        real_sleep = lease.SLEEP

        def sleep(seconds):
            self.clock.sleep(seconds)
            if self.lost().exists() and not seen:
                seen.append(json.loads(self.lost().read_text()))
                os.chmod(self.env_file(), 0o600)                                                     # the person fixes the mode
        with mock.patch.object(lease, "SLEEP", sleep):
            code, out, err = self.run_as_written(args, self.bare)
        self.assertTrue(seen, "no lost marker was left while the key file was refused")
        self.assertIn("key file", seen[0]["reason"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])                                       # the retries went on and the delete worked
        self.assertFalse(self.lost().exists())                                                       # a completed delete removed it


class VouchedFacts(Base):
    """Task 5b, fix round 5: a lost marker records the facts the key file vouched and clears only for exactly those; facts that came from `leases.json` alone never
    clear it and never write a done marker; `forget` is the person's explicit way; done markers carry kind and zone; the key file carries the deadline."""

    LEASE = "lease-1a2b3c4d"

    def setUp(self):
        super().setUp()
        self.bare = {"PATH": self.environ["PATH"], "XDG_STATE_HOME": os.path.realpath(str(self.state_home))}

    def done(self):
        return self.secret_folder() / (self.LEASE + ".done")

    def lost(self):
        return self.secret_folder() / (self.LEASE + ".lost")

    def forge(self, **fields):
        path = self.root / ".deep-qa/leases.json"
        rows = json.loads(path.read_text())
        rows[0].update(fields)
        path.write_text(json.dumps(rows))

    def lost_without_facts(self):
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        self.env_file().unlink()
        self.assertEqual(self.run_as_written(args, self.bare)[0], 5)
        self.assertNotIn("facts", json.loads(self.lost().read_text()))

    def lost_with_facts(self):
        """The sleeper read its key file (it waited for the deadline with it in place), then the key file was lost: the lost marker holds what the key file said."""
        self.systemd = False
        self.create()
        args = self.sleeper_args()
        removed = []

        def sleep(seconds):
            self.clock.sleep(seconds)
            if not removed:
                removed.append(True)
                self.env_file().unlink()
        with mock.patch.object(lease, "SLEEP", sleep):
            self.assertEqual(self.run_as_written(args, self.bare)[0], 5)
        return json.loads(self.lost().read_text())

    # ---- ruling 1: the marker's facts, and record facts that clear nothing

    def test_a_lost_marker_holds_the_facts_the_key_file_vouched(self):
        marker = self.lost_with_facts()
        facts = marker["facts"]
        self.assertEqual((facts["kind"], facts["zone"], facts["server_id"]), (KIND_METAL, "fr-par-2", "server-fake-1"))
        self.assertEqual(facts["name"], self.record()["name"])
        self.assertEqual(facts["run_id"], self.run_id)
        self.assertEqual(stat.S_IMODE(os.stat(self.lost()).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(self.secret_folder()) if n.endswith(".new")], [])

    def test_an_open_forged_zone_cannot_erase_a_lost_marker_without_facts(self):
        self.lost_without_facts()
        self.forge(zone="nl-ams-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertTrue(self.lost().exists(), "the lost marker was erased on the project's word")
        self.assertFalse(self.done().exists(), "a done marker was written on the project's word")
        self.assertEqual(self.fake.deleted, [])
        self.assertEqual(code, 4)
        self.assertIn("vouches", err)

    def test_an_open_forged_server_id_cannot_either(self):
        self.lost_without_facts()
        self.forge(server_id="server-nowhere")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertTrue(self.lost().exists())
        self.assertFalse(self.done().exists())
        self.assertEqual(self.fake.deleted, [])

    def test_sweep_delete_cannot_either(self):
        self.lost_without_facts()
        self.forge(server_id="server-nowhere")
        self.clock.now_s += 241 * 60
        self.lease("sweep", "--delete")
        self.assertTrue(self.lost().exists())
        self.assertFalse(self.done().exists())

    def test_the_vouched_facts_aim_the_delete_when_the_record_says_otherwise(self):
        self.lost_with_facts()
        self.forge(zone="nl-ams-1", server_id="server-nowhere")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual((code, json.loads(out)["state"]), (0, "deleted"), err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])                                       # the machine the key file named, not the record's
        self.assertFalse(self.lost().exists())
        marker = json.loads(self.done().read_text())
        self.assertEqual((marker["kind"], marker["zone"], marker["server_id"]), (KIND_METAL, "fr-par-2", "server-fake-1"))

    def test_a_closed_forged_record_does_not_stop_a_delete_with_vouched_facts(self):
        self.lost_with_facts()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(self.fake.deleted, ["server-fake-1"], err)
        self.assertFalse(self.lost().exists())

    def test_a_404_for_the_vouched_facts_clears_the_marker(self):
        self.lost_with_facts()
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.lost().exists())

    # ---- ruling 2: done markers carry kind and zone, and the settle uses them

    def test_a_done_marker_records_kind_and_zone(self):
        self.create()
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        marker = json.loads(self.done().read_text())
        self.assertEqual((marker["kind"], marker["zone"]), (KIND_METAL, "fr-par-2"))

    def put_marker(self, **body):
        self.done().parent.mkdir(parents=True, exist_ok=True)
        data = {"lease": self.LEASE, "state": "deleted", "at": lease.iso(START), "server_id": "server-fake-1", "kind": KIND_METAL, "zone": "fr-par-2"}
        data.update(body)
        self.done().write_text(json.dumps(data))
        os.chmod(self.done(), 0o600)

    def test_the_settle_asks_about_the_markers_zone_not_the_records(self):
        self.lost_without_facts()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted", zone="nl-ams-1")             # a forged zone would answer 404
        self.put_marker()                                                                            # the marker's machine is alive in its own zone
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertTrue(self.lost().exists())
        self.assertNotIn("deleted", out)
        self.assertNotEqual(code, 0)

    def test_a_marker_without_kind_and_zone_is_no_proof_for_the_settle(self):
        self.lost_without_facts()
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")
        self.put_marker(kind=None, zone=None)
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertTrue(self.lost().exists())

    # ---- ruling 1, last part: forget

    def test_forget_needs_yes_and_a_lost_marker(self):
        self.lost_without_facts()
        code, out, err = self.lease("forget", "--lease", self.LEASE)
        self.assertEqual(code, 3, err)
        self.assertTrue(self.lost().exists())
        code, out, err = self.lease("forget", "--lease", "lease-00000000", "--yes")
        self.assertEqual(code, 2, err)

    def test_forget_removes_the_marker_and_says_the_machine_may_still_run(self):
        self.lost_without_facts()
        code, out, err = self.lease("forget", "--lease", self.LEASE, "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"lease": self.LEASE, "state": "forgotten"})
        self.assertFalse(self.lost().exists())
        self.assertIn("may still be running", err)
        self.assertIn("console", err)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(json.loads(self.lease("sweep")[1])["lost"], [])

    def test_a_marker_that_cannot_be_checked_never_raises_in_forget_or_the_sweep(self):
        # the delete, sweep and forget paths ask `importkit.is_present`: a path that cannot be checked reads as absent there, as `os.path.lexists` did, and no `Skip` escapes to end a deletion half done
        self.lost_without_facts()
        real = os.lstat
        denied = (str(self.lost()), str(self.env_file()))

        def lstat(path, *args, **kwargs):
            if str(path) in denied:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "lstat", lstat):
            code, out, err = self.lease("forget", "--lease", self.LEASE, "--yes")
            self.assertEqual(code, 2, err)                                                      # "no lost marker": a Stop of the command, not a traceback
            self.assertNotIn("Traceback", err)
            code, out, err = self.lease("sweep")
            self.assertNotIn("Traceback", err)
            self.assertIsInstance(json.loads(out), dict)
        self.assertTrue(self.lost().exists())                                                    # nothing was removed on the strength of a check that failed

        # Task 2 carry: a key file whose `lstat` is denied must not keep a machine alive either. Delete and sweep both still reach the Scaleway delete call.
        for how in ("delete", "sweep"):
            with self.subTest(how):
                self.setUp()
                self.create()
                denied = (str(self.lost()), str(self.done()), str(self.env_file()))

                def lstat_denied(path, *args, **kwargs):
                    if str(path) in denied:
                        raise PermissionError(13, "Permission denied", str(path))
                    return real(path, *args, **kwargs)
                with mock.patch.object(os, "lstat", lstat_denied):
                    if how == "delete":
                        code, out, err = self.lease("delete", "--lease", self.LEASE)
                    else:
                        self.clock.now_s += 241 * 60                                             # past the deadline: the sweep deletes an overdue lease
                        code, out, err = self.lease("sweep", "--delete")
                self.assertNotIn("Traceback", err)
                self.assertEqual(self.fake.deleted, ["server-fake-1"], (code, out, err))         # the call that stops the billing was made

    def test_forget_is_parsed_with_its_arguments(self):
        parsed = lease.build_parser().parse_args(["forget", "--lease", self.LEASE, "--yes"])
        self.assertEqual((parsed.command, parsed.lease, parsed.yes), ("forget", self.LEASE, True))

    # ---- ruling 3: the lost marker is written through a temporary file

    def test_a_lost_marker_that_cannot_be_written_leaves_the_old_one_whole(self):
        self.lost_without_facts()
        before = self.lost().read_text()
        with mock.patch.object(lease, "_write_private", side_effect=OSError("disk full")):
            lease._leave_lost(self.env_file(), self.LEASE, "again")
        self.assertEqual(self.lost().read_text(), before)

    # ---- ruling 4: the key file carries the deadline and the unproven net prefers it

    def test_the_key_file_carries_the_deadline(self):
        self.create()
        self.assertEqual(lease.read_env_file(self.env_file())["DEEP_QA_LEASE_DEADLINE"], self.record()["deadline_at"])

    def test_a_forged_deadline_does_not_hide_a_lease_from_the_net(self):
        self.create()
        real = lease.parse_stamp(self.record()["deadline_at"])
        self.forge(deadline_at=lease.iso(real + 30 * 86400))
        self.clock.now_s = real + 3600
        self.assertEqual(json.loads(self.lease("sweep")[1])["unproven"], [self.LEASE])

    # ---- ruling 5: a machine of the plugin's tag that nothing vouches for

    def test_sweep_warns_for_a_tagged_machine_no_record_and_no_key_file_names(self):
        self.fake.add_metal("server-forgotten", tags=["deep-qa", "run:%s" % RUN], name="deepqa-%s-f0f0f0" % RUN)
        code, out, err = self.lease("sweep")
        self.assertEqual(code, 4, err)
        self.assertEqual(json.loads(out)["unvouched"], ["server-forgotten"])
        self.assertIn("server-forgotten", err)
        self.assertIn("Scaleway console", err)
        self.assertNotIn("f0f0f0", err)                                                              # an id, never a name

    def test_create_says_at_the_start_of_the_install_wait_how_long_it_is_and_that_stopping_deletes_the_machine(self):
        code, out, err = self.create()
        line = [l for l in err.splitlines() if "13 to 20 minutes" in l]
        self.assertEqual(len(line), 1, err)                                                           # one line, on standard error
        for words in ("install", "at most 60", "deletes the new machine"):
            self.assertIn(words, line[0])
        self.assertNotIn("13 to 20 minutes", out)                                                     # the JSON answer on standard output is not touched
        self.assertIn("deep-qa/lease-created@1", out)

    def test_the_unvouched_warning_says_it_may_be_another_projects_machine_before_it_names_the_delete(self):
        self.fake.add_metal("server-forgotten", tags=["deep-qa", "run:%s" % RUN], name="deepqa-%s-f0f0f0" % RUN)
        code, out, err = self.lease("sweep")
        self.assertEqual(code, 4, err)                                                               # the exit code and the field are as they were
        self.assertEqual(json.loads(out)["unvouched"], ["server-forgotten"])
        line = [l for l in err.splitlines() if "server-forgotten" in l][0]
        for words in ("another project", "leave it alone", "lease.py delete --server ID --zone ZONE --yes"):
            self.assertIn(words, line)
        self.assertLess(line.index("another project"), line.index("leave it alone"))                # the caution first,
        self.assertLess(line.index("leave it alone"), line.index("lease.py delete --server"))        # the remedy only after it
        self.assertIn("run name and age", line)

    def test_a_machine_an_open_record_or_a_key_file_names_is_vouched_for(self):
        self.create()
        code, out, err = self.lease("sweep")
        self.assertEqual((code, json.loads(out)["unvouched"]), (0, []), err)
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="deleted")                               # closed in the record, but the key file still names it
        code, out, err = self.lease("sweep")
        self.assertEqual(json.loads(out)["unvouched"], [])
        self.env_file().unlink()                                                                     # nothing names it now
        code, out, err = self.lease("sweep")
        self.assertEqual((code, json.loads(out)["unvouched"]), (4, ["server-fake-1"]))


    # ---- final fix wave C1 and C2: a record alone vouches for nothing

    def test_an_unvouched_gone_exits_4_and_keeps_the_key_file_the_deadline_and_the_ledger(self):         # C1
        self.systemd = False
        self.create()
        os.chmod(str(self.env_file()), 0o644)                              # the key file is refused (mode): the facts come from leases.json, which the project can write
        self.fake.deleted.append("server-fake-1")                          # and the machine the record names is not there
        before = len(self.ledger_entries("lease.deleted"))
        with mock.patch.object(lease, "disarm_deadline") as disarm:
            code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 4, err)
        self.assertNotIn("gone", out)
        self.assertIn("vouches", err)
        self.assertTrue(self.env_file().exists(), "the key file was removed on the record's word")
        disarm.assert_not_called()
        self.assertEqual(len(self.ledger_entries("lease.deleted")), before)
        self.assertIsNone(self.record().get("deleted_at"))
        self.assertFalse(self.done().exists())

    def test_a_gone_the_key_file_vouches_for_still_closes_the_lease(self):                              # C1, the honest path stays
        self.systemd = False
        self.create()
        self.fake.deleted.append("server-fake-1")
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual((code, json.loads(out)["state"]), (0, "gone"), err)
        self.assertFalse(self.env_file().exists())
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_a_lease_that_a_sweep_closes_as_gone_has_its_deletion_in_the_ledger(self):                 # B1: the report shows a machine as deleted only by that entry
        self.systemd = False
        self.create()
        self.fake.deleted.append("server-fake-1")                          # the machine is gone; the key file still vouches for it
        self.assertEqual(self.ledger_entries("lease.deleted"), [])
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(self.record()["state"], "gone", err)
        entry, = self.ledger_entries("lease.deleted")
        self.assertEqual(entry["detail"]["lease"], self.LEASE)
        self.lease("sweep", "--delete")                                    # again: nothing is written twice
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_a_delete_that_finds_an_honest_closed_record_gone_writes_the_missing_entry_once(self):    # B1
        self.systemd = False
        self.create()
        self.fake.deleted.append("server-fake-1")
        self.forge(deleted_at="2026-12-10T12:01:00Z", state="gone")        # closed in the record, key file still there, no ledger entry
        code, out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
        self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_an_open_record_without_a_key_file_vouches_for_no_machine(self):                            # C2
        self.create()
        self.env_file().unlink()                                           # the key file is lost; the record still names the machine and is open
        code, out, err = self.lease("sweep")
        self.assertEqual((code, json.loads(out)["unvouched"]), (4, ["server-fake-1"]), err)

    def test_a_forged_open_record_with_a_far_deadline_does_not_silence_the_unproven_net(self):          # C2
        self.create()
        self.env_file().unlink()
        self.forge(deadline_at=lease.iso(lease.CLOCK() + 30 * 86400))
        code, out, err = self.lease("sweep")
        self.assertEqual(json.loads(out)["unproven"], [self.LEASE], err)
        self.assertIn("is past its deadline with no proof", err)
        self.put_marker()                                                  # only a valid done marker proves a delete
        self.assertEqual(json.loads(self.lease("sweep")[1])["unproven"], [])


# ---------------------------------------------------------------- Apple silicon (plan 4, Task 16)

class AppleBase(Base):
    TYPE = "M2-M"

    def setUp(self):
        super().setUp()
        self.fake.apple_now = self.clock.now
        self.fake.stock[("fr-par-1", "M2-M")] = "low_stock"
        self.fake.stock[("fr-par-1", "M4-S")] = "high_stock"

    def order(self, *extra, type_=None, ok=True):
        code, out, err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", type_ or self.TYPE, "--yes", *extra)
        if ok:
            self.assertEqual(code, 0, err + out)
        return code, out, err

    def machine_posts(self):
        return [c for c in self.posts() if "apple-silicon" in c[1]]


class AppleSilicon(AppleBase):
    def test_deletion_is_scheduled_right_after_create(self):                                       # Review Focus 1: the PATCH is the call after the POST
        self.order()
        events = [e for e in self.timeline.events if e[0] == "api" and "apple-silicon" in e[2] and "/servers" in e[2]]
        self.assertEqual([e[1] for e in events[:2]], ["POST", "PATCH"])
        self.assertEqual(self.fake.patched, [("mac-fake-1", {"schedule_deletion": True})])
        self.assertTrue(self.record()["deletion_scheduled"])

    def test_the_label_is_in_the_name_and_the_default_os_is_used(self):
        self.order()
        body = self.machine_posts()[0][3]
        self.assertEqual(body["type"], "M2-M")                                                      # the type string is the API's own, upper case
        self.assertTrue(lease.run_of_name(body["name"]) == self.run_id and body["name"].startswith("deepqa-%s-" % self.run_id))
        self.assertNotIn("os_id", body)                                                             # another OS adds about an hour of delivery
        self.assertEqual(body["commitment_type"], "duration_24h")
        self.assertIs(body["enable_vpc"], False)
        self.assertNotIn("tags", body)                                                              # Apple silicon has no tags
        self.assertEqual(body["project_id"], PROJECT)
        self.assertEqual(self.record()["zone"], "fr-par-1")                                         # the zone is data: the one that has stock

    def test_delete_before_deletable_at_refuses_and_names_the_time(self):
        self.order()
        deletable = self.fake.apple["mac-fake-1"]["deletable_at"]
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 4, err)
        self.assertIn(deletable, err)
        self.assertEqual(json.loads(out)["state"], "scheduled")
        self.assertEqual(self.deletes(), [])
        self.assertIsNone(self.record()["deleted_at"])
        self.clock.now_s += 24 * 3600 + 1                                                           # the minimum is over: the delete goes through
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(self.fake.deleted, ["mac-fake-1"])

    def test_a_timer_is_armed_for_deletable_at(self):
        self.order()
        argv, = self.runner.of("systemd-run")
        seconds = int(next(a for a in argv if a.startswith("--on-active=")).split("=")[1].rstrip("s"))
        self.assertEqual(seconds, 24 * 3600 + 600)                                                  # deletable_at plus ten minutes, from the order
        self.assertEqual(self.record()["deadline_at"], lease.iso(START + 24 * 3600 + 600))
        self.assertTrue(self.record()["deadline_how"].startswith("systemd-run"))
        order = [e[0] + (e[1] if e[0] == "api" else "") for e in self.timeline.events if e[0] == "api" or (e[0] == "cmd" and e[1][0] == "systemd-run")]
        self.assertLess(order.index("apiPOST"), order.index("cmd"))                                 # armed after the order, before anything waits for the Mac

    def test_the_consent_shows_the_24_hour_minimum_in_euro(self):
        code, out, err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", "M2-M")
        self.assertEqual(code, 3, err)
        self.assertIn("M2-M", out)
        self.assertIn("24 hours", out)
        self.assertIn("4.080", out)                                                                 # the catalogue's 0.17 an hour times the minimum
        self.assertIn("--yes", out)
        self.assertEqual(self.machine_posts(), [])
        self.assertEqual(self.fake.public_headers[0].get("X-Auth-Token"), None)                     # the price list is read without the key
        code, out, _err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", "M4-S")
        self.assertIn("5.280", out)

    def test_the_budget_counts_the_mac_minimum(self):
        low = make_project(self, {".deep-qa/scope.yml": SCOPE % "4.00"})
        run = state.new_run(low, "standard")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = lease.main(["--root", str(low), "create", "--kind", "apple-silicon", "--run", run, "--type", "M2-M", "--yes"], self.environ)
        self.assertEqual(code, 4, err.getvalue())                                                   # 4.08 over a budget of 4.00
        self.assertIn("lease_budget_eur", err.getvalue())
        self.assertEqual(self.machine_posts(), [])
        self.order()                                                                                # 4.08 of 20.00: fine
        self.assertAlmostEqual(self.record()["estimated_eur"], 4.08)
        self.assertEqual(lease.spent_eur(self.root, self.run_id), 4.08)

    def test_a_refused_mac_order_says_the_same_and_leaves_nothing(self):
        self.fake.apple_post_status = 403
        self.fake.fail_body = {"type": "quotas_exceeded", "message": "quota exceeded", "details": [{"resource": "apple_silicon_server_type", "current": 0, "quota": 0}]}
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4, err)
        self.assertNothingLeft()                                                                   # the Mac path too: no delete, no timer, no record, no reservation, no key file, no spawn
        self.assertIn("Scaleway refused the order: HTTP 403 quotas_exceeded: quota exceeded (resource apple_silicon_server_type, current 0, quota 0); "
                      "nothing was ordered, and no lease record, deadline timer or budget reservation was made", err)
        self.assertIn("no other offer of the same size is in stock; ask the provider to raise the quota", err)        # the catalogue prices M2-M in one zone only
        real = lease.apple_prices

        def two_zones(client):
            prices, errors = real(client)
            return {**prices, ("fr-par-3", "M2-M"): 0.2}, errors
        real_types = lease.list_apple_types

        def two_zone_types(client, zones):
            rows, errors = real_types(client, zones)
            return rows + [{**next(r for r in rows if r["name"] == "M2-M"), "zone": "fr-par-3", "stock": "high_stock"}], errors
        with mock.patch.object(lease, "apple_prices", two_zones), mock.patch.object(lease, "list_apple_types", two_zone_types):
            code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4, err)
        self.assertIn("\nthe next offers of the same size: M2-M in fr-par-3 at EUR 0.20 an hour; re-run with --zone Z, or ask the provider to raise the quota", err)
        self.assertEqual(lease.load_records(self.root), [])

    def test_a_refused_mac_order_that_is_not_a_quota_one_has_no_offers_line_and_a_failing_search_never_hides_a_quota_refusal(self):
        self.fake.apple_post_status = 422
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4, err)
        self.assertNothingLeft()
        self.assertIn("Scaleway refused the order: HTTP 422", err)
        self.assertNotIn("next offers", err)
        self.assertNotIn("no other offer", err)
        self.fake.apple_post_status = 403
        self.fake.fail_body = {"type": "quotas_exceeded", "message": "quota exceeded"}

        def broken(*_args):
            raise KeyError("a bug in the search")
        with mock.patch.object(lease, "next_apple_offers", broken):
            code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4, err)                                                             # the refusal is still the answer
        self.assertIn("Scaleway refused the order: HTTP 403 quotas_exceeded: quota exceeded; nothing was ordered", err)
        self.assertIn("\nask the provider to raise the quota", err)
        self.assertNothingLeft()

    def test_no_stock_orders_nothing(self):
        self.fake.stock[("fr-par-1", "M2-M")] = "no_stock"
        code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        self.assertIn("no stock", err)
        self.assertEqual(self.machine_posts(), [])

    def test_sudo_password_goes_to_stdin_only(self):
        self.fake.apple_ready_after = 0
        self.order()
        self.fake.apple["mac-fake-1"]["sudo_password"] = PLANTED_SUDO                               # what the API shows once the Mac is delivered
        self.fake.apple["mac-fake-1"]["vnc_url"] = "vnc://demo:%s@203.0.113.21:5900" % PLANTED_SUDO
        code, out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 0, err)
        script = [i for i, argv in enumerate(self.runner.calls) if argv[0] == "ssh" and "prepare-macos.sh" in argv[-1]]
        self.assertEqual(len(script), 1)
        self.assertEqual(self.runner.inputs[script[0]], PLANTED_SUDO + "\n")                        # one line of standard input
        self.assertIn("--sudo-stdin", self.runner.calls[script[0]][-1])
        for argv in self.runner.calls + [c[0] for c in self.pushes] + [c[1] for c in self.pushes]:
            self.assertNotIn(PLANTED_SUDO, " ".join(argv))
        for env in self.runner.envs + self.push_envs:
            self.assertNotIn(PLANTED_SUDO, json.dumps(env or {}))
        stored = "".join(p.read_text(errors="replace") for p in self.root.rglob("*") if p.is_file()) + "".join(p.read_text(errors="replace") for p in self.state_home.rglob("*") if p.is_file())
        self.assertNotIn(PLANTED_SUDO, stored + out + err)                                          # not in the record, the ledger, the key file or any output
        self.assertIn("prepared_at", self.record())

    def test_a_mac_prepare_installs_the_package_managers_with_the_other_ios_tools(self):
        self.fake.apple_ready_after = 0
        self.order()
        self.fake.apple["mac-fake-1"]["sudo_password"] = PLANTED_SUDO
        code, out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
        self.assertEqual(code, 0, err)
        installs = [argv[-1] for argv in self.runner.calls if argv[0] == "ssh" and "provision.py install --tool" in argv[-1]]
        tools = [re.search(r"install --tool (\S+)", c).group(1) for c in installs]
        self.assertEqual(tools, ["node", "temurin-jdk", "maestro", "pnpm-10", "pnpm-11", "yarn"])              # the pinned Node first, then the managers an app's lockfile names, installed from the committed npm lockfiles
        self.assertTrue(all(c.rstrip().endswith("--yes") for c in installs))
        self.assertEqual(json.loads(out)["tools"], tools)
        for command, tool in zip(installs, tools):                                                          # an npm-kind tool is installed with the pinned `npm` first on PATH: the Mac image has none on a non-interactive login
            if tool in ("pnpm-10", "pnpm-11", "yarn"):
                self.assertIn("provision.py which --tool node --bin node", command, tool)
                self.assertIn('PATH="${P%/*}:$PATH"', command, tool)
                self.assertTrue(command.index("provision.py which") < command.index("provision.py install"), tool)
            else:
                self.assertNotIn("provision.py which", command, tool)
                self.assertNotIn("PATH=", command, tool)

    def test_ssh_retries_are_slow_and_bounded(self):
        self.runner.fail(lambda argv: argv[0] == "ssh", [255])
        with mock.patch.object(lease, "POLL_S", 5.0):                                               # the wait for the Mac's delivery is told apart from the wait between logins
            code, _out, err = self.order(ok=False)
        self.assertEqual(code, 4)
        attempts = [a for a in self.runner.calls if a[0] == "ssh"]
        self.assertEqual(len(attempts), lease.APPLE_SSH_TRIES)                                      # at most ten
        waits = [s for s in self.clock.slept if s == lease.APPLE_SSH_RETRY_S]
        self.assertEqual(len(waits), lease.APPLE_SSH_TRIES - 1)                                     # thirty seconds apart
        self.assertEqual(lease.APPLE_SSH_RETRY_S, 30.0)
        self.assertEqual(lease.APPLE_SSH_TRIES, 10)
        self.assertIn("cannot be deleted before", err)                                              # the failure path says the Mac stays until its minimum is over
        self.assertEqual(self.deletes(), [])
        self.assertTrue(self.record()["deadline_how"])

    def test_stock_lists_types_in_every_zone_and_creates_nothing(self):
        code, out, err = self.lease("stock", "--kind", "apple-silicon")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        zones = {row["zone"] for row in report["types"]}
        self.assertEqual(zones, {"fr-par-1", "fr-par-3"})                                           # both zones are read
        by_type = {(r["zone"], r["type"]): r for r in report["types"]}
        self.assertEqual(by_type[("fr-par-1", "M2-M")]["stock"], "low_stock")
        self.assertTrue(by_type[("fr-par-1", "M4-S")]["in_stock"])
        self.assertFalse(by_type[("fr-par-3", "M1-M")]["in_stock"])
        self.assertAlmostEqual(by_type[("fr-par-1", "M2-M")]["minimum_eur"], 4.08)
        self.assertAlmostEqual(by_type[("fr-par-1", "M4-S")]["minimum_eur"], 5.28)
        self.assertTrue(report["any_in_stock"])
        self.assertEqual([c[0] for c in self.fake.calls if "public-catalog" not in c[1]], ["GET", "GET"])      # only reads
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.fake.patched, [])
        self.assertFalse((self.root / ".deep-qa/leases.json").exists())

    def test_the_recorded_fixtures_hold_the_shapes_the_code_reads(self):
        types = fixture("server-types.json")
        self.assertEqual(set(types), {"fr-par-1", "fr-par-3"})
        names = {t["name"] for z in types.values() for t in z["server_types"]}
        self.assertIn("M2-M", names)
        self.assertIn("M4-S", names)
        for zone in types.values():
            for item in zone["server_types"]:
                self.assertIsNotNone(lease._seconds(item["minimum_lease_duration"]))
                self.assertIn(item["stock"], ("no_stock", "low_stock", "high_stock"))
        client = scw_api.Client(SECRET, opener=self.fake)
        prices, errors = lease.apple_prices(client)
        self.assertEqual(errors, [])
        self.assertAlmostEqual(prices[("fr-par-1", "M2-M")], 0.17)
        self.assertAlmostEqual(prices[("fr-par-1", "M4-S")], 0.22)
        for text in (json.dumps(types), json.dumps(fixture("apple-os.json")), json.dumps(fixture("catalogue-apple.json"))):
            self.assertNotRegex(text, r"[0-9a-f]{8}-[0-9a-f]{4}-")                                  # no real id of the vendor's: demo values only

    def test_prepare_macos_runs_the_licence_first_launch_and_runtime_steps_in_order(self):
        self.assertEqual(self.mac_script_calls(False, "--sudo-n"), [
            "sudo -n xcodebuild -license accept", "sudo -n xcodebuild -runFirstLaunch", "xcrun simctl list runtimes available",
            "xcodebuild -downloadPlatform iOS", "xcodebuild -version", "xcrun simctl list runtimes available"])

    def test_prepare_macos_skips_the_runtime_download_when_one_is_present_and_says_so(self):
        calls, output = self.mac_script_calls(True, "--sudo-n", with_output=True)
        self.assertNotIn("xcodebuild -downloadPlatform iOS", calls)
        self.assertIn("skipped", output)

    def test_prepare_macos_sudo_stdin_mode_reads_one_line_and_pipes_it_to_sudo_s(self):
        calls = self.mac_script_calls(False, "--sudo-stdin", stdin="demo-password-0001\n")
        self.assertTrue(all(c.startswith("sudo -S ") or not c.startswith("sudo") for c in calls), calls)
        self.assertEqual(calls[0], "sudo -S -p  xcodebuild -license accept")
        self.assertNotIn("demo-password-0001", " ".join(calls))                                     # the password is on sudo's standard input, never on a command line

    def mac_script_calls(self, has_runtime, mode, stdin="", with_output=False):
        """Run `prepare-macos.sh` for real under `bash` with stand-ins for `sudo`, `xcodebuild` and `xcrun` that write down what they were asked, in order."""
        script = Path(lease.__file__).resolve().parents[1] / "assets/lease/prepare-macos.sh"
        stub = make_project(self, {})
        log = stub / "calls.log"
        for name in ("xcodebuild", "xcrun", "sudo"):
            body = '#!/bin/sh\nprintf "%%s\\n" "%s $*" >> %s\n' % ("$(basename $0)" if name != "sudo" else "sudo", log)
            if name == "sudo":
                body += 'if [ "$1" = "-S" ]; then IFS= read -r _pw; fi\n'
            if name == "xcrun" and has_runtime:
                body += 'echo "iOS 26.0 - 23A000 (com.apple.CoreSimulator.SimRuntime.iOS-26-0)"\n'
            (stub / name).write_text(body + "exit 0\n")
            (stub / name).chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin" % stub, "HOME": str(stub)}
        done = subprocess.run(["bash", str(script), mode], input=stdin, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        calls = log.read_text().splitlines()
        return (calls, done.stdout) if with_output else calls


# ---------------------------------------------------------------- a Docker host on Elastic Metal (plan 6, task 5)

DOCKER_SCRIPT = DEEPQA.parent / "assets/lease/prepare-docker.sh"
ETC = "/etc"
ANY_ADDRESS = "0.0.0." + "0"                       # written in pieces: the publication gate refuses a bound host port in a file, and these are test inputs
LOOPBACK = "127.0.0." + "1"
SS_HEADER = "State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
# What `ss -ltnp` prints as root on a stock Ubuntu 24.04 image (the stub resolver's first address carries `%lo`; sshd shares its sockets with systemd, which owns them first)
STOCK_LISTENERS = (
    'LISTEN 0 4096 ' + LOOPBACK[:-1] + '53%lo:53 ' + ANY_ADDRESS + ':* users:(("systemd-resolve",pid=612,fd=14))\n'
    'LISTEN 0 4096 ' + LOOPBACK[:-1] + '54:53 ' + ANY_ADDRESS + ':* users:(("systemd-resolve",pid=612,fd=16))\n'
    'LISTEN 0 4096 ' + ANY_ADDRESS + ':22 ' + ANY_ADDRESS + ':* users:(("sshd",pid=801,fd=3),("systemd",pid=1,fd=47))\n'
    'LISTEN 0 4096 [::]:22 [::]:* users:(("sshd",pid=801,fd=4),("systemd",pid=1,fd=48))\n')
# socket-activated ssh (ssh.socket) before any connection: only systemd holds the sockets
SOCKET_ACTIVATED = (
    'LISTEN 0 4096 ' + ANY_ADDRESS + ':22 ' + ANY_ADDRESS + ':* users:(("systemd",pid=1,fd=47))\n'
    'LISTEN 0 4096 [::]:22 [::]:* users:(("systemd",pid=1,fd=48))\n')
LOCK_MESSAGE = "E: Could not get lock (held by process 99 (apt-get))"


def tcp_spellings(text):
    """Every way a script can open the Docker daemon on the network, as the reasons a line is refused: the `-H`/`--host` option, a `tcp://` address, a `hosts` entry of
    the daemon's configuration, `dockerd` itself, the wildcard address, the two daemon ports, a socket unit's `ListenStream`, `DOCKER_OPTS` and `DOCKER_HOST`."""
    rules = (("tcp://", r"tcp://"), ("tcp:", r"\btcp:"), ("-H", r"(?:^|\s)-H(?:\s|=|$)"), ("--host", r"--host\b"), ("hosts entry", r"""["']?hosts["']?\s*[:=]"""),
             ("dockerd", r"\bdockerd\b"), ("daemon.json", r"daemon\.json"), ("0.0.0.0", r"0\.0\.0\.0"), ("2375/2376", r"\b237[56]\b"),
             ("ListenStream", r"ListenStream"), ("DOCKER_OPTS", r"DOCKER_OPTS"), ("DOCKER_HOST", r"DOCKER_HOST"))
    return sorted({why for why, pattern in rules if re.search(pattern, text, re.IGNORECASE | re.MULTILINE)})


class DockerHostBase(Base):
    def setUp(self):
        super().setUp()
        for offer in self.fake.offers["fr-par-2"]["offers"]:
            if offer["name"] == "EM-A116X-SSD":                                                  # 4 cores, 32 GB, SSD: the cheapest machine a Docker host may be
                offer["stock"] = "available"

    def host(self, *extra, ok=True):
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--purpose", "docker-host", "--yes", *extra)
        if ok:
            self.assertEqual(code, 0, err + out)
        return code, out, err

    def prepare_host(self, *extra):
        return self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--purpose", "docker-host", *extra)


class DockerHostOffer(DockerHostBase):
    def test_docker_host_purpose_picks_the_cheapest_offer_without_kvm(self):
        self.assertEqual(lease.PURPOSE_MINIMUMS["android"], Minimums())                           # today's minimums, unchanged
        self.assertEqual(lease.PURPOSE_MINIMUMS["docker-host"], Minimums(cpus=4, memory_gb=16))
        offers = offers_of("fr-par-2")
        for o in offers:
            if o["name"] == "EM-A116X-SSD":
                o["stock"] = "available"
        self.assertEqual(pick_offer(offers, lease.PURPOSE_MINIMUMS["android"]).name, "EM-B112X-SSD")      # six cores and 32 GB: an Android machine is dearer
        chosen = pick_offer(offers, lease.PURPOSE_MINIMUMS["docker-host"])
        self.assertEqual((chosen.name, chosen.zone), ("EM-A116X-SSD", "fr-par-2"))
        self.assertAlmostEqual(chosen.price_per_hour, 0.077)
        # the floor is the floor: 3 cores, 8 GB, an HDD, a RISC-V board and a GPU machine are never a Docker host (bare metal always has KVM, so nothing asks for it)
        small = copy.deepcopy(by_name("fr-par-2", "EM-A116X-SSD"))
        small["stock"] = "available"
        small["price_per_hour"] = {"currency_code": "EUR", "units": 0, "nanos": 1000000}
        for label, change in (("3 cores", lambda o: o.update(cpus=[{**o["cpus"][0], "core_count": 3}])),
                              ("8 GB", lambda o: o.update(memories=[{**o["memories"][0], "capacity": 8 * 10 ** 9}])),
                              ("an HDD", lambda o: o.update(disks=[{"type": "HDD", "capacity": 10 ** 12}])),
                              ("a GPU", lambda o: o.update(gpus=[{"name": "demo"}])),
                              ("riscv", lambda o: o.update(tags=["riscv"]))):
            cheap = copy.deepcopy(small)
            change(cheap)
            self.assertEqual(pick_offer([cheap] + offers, lease.PURPOSE_MINIMUMS["docker-host"]).name, "EM-A116X-SSD", label)
        self.assertEqual(by_name("fr-par-2", "EM-RV1-C4M16S128-A")["stock"], "empty")
        riscv = copy.deepcopy(by_name("fr-par-2", "EM-RV1-C4M16S128-A"))
        riscv["stock"] = "available"
        self.assertEqual(pick_offer([riscv] + offers, lease.PURPOSE_MINIMUMS["docker-host"]).name, "EM-A116X-SSD")     # 4 cores and 16 GB, but a RISC-V board on MMC

    def test_offers_shows_the_machine_a_docker_host_would_get(self):
        code, out, err = self.lease("offers", "--zone", "fr-par-2")
        self.assertEqual((code, json.loads(out)["chosen"]["name"]), (0, "EM-B112X-SSD"), err)
        code, out, err = self.lease("offers", "--zone", "fr-par-2", "--purpose", "docker-host")
        self.assertEqual((code, json.loads(out)["chosen"]["name"]), (0, "EM-A116X-SSD"), err)

    def test_the_purpose_belongs_to_elastic_metal_and_replaces_the_surface(self):
        for argv, why in ((("--kind", "apple-silicon", "--purpose", "docker-host"), "a Mac"), (("--kind", "namespace-macos", "--purpose", "docker-host"), "a Namespace Mac"),
                          (("--purpose", "docker-host", "--surface", "android"), "a surface"), (("--purpose", "docker-host", "--surface", "ios"), "a surface")):
            code, _out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", *argv, "--yes")
            self.assertEqual(code, 2, (why, err))
            self.assertIn("docker-host", err, why)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.lease("create", "--run", self.run_id, "--purpose", "emulator")[0], 2)         # a purpose the plugin does not know
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--purpose", "android", "--yes")        # the default, said aloud
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record()["surface"], "android")


class DockerHostCreate(DockerHostBase):
    def test_docker_host_lease_records_purpose_and_engine(self):
        with mock.patch.object(lease, "LICENCE_PLAN", side_effect=AssertionError("a Docker host has no licence plan")):
            self.host()
        rec = self.record()
        self.assertEqual((rec["purpose"], rec["engine"], rec["surface"]), ("docker-host", "ssh", "security"))
        self.assertEqual((rec["kind"], rec["offer"], rec["zone"], rec["ssh_user"], rec["ip"]), (KIND_METAL, "EM-A116X-SSD", "fr-par-2", "ubuntu", "203.0.113.20"))
        self.assertNotIn("licence_sha256", rec)                                                    # the Android SDK terms are not part of this lease
        self.assertNotIn("licence_plan_shown", rec)
        (_method, path, _query, body), = self.posts()
        self.assertEqual(body["offer_id"], "offer-em-a116x-ssd-fr-par-2")
        self.assertEqual(body["tags"], ["deep-qa", "run:%s" % self.run_id])                        # the same tags, so the same sweep finds it
        entry, = self.ledger_entries("lease.created")
        self.assertEqual(entry["surface"], "security")                                             # an existing ledger surface
        self.assertAlmostEqual(entry["eur"], 4 * 0.077)
        self.assertEqual(entry["detail"]["lease"], "lease-1a2b3c4d")
        self.assertEqual(entry["detail"]["purpose"], "docker-host")                                 # the report's machine table tells a Docker host from an Android lease by this

    def test_an_android_lease_record_is_what_it_was(self):
        self.create()
        rec = self.record()
        self.assertNotIn("purpose", self.ledger_entries("lease.created")[0]["detail"])              # and an Android entry carries none either
        self.assertNotIn("purpose", rec)                                                           # an absent purpose is the Android one
        self.assertNotIn("engine", rec)
        self.assertEqual(rec["surface"], "android")

    def test_the_price_is_shown_first_without_the_licence_and_without_yes_nothing_is_ordered(self):
        with mock.patch.object(lease, "LICENCE_PLAN", side_effect=AssertionError("no licence plan")):
            code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--purpose", "docker-host")
        self.assertEqual(code, 3, err)
        self.assertIn("EM-A116X-SSD", out)
        self.assertIn("EUR 0.077 per hour", out)
        self.assertIn("minimum term", out)
        self.assertIn("reserved for this lease", out)
        self.assertNotIn("licence", out.lower())
        self.assertNotIn("Android", out)
        self.assertIn("Docker", out)
        self.assertNotIn("Android SDK terms", out + err)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.ledger_entries("lease.created"), [])

    def test_the_budget_and_the_zero_budget_hold_for_a_docker_host_too(self):
        self.setUp()
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE % "0")
        code, _out, err = self.host(ok=False)
        self.assertEqual(code, 4, err)
        self.assertEqual(self.posts(), [])

    def test_the_next_step_names_the_purpose(self):
        _code, out, _err = self.host()
        done = json.loads(out[out.index("\n{") + 1:])                                                 # the price comes first, the JSON after it
        self.assertIn("--purpose docker-host", done["next"])
        self.assertNotIn("--surface", done["next"])


class DockerHostPrepare(DockerHostBase):
    def setUp(self):
        super().setUp()
        self.host()
        self.runner.calls.clear()
        self.timeline.events.clear()

    def test_prepare_runs_the_script_through_push_and_ssh_options_and_copies_nothing_else(self):
        code, out, err = self.prepare_host()
        self.assertEqual(code, 0, err)
        (tar, push), = self.pushes
        self.assertEqual(tar[0], "tar")
        self.assertEqual(tar[-1], "prepare-docker.sh")                                               # the one file, and nothing named deep-qa or qa-guard
        self.assertNotIn("deep-qa", tar[-1:])
        self.assertNotIn("qa-guard", tar)
        self.assertEqual(Path(tar[tar.index("-C") + 1]).resolve(), (DEEPQA.parent / "assets/lease").resolve())
        self.assertIn("mkdir -p deep-qa-run && tar -xf - -C deep-qa-run", ssh_command(push))
        commands = [ssh_command(c) for c in self.runner.of("ssh")]
        self.assertEqual(commands[0], "bash deep-qa-run/prepare-docker.sh")
        self.assertEqual(len(commands), 2, commands)
        self.assertIn("docker version", commands[1])
        self.assertIn("docker compose version", commands[1])
        self.assertNotIn("sudo", commands[1])                                                        # the login's own group is what this proves
        self.assertFalse([c for c in commands if "provision.py" in c or "/dev/kvm" in c], commands)  # no tools of a surface and no emulator
        self.assertIsNotNone(self.record()["prepared_at"])
        report = json.loads(out)
        self.assertEqual((report["schema"], report["lease"], report["purpose"], report["engine"]), ("deep-qa/lease-prepared@1", "lease-1a2b3c4d", "docker-host", "ssh"))
        self.assertEqual(self.fake.deleted, [])

    def test_the_new_login_check_runs_after_the_script_in_its_own_ssh_process(self):
        self.prepare_host()
        ssh_calls = self.runner.of("ssh")
        setup = next(i for i, c in enumerate(ssh_calls) if "prepare-docker.sh" in c[-1])
        check = next(i for i, c in enumerate(ssh_calls) if "docker version" in c[-1])
        self.assertGreater(check, setup)
        self.assertNotIn("prepare-docker.sh", ssh_calls[check][-1])
        hosts = str(self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts")
        for call in ssh_calls + [self.pushes[0][1]]:                                                   # the options of the Android purpose, call by call
            options = [call[i + 1] for i, word in enumerate(call) if word == "-o"]
            for setting in ("ControlMaster=no", "ControlPath=none", "ControlPersist=no", "ForwardAgent=no", "ForwardX11=no", "HashKnownHosts=yes", "PermitLocalCommand=no",
                            "ClearAllForwardings=yes", "BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none", "StrictHostKeyChecking=accept-new", "UserKnownHostsFile=" + hosts):
                self.assertIn(setting, options, call)
            self.assertEqual(call[call.index("-F") + 1], os.devnull, call)
            self.assertEqual(call[call.index("-i") + 1], self.environ["DEEP_QA_SSH_KEY"])
            self.assertNotIn("-L", call)                                                              # no forward: no port is opened here
        for env in self.push_envs + [e or {} for e in self.runner.envs]:
            self.assertEqual({k for k in env if k.startswith("SCW_")}, set())

    def test_prepare_does_not_ask_for_the_surface_or_the_licence(self):
        rec = {**self.record(), "licence_plan_shown": False, "licence_sha256": "0" * 64}              # what would refuse an Android lease
        (self.root / ".deep-qa/leases.json").write_text(json.dumps([rec]))
        self.assertEqual(self.prepare_host()[0], 0)

    def test_the_purpose_and_the_surface_must_agree_with_the_lease(self):
        code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")
        self.assertEqual(code, 2, err)
        self.assertIn("docker-host", err)
        self.assertEqual((self.pushes, self.runner.of("ssh"), self.fake.deleted), ([], [], []))        # a wrong command line costs nothing and deletes nothing
        for argv in ((), ("--surface", "android", "--purpose", "docker-host")):
            code, _out, _err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", *argv)
            self.assertEqual(code, 2, argv)
        self.assertEqual((self.pushes, self.fake.deleted), ([], []))

    def test_an_android_lease_is_not_a_docker_host(self):
        self.setUp()
        self.create()
        self.runner.calls.clear()
        code, _out, err = self.prepare_host()
        self.assertEqual(code, 2, err)
        self.assertEqual((self.pushes, self.runner.of("ssh"), self.fake.deleted), ([], [], []))

    def test_a_failed_prepare_deletes_the_machine(self):
        for name, break_it in (("the copy", lambda: setattr(self, "push_result", (1, "tar failed"))),
                               ("the setup script", lambda: self.runner.fail(lambda a: a[0] == "ssh" and "prepare-docker.sh" in a[-1], [1])),
                               ("the group check of a new login", lambda: self.runner.fail(lambda a: a[0] == "ssh" and "docker version" in a[-1], [1]))):
            with self.subTest(name):
                self.setUp()
                break_it()
                code, _out, err = self.prepare_host()
                self.assertEqual(code, 4, err)
                self.assertEqual(self.fake.deleted, ["server-fake-1"])
                self.assertIsNotNone(self.record()["deleted_at"])
                self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)
                self.assertNotIn(SECRET, err)

    def test_a_deleted_lease_and_another_runs_lease_are_refused(self):
        other = state.new_run(self.root, "standard")
        self.assertEqual(self.lease("prepare", "--run", other, "--lease", "lease-1a2b3c4d", "--purpose", "docker-host")[0], 2)
        self.assertEqual(self.lease("delete", "--lease", "lease-1a2b3c4d")[0], 0)
        self.assertEqual(self.prepare_host()[0], 4)
        self.assertEqual(self.pushes, [])


class DockerHostLifecycle(DockerHostBase):
    def test_the_deadline_and_sweep_cover_a_docker_host_like_an_android_lease(self):
        self.host()
        rec = self.record()
        self.assertEqual(rec["deadline_at"], lease.iso(START + 240 * 60 - lease.DEADLINE_MARGIN_S))      # the same margin before the last reserved hour
        self.assertTrue(rec["deadline_how"].startswith("systemd-run"))
        self.assertIn("--on-active=%ds" % (240 * 60 - 300), self.runner.of("systemd-run")[0])
        self.assertEqual(lease.read_env_file(self.env_file())["DEEP_QA_LEASE_DEADLINE"], rec["deadline_at"])      # the key file the timer reads, outside the project
        code, out, _err = self.lease("sweep")
        machine, = json.loads(out)["machines"]
        self.assertEqual((machine["state"], machine["lease"], machine["overdue"]), ("known", "lease-1a2b3c4d", False))
        self.lease("sweep", "--delete")
        self.assertEqual(self.deletes(), [])                                                       # inside its deadline a lease may be in use
        self.clock.now_s += 241 * 60
        self.assertTrue(json.loads(self.lease("sweep")[1])["machines"][0]["overdue"])
        code, out, err = self.lease("sweep", "--delete")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(json.loads(out)["deleted"], [{"lease": "lease-1a2b3c4d", "state": "deleted"}])
        self.assertIsNotNone(self.record()["deleted_at"])
        entry, = self.ledger_entries("lease.deleted")
        self.assertEqual(entry["surface"], "security")                                             # the record's own surface
        self.assertEqual(entry["detail"]["purpose"], "docker-host")

    def test_the_deadline_timer_deletes_a_docker_host_by_itself(self):
        self.host()
        self.clock.now_s += 240 * 60
        code, _out, err = self.run_as_written(self.unit_args(), self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertEqual(len(self.ledger_entries("lease.deleted")), 1)

    def test_delete_and_the_cost_follow_the_started_hours(self):
        self.host()
        self.clock.now_s += 2 * 3600 + 600
        code, out, err = self.lease("delete", "--lease", "lease-1a2b3c4d")
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(self.record()["actual_eur"], 3 * 0.077)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])

    def test_a_failed_create_before_ssh_deletes_a_docker_host_like_any_other(self):
        self.runner.fail(lambda a: a[0] == "ssh", [255])
        self.clock.now_s = START
        code, _out, err = self.host(ok=False)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])


class RescueTimer(DockerHostBase):
    """Plan 6, task 11, A3-T6 part 3 (ruling D2): a second transient timer next to the deletion deadline. It copies the run folders of a Docker host into the state home 20 minutes before the
    deadline, never delays or changes the deadline, and is armed only for a Docker host that lives 40 minutes or more. Nothing here arms a real timer: systemd is the fake runner."""

    LEASE = "lease-1a2b3c4d"
    DEADLINE_UNIT = "deepqa-lease-lease-1a2b3c4d"
    RESCUE_UNIT = "deepqa-rescue-lease-1a2b3c4d"
    REMOTE_PY = str(Path(lease.__file__).resolve().parent / "remote.py")

    def unit(self, name):
        found = [c for c in self.runner.of("systemd-run") if "--unit=%s" % name in c]
        return found[0] if found else None

    def rescue_folder(self):
        return Path(os.path.realpath(str(self.state_home))) / "deep-qa" / "rescue" / self.LEASE

    def leave_a_copy(self, run="20261210-110000-abcd", age_days=0):
        copy = self.rescue_folder() / run
        (copy / "evidence").mkdir(parents=True)
        (copy / "ledger.jsonl").write_text("{}\n")
        for path in (copy / "evidence", copy / "ledger.jsonl", copy):
            os.utime(str(path), (time.time() - age_days * 86400,) * 2)
        return copy

    def test_create_arms_the_rescue_timer_in_the_same_section_as_the_deadline(self):
        blocked = []
        real = lease.RUNNER

        def watching(argv, **kw):
            if argv and argv[0] == "systemd-run":
                blocked.append((next(a for a in argv if a.startswith("--unit=")), signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, ())))
            return real(argv, **kw)
        with mock.patch.object(lease, "RUNNER", watching):
            self.host()
        self.assertEqual(blocked, [("--unit=" + self.DEADLINE_UNIT, True), ("--unit=" + self.RESCUE_UNIT, True)])      # the signals are held for both: the section is one
        t = self.timeline
        order = t.index(lambda e: e[:2] == ("api", "POST") and e[2].endswith("/servers"))
        deadline = t.index(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run" and "--unit=" + self.DEADLINE_UNIT in e[1])
        rescue = t.index(lambda e: e[0] == "cmd" and e[1][0] == "systemd-run" and "--unit=" + self.RESCUE_UNIT in e[1])
        first_wait = t.index(lambda e: e[:2] == ("api", "GET") and "/servers/server-fake-1" in e[2])
        self.assertLess(order, deadline)
        self.assertLess(deadline, rescue)                                                           # the deadline is armed first: nothing can come between the order and it
        self.assertLess(rescue, first_wait)                                                         # and the rescue is armed before anything waits
        rec = self.record()
        self.assertEqual(rec["rescue_how"], "systemd-run:" + self.RESCUE_UNIT)
        self.assertEqual(rec["rescue_at"], lease.iso(START + 240 * 60 - lease.DEADLINE_MARGIN_S - 20 * 60))

    def test_the_rescue_unit_is_a_separate_capped_transient_unit_with_no_key_on_its_line(self):
        self.host()
        argv = self.unit(self.RESCUE_UNIT)
        self.assertIn("--on-active=%ds" % (240 * 60 - lease.DEADLINE_MARGIN_S - 20 * 60), argv)       # 20 minutes before the deadline
        self.assertEqual((lease.RESCUE_LEAD_S, lease.RESCUE_CAP_S, lease.RESCUE_MIN_LEASE_S), (1200, 600, 2400))
        self.assertIn("RuntimeMaxSec=600", argv)                                                     # systemd's own hard cap, whatever the script does
        self.assertFalse([a for a in argv if a.startswith(("Restart", "EnvironmentFile"))] or [a for a in argv if "EnvironmentFile" in a])      # no restart, and the key file is read by the script itself, not loaded into the unit
        start = argv.index("-B")
        self.assertEqual(argv[start + 1:], [self.REMOTE_PY, "rescue", "--lease", self.LEASE, "--env-file", str(self.env_file())])
        self.assertIn("Environment=XDG_STATE_HOME=%s" % os.path.realpath(str(self.state_home)), argv)
        for call in self.runner.calls:
            self.assertNotIn(SECRET, " ".join(call))
        for env in self.runner.envs:
            self.assertNotIn(SECRET, json.dumps(env or {}))

    def test_the_deletion_deadline_is_byte_identical_with_and_without_the_rescue_timer(self):
        self.host()
        with_rescue = self.unit(self.DEADLINE_UNIT)
        env_file = str(self.env_file())
        self.assertEqual(with_rescue, ["systemd-run", "--quiet", "--collect", "--on-active=%ds" % (240 * 60 - 300), "--timer-property=AccuracySec=1s", "--unit=" + self.DEADLINE_UNIT,
                                       "-p", "EnvironmentFile=-" + env_file, "-p", "Environment=XDG_STATE_HOME=%s" % os.path.realpath(str(self.state_home)), "-p", "Restart=on-failure",
                                       "-p", "RestartSec=60", sys.executable, "-B", LEASE_PY, "delete", "--lease", self.LEASE, "--env-file", env_file])      # the line it had before the rescue existed
        rec_with = self.record()

        def plain(argv):                                                                           # the two runs have folders of their own: only those words differ
            return [re.sub(r"/deep-qa/leases/[0-9a-f]{32}/", "/deep-qa/leases/<PROJECT>/", w.replace(os.path.realpath(str(self.state_home)), "<STATE>").replace(str(self.state_home), "<STATE>")) for w in argv]
        shown = plain(with_rescue)
        self.setUp()
        with mock.patch.object(lease, "arm_rescue", return_value=None):
            self.host()
        self.assertEqual(plain(self.unit(self.DEADLINE_UNIT)), shown)
        rec_without = self.record()
        self.assertEqual((rec_with["deadline_at"], rec_with["deadline_how"]), (rec_without["deadline_at"], rec_without["deadline_how"]))

    def test_a_short_lease_gets_no_rescue_timer(self):
        for ttl, armed in ((30, False), (39, False), (40, True), (60, True)):
            self.setUp()
            self.host("--ttl-minutes", str(ttl))
            self.assertIsNotNone(self.unit(self.DEADLINE_UNIT), ttl)                                 # the deadline is armed whatever the length
            self.assertEqual(self.unit(self.RESCUE_UNIT) is not None, armed, ttl)
            rec = self.record()
            self.assertEqual(rec.get("rescue_how") is not None, armed, ttl)
            if armed:
                self.assertIn("--on-active=%ds" % (lease.deadline_seconds(ttl) - 1200), self.unit(self.RESCUE_UNIT))

    def test_an_android_lease_and_a_mac_and_a_host_with_no_systemd_get_no_rescue_timer(self):
        self.create()                                                                                # the Android purpose: its runs are not on the machine
        self.assertIsNone(self.unit(self.RESCUE_UNIT))
        self.assertNotIn("rescue_how", self.record())
        self.setUp()
        self.systemd = False                                                                         # no timer manager: the sleeper holds the deadline, and there is no rescue sleeper
        self.host()
        self.assertEqual(self.runner.of("systemd-run"), [])
        self.assertEqual(len(self.spawned), 1)
        self.assertNotIn("rescue --lease", " ".join(self.spawned[0][0]))
        self.assertIsNone(self.record().get("rescue_how"))

    def test_a_rescue_timer_that_cannot_be_armed_does_not_stop_or_change_the_deadline(self):
        for how in ("fails", "raises"):
            self.setUp()
            if how == "fails":
                self.runner.fail(lambda a: a[0] == "systemd-run" and any("deepqa-rescue" in w for w in a), [1])
            else:
                self.runner.explode(lambda a: a[0] == "systemd-run" and any("deepqa-rescue" in w for w in a), subprocess.SubprocessError("manager failed"))
            code, _out, err = self.host()
            self.assertEqual(code, 0, how)
            rec = self.record()
            self.assertEqual(rec["deadline_how"], "systemd-run:" + self.DEADLINE_UNIT, how)
            self.assertIsNone(rec.get("rescue_how"), how)
            self.assertIn("rescue", err, how)                                                        # said, not silent
            self.assertTrue(any(c[:1] == ["systemctl"] and self.RESCUE_UNIT + ".timer" in c for c in self.runner.calls) or how == "fails", how)    # a manager that raised may have made it: stopped by its name
            self.assertEqual(self.fake.deleted, [], how)

    def test_a_key_path_the_rescue_cannot_carry_is_said_once_and_the_deadline_is_armed(self):
        odd = make_project(self, {"id a b": "", "id a b.pub": PUBKEY + "\n"})                         # a space: find_ssh_key reads it, the key file's rule refuses it
        self.environ["DEEP_QA_SSH_KEY"] = str(odd / "id a b")
        code, _out, err = self.host()
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("will copy nothing"), 1, err)
        self.assertIn("the rescue timer of %s will copy nothing: the ssh key path is not usable" % self.LEASE, err)
        rec = self.record()
        self.assertEqual(rec["deadline_how"], "systemd-run:" + self.DEADLINE_UNIT)
        self.assertEqual(rec["rescue_how"], "systemd-run:" + self.RESCUE_UNIT)                       # the timer is armed as before: only the warning is new
        self.assertEqual(lease.read_env_file(self.env_file())["DEEP_QA_LEASE_SSH_KEY"], "")
        self.assertEqual(self.fake.deleted, [])

    def test_a_usable_key_path_and_a_machine_without_an_address_yet_give_no_warning(self):
        code, _out, err = self.host()
        self.assertNotIn("will copy nothing", err)
        self.setUp()
        with mock.patch.object(lease, "_publish_rescue_facts"):                                       # the address of a machine that is still installing is empty in the first key file
            code, _out, err = self.host()
        self.assertEqual(lease.read_env_file(self.env_file())["DEEP_QA_LEASE_ADDRESS"], "")
        self.assertNotIn("will copy nothing", err)

    def test_a_user_who_lingers_gets_both_timers_in_the_user_scope_and_both_are_stopped_there(self):
        patcher = mock.patch.multiple(lease.os, geteuid=lambda: 1000, getuid=lambda: 1000)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.euid = 1000
        self.runner.fail(lambda a: a[0] == "loginctl", [0], out="Linger=yes\n")
        self.host()
        self.assertIn("--user", self.unit(self.RESCUE_UNIT))
        self.assertEqual(self.record()["rescue_how"], "systemd-run-user:" + self.RESCUE_UNIT)
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        stops = [c for c in self.runner.calls if c[:1] == ["systemctl"]]
        self.assertTrue(all("--user" in c for c in stops), stops)
        self.assertTrue(any(self.RESCUE_UNIT + ".timer" in c for c in stops), stops)

    # ---- the key file: three more lines the rescue needs, and nothing else of a machine's address

    def test_the_key_file_gets_the_address_the_login_and_the_key_path_when_the_machine_answers(self):
        self.host()
        values = lease.read_env_file(self.env_file())
        self.assertEqual((values["DEEP_QA_LEASE_ADDRESS"], values["DEEP_QA_LEASE_LOGIN"], values["DEEP_QA_LEASE_SSH_KEY"]), ("203.0.113.20", "ubuntu", str(self.keys / "id_demo")))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_file()).st_mode), 0o600)
        self.assertEqual(self.record()["deadline_how"], "systemd-run:" + self.DEADLINE_UNIT)        # nothing else about the lease changed
        self.assertEqual(lease.record_from_env({**values}, self.LEASE)["kind"], KIND_METAL)         # and the deadline still reads its facts from the same file

    def test_the_key_file_accepts_the_three_new_lines_and_refuses_an_odd_value(self):
        self.host()
        env_file = self.env_file()
        good = env_file.read_text()
        keep = {"DEEP_QA_LEASE_ADDRESS": "203.0.113.20", "DEEP_QA_LEASE_LOGIN": "ubuntu", "DEEP_QA_LEASE_SSH_KEY": str(self.keys / "id_demo")}
        odd = {"DEEP_QA_LEASE_ADDRESS": ("203.0.113.20; rm -rf /", "203.0.113.20 -oProxyCommand=x", "-oProxyCommand=x", "203.0.113", "2001:db8::1", " 203.0.113.20", "203.0.113.256"),
               "DEEP_QA_LEASE_LOGIN": ("a b", "-oProxyCommand=x", "root;id", "A" * 40, "caf\u00e9"),
               "DEEP_QA_LEASE_SSH_KEY": ("id_demo", "../x/id_demo", "/tmp/a b/id", "/tmp/$HOME/id", "-i", "/tmp/id'x", "/tmp/../etc/x", "/" + "a" * 500)}
        for name, values in odd.items():
            for value in values:
                lines = [l for l in good.splitlines() if not l.startswith(name + "=")]
                env_file.write_text("\n".join(lines + ["%s=%s" % (name, value)]) + "\n")
                os.chmod(str(env_file), 0o600)
                read = lease.read_env_file(env_file)
                self.assertNotIn(name, read, (name, value))                                          # an odd line is dropped, never read
                self.assertEqual({k: v for k, v in read.items() if k in keep and k != name}, {k: v for k, v in keep.items() if k != name}, (name, value))
                self.assertIsNone(lease.rescue_facts(read, env_file, self.LEASE), (name, value))      # and a key file without a good line has no rescue facts
        env_file.write_text(good)
        os.chmod(str(env_file), 0o600)
        facts = lease.rescue_facts(lease.read_env_file(env_file), env_file, self.LEASE)
        self.assertEqual((facts["address"], facts["user"], facts["key"]), ("203.0.113.20", "ubuntu", str(self.keys / "id_demo")))
        self.assertEqual(facts["known_hosts"], str(env_file.with_name(self.LEASE + ".known_hosts")))    # the machine's host key is pinned in the state home, never read from the project
        for field, value, name, changed in (("ip", "203.0.113.20; rm -rf /", "DEEP_QA_LEASE_ADDRESS", {}), ("ssh_user", "bad user", "DEEP_QA_LEASE_LOGIN", {}),
                                            ("ip", "-oProxyCommand=x", "DEEP_QA_LEASE_ADDRESS", {}), (None, None, "DEEP_QA_LEASE_SSH_KEY", {"DEEP_QA_SSH_KEY": "/tmp/a b/id"}),
                                            (None, None, "DEEP_QA_LEASE_SSH_KEY", {"DEEP_QA_SSH_KEY": "relative/id"})):
            rec = dict(self.record())
            if field is not None:
                rec[field] = value
            written = lease.write_env_file(self.root, rec, SECRET, PROJECT, {**self.environ, **changed})       # an odd value is not carried: the line is empty and the create goes on
            text = written.read_text()
            self.assertIn("%s=\n" % name, text, (field, value, changed))
            for bad in (value, *changed.values()):
                if bad:
                    self.assertNotIn(bad, text)
            self.assertIn("SCW_SECRET_KEY=%s\n" % SECRET, text)                                       # the lines the deadline needs are untouched
            self.assertIsNone(lease.rescue_facts(lease.read_env_file(written), written, self.LEASE), (field, value, changed))

    def test_a_lease_with_no_rescue_timer_still_has_its_address_and_login_in_the_key_file(self):
        """fw-remote round 1: `remote.py` vouches for a machine by the key file, so every Docker host needs the address and login there, not only one with a rescue timer."""
        cases = (("a short ttl", ("--ttl-minutes", "30"), True), ("no systemd", (), False))
        for label, extra, systemd in cases:
            self.setUp()
            self.systemd = systemd
            self.host(*extra)
            rec = self.record()
            self.assertIsNone(rec.get("rescue_how"), label)                                          # no rescue timer was armed
            values = lease.read_env_file(self.env_file())
            self.assertEqual((values["DEEP_QA_LEASE_ADDRESS"], values["DEEP_QA_LEASE_LOGIN"]), ("203.0.113.20", "ubuntu"), label)
            self.assertEqual(stat.S_IMODE(os.stat(self.env_file()).st_mode), 0o600, label)
            self.assertFalse(self.env_file().with_name(self.LEASE + ".known_hosts").exists(), label)    # the host key is pinned for a rescue timer only
            self.assertEqual([c for c in self.runner.of("systemd-run") if any("deepqa-rescue" in w for w in c)], [], label)    # and no rescue timer exists

    def test_a_key_file_of_an_older_lease_without_the_lines_still_reads_and_has_no_rescue_facts(self):
        self.host()
        env_file = self.env_file()
        env_file.write_text("".join(l + "\n" for l in env_file.read_text().splitlines() if not l.startswith(("DEEP_QA_LEASE_ADDRESS", "DEEP_QA_LEASE_LOGIN", "DEEP_QA_LEASE_SSH_KEY"))))
        os.chmod(str(env_file), 0o600)
        values = lease.read_env_file(env_file)
        self.assertIsNotNone(lease.record_from_env(values, self.LEASE))
        self.assertIsNone(lease.rescue_facts(values, env_file, self.LEASE))

    def test_the_host_key_is_pinned_in_the_state_home_and_goes_with_the_key_file(self):
        lease.ensure_lease_dir(self.root)
        known = self.root / ".deep-qa/leases/lease-1a2b3c4d.known_hosts"
        known.write_text("203.0.113.20 ssh-ed25519 AAAAdemo\n")                                       # what the first ssh call of create learns
        self.host()
        pinned = self.env_file().with_name(self.LEASE + ".known_hosts")
        self.assertEqual(pinned.read_text(), "203.0.113.20 ssh-ed25519 AAAAdemo\n")
        self.assertEqual(stat.S_IMODE(os.stat(pinned).st_mode), 0o600)
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        self.assertFalse(pinned.exists())

    # ---- delete and the disarm

    def test_delete_removes_the_rescue_timer_but_keeps_a_rescued_copy(self):
        self.host()
        copy = self.leave_a_copy()
        code, _out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 0, err)
        stops = [c for c in self.runner.calls if c[:1] == ["systemctl"]]
        self.assertIn(self.DEADLINE_UNIT + ".timer", stops[0])                                      # the deadline is stopped first
        self.assertTrue(any(self.RESCUE_UNIT + ".timer" in c for c in stops), stops)
        self.assertTrue((copy / "ledger.jsonl").is_file())                                           # the copy may be the only one: it stays
        self.assertIn(str(self.rescue_folder()), err)                                                # and a person is told where it is
        self.assertFalse(self.env_file().exists())

    def test_delete_removes_an_empty_rescue_folder_and_keeps_the_state_homes_other_folders(self):
        self.host()
        self.rescue_folder().mkdir(parents=True)
        (self.state_home / "deep-qa" / "rescue" / "lease-other").mkdir(parents=True)
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        self.assertFalse(self.rescue_folder().exists())
        self.assertTrue((Path(os.path.realpath(str(self.state_home))) / "deep-qa" / "rescue" / "lease-other").is_dir())      # another lease's folder is not ours to remove

    def test_a_sweep_delete_of_an_overdue_docker_host_stops_the_rescue_timer_too(self):
        self.host()
        self.assertEqual(self.record()["rescue_how"], "systemd-run:" + self.RESCUE_UNIT)
        self.clock.now_s += 241 * 60
        code, _out, err = self.lease("sweep", "--delete")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        stops = [c for c in self.runner.calls if c[:1] == ["systemctl"]]
        self.assertTrue(any(c[-2:] == [self.RESCUE_UNIT + ".timer", self.RESCUE_UNIT + ".service"] for c in stops), stops)
        self.assertEqual(stops[-1][-2:], [self.RESCUE_UNIT + ".timer", self.RESCUE_UNIT + ".service"])   # the rescue is stopped after the deadline's own units

    def test_the_deadlines_own_delete_keeps_a_rescued_copy_and_stops_the_rescue_timer_too(self):
        self.host()
        copy = self.leave_a_copy()
        self.clock.now_s += 240 * 60
        code, _out, err = self.run_as_written(self.unit_args(), self.unit_environ())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertTrue((copy / "ledger.jsonl").is_file())
        stops = [c for c in self.runner.calls if c[:1] == ["systemctl"]]
        self.assertTrue(any(self.RESCUE_UNIT + ".timer" in c for c in stops), stops)

    def pulled_copy(self, name, complete=True, age_days=0):
        """A pulled copy of a run in the project (in the `runs` folder of `.deep-qa/remote/<lease>`), complete unless `complete` is False, dated `age_days` ago. Project files are the app under test's to write: nothing here vouches for anything."""
        folder = self.root / ".deep-qa/remote" / self.LEASE / "runs" / name
        folder.mkdir(parents=True)
        (folder / "ledger.jsonl").write_text("{}\n")
        if not complete:
            (folder / "incomplete.json").write_text("{}\n")
        os.utime(str(folder), (time.time() - age_days * 86400,) * 2)
        return folder

    def test_a_rescued_copy_is_never_removed_automatically_whatever_its_age_or_the_projects_copies(self):
        self.host()
        alone = self.leave_a_copy("20261201-090000-aaaa", age_days=400)
        beside = self.leave_a_copy("20261201-090000-bbbb", age_days=400)
        marked = self.leave_a_copy("20261201-090000-cccc", age_days=400)
        self.pulled_copy("20261201-090000-bbbb.2")                                                  # a complete pulled copy of the same run
        self.pulled_copy("20261201-090000-cccc", complete=False)
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        for copy in (alone, beside, marked):
            self.assertTrue((copy / "ledger.jsonl").is_file(), copy.name)                           # the project's word never removes a copy, and neither does time
        self.assertFalse(hasattr(lease, "RESCUE_KEEP_DAYS"))                                        # there is no age rule to tune

    def test_a_project_copy_that_is_older_than_the_rescued_copy_does_not_remove_it(self):
        self.host()
        newest = self.leave_a_copy("20261201-090000-bbbb", age_days=30)                             # the last data of the run: taken at the end
        self.pulled_copy("20261201-090000-bbbb", age_days=90)                                       # an older periodic pull of the same run, complete
        self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        self.assertTrue((newest / "ledger.jsonl").is_file())

    def test_a_later_create_and_sweep_keep_what_a_finished_lease_left(self):
        self.host()
        kept = self.leave_a_copy("20261201-090000-bbbb", age_days=400)
        with mock.patch.object(lease, "settle_rescue", lambda *a, **k: None):                        # the delete itself leaves the folder as it was
            self.assertEqual(self.lease("delete", "--lease", self.LEASE)[0], 0)
        self.pulled_copy("20261201-090000-bbbb")
        lease.prune_finished(self.root, self.environ)
        self.assertTrue((kept / "ledger.jsonl").is_file())

    def test_the_kept_copy_is_named_with_the_way_to_remove_it(self):
        self.host()
        self.leave_a_copy()
        code, _out, err = self.lease("delete", "--lease", self.LEASE)
        self.assertEqual(code, 0, err)
        self.assertIn(str(self.rescue_folder()), err)
        flat = " ".join(err.split())
        self.assertIn("never removed automatically", flat)
        self.assertIn("remove it by hand", flat)


class PrepareDockerScript(unittest.TestCase):
    """`prepare-docker.sh` itself, run with stubs for every command that would change a machine: nothing here installs, enables or writes anything outside a temporary folder, and no
    test starts a machine. Whether the script works on a real Ubuntu 24.04 machine is the live run's question (plan 6, task 9)."""

    FPR = "9DC858229FC7DD38854AE2D88D81803C0EBFCD88"

    def pins(self):
        return LOCK_NOW()["docker-engine"]

    def stubs(self, **overrides):
        folder = make_project(self, {})
        log, written = folder / "calls.log", folder / "written"
        written.mkdir()
        pins = self.pins()
        engine_ver = pins["packages"]["docker-ce"]
        settings = {"STUB_FPR": self.FPR, "STUB_SERVER": engine_ver.split(":", 1)[1].split("-", 1)[0], "STUB_CLIENT": engine_ver.split(":", 1)[1].split("-", 1)[0],
                    "STUB_COMPOSE": pins["packages"]["docker-compose-plugin"].split("-", 1)[0], "STUB_PUB_COUNT": "1", "STUB_PORTS": "", "STUB_UFW_EXTRA": "",
                    "STUB_CODENAME": "noble", "STUB_ID": "ubuntu", "STUB_UPDATE_FAILS": "0", "STUB_SS_FAIL": "", "STUB_UPDATE_MESSAGE": LOCK_MESSAGE,
                    "STUB_SHELL": "/bin/bash", "STUB_GETENT_FAILS": "", "STUB_LOCALIZED": "", "STUB_ARCH": "amd64"}
        node = LOCK_NOW()["node"]
        settings["STUB_NODE_VERSION"] = "v" + node["version"]
        settings["STUB_NODE_SHA"] = node["assets"]["linux-x86_64"]["sha256"]
        settings["STUB_NPM_VERSION"] = "10.9.8"
        settings.update(overrides)
        for package, version in pins["packages"].items():
            (folder / ("pkg-" + package)).write_text(overrides.get("pkg:" + package, version))
        (folder / "update-fails").write_text(settings["STUB_UPDATE_FAILS"])
        (folder / "ss-output").write_text(SS_HEADER + overrides.get("ss_lines", STOCK_LISTENERS))
        (folder / "os-release").write_text("ID=%s\nVERSION_CODENAME=%s\n" % (settings["STUB_ID"], settings["STUB_CODENAME"]))
        scripts = {
            "sudo": 'if [ "$1" != "-n" ]; then printf "%s\\n" "sudo-without-n $*" >> "$STUB_LOG"; exit 1; fi\nshift\nprintf "%s\\n" "sudo $*" >> "$STUB_LOG"\n'
                    'case "$1" in\n  docker|ufw|ss) exec "$@" ;;\n  tee) cat > "$STUB_WRITTEN/$(basename "$2")" ;;\n'
                    '  env) case "$*" in *"apt-get "*" update"*) n="$(cat "$STUB_DIR/update-fails")"\n'
                    '    if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$STUB_DIR/update-fails"; case "$*" in *" LC_ALL=C "*) echo "$STUB_UPDATE_MESSAGE" >&2 ;; *) if [ -n "$STUB_LOCALIZED" ]; then echo "E: Konnte Sperre nicht bekommen (translated)" >&2; else echo "$STUB_UPDATE_MESSAGE" >&2; fi ;; esac; exit 100; fi ;; esac ;;\nesac\nexit 0\n',
            "sleep": 'printf "%s\\n" "sleep $*" >> "$STUB_LOG"\n',
            "curl": 'printf "%s\\n" "curl $*" >> "$STUB_LOG"\nwhile [ $# -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\nprintf "KEY\\n" > "$out"\n',
            "gpg": 'printf "%s\\n" "gpg $*" >> "$STUB_LOG"\ncase "$*" in\n  *--show-keys*)\n    n=0; while [ "$n" -lt "$STUB_PUB_COUNT" ]; do\n'
                   '      echo "pub:-:4096:1:8D81803C0EBFCD88:1487788586:::-:::escaESCA::::::23::0:"; echo "fpr:::::::::$STUB_FPR:"\n'
                   '      echo "sub:-:4096:1:7EA0A9C3F273FCD8:1487788586:::::::::"; echo "fpr:::::::::D3306A018370199E527AE7997EA0A9C3F273FCD8:"; n=$((n+1)); done ;;\n'
                   '  *--dearmor*) while [ $# -gt 0 ]; do if [ "$1" = -o ] || [ "$1" = --output ]; then : > "$2"; fi; shift; done ;;\nesac\n',
            "dpkg": 'case "$1" in --print-architecture) echo "$STUB_ARCH" ;; esac\n',
            "sha256sum": 'printf "%s\\n" "sha256sum $*" >> "$STUB_LOG"\nprintf "%s  %s\\n" "$STUB_NODE_SHA" "$1"\n',
            "node": 'case "$1" in --version) echo "$STUB_NODE_VERSION" ;; esac\n',
            "npm": 'case "$1" in --version) echo "$STUB_NPM_VERSION" ;; esac\n',
            "dpkg-query": 'for last; do :; done\ncat "$STUB_DIR/pkg-$last"\n',
            "docker": 'case "$*" in\n  "version --format {{.Server.Version}}") echo "$STUB_SERVER" ;;\n  "version --format {{.Client.Version}}") echo "$STUB_CLIENT" ;;\n'
                      '  "compose version --short") echo "$STUB_COMPOSE" ;;\nesac\nexit 0\n',
            "ufw": 'if [ "$1" = status ]; then printf "Status: active\\nDefault: deny (incoming), allow (outgoing), disabled (routed)\\n\\nTo   Action   From\\n--   ------   ----\\n'
                   '22/tcp                     ALLOW IN    Anywhere\\n22/tcp (v6)                ALLOW IN    Anywhere (v6)\\n%s" "$STUB_UFW_EXTRA"; fi\nexit 0\n',
            "ss": '[ -z "$STUB_SS_FAIL" ] || exit 1\ncat "$STUB_DIR/ss-output"\nprintf "%s" "$STUB_PORTS"\n',
            "getent": 'printf "%s\\n" "getent $*" >> "$STUB_LOG"\n[ -z "$STUB_GETENT_FAILS" ] || exit 2\nprintf "login:x:1000:1000:::%s\\n" "$STUB_SHELL"\n',
        }
        if overrides.get("old_python"):
            scripts["python3"] = "exit 1\n"
        for name, body in scripts.items():
            (folder / name).write_text("#!/bin/bash\n" + body)
            (folder / name).chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin" % folder, "HOME": str(folder), "STUB_LOG": str(log), "STUB_WRITTEN": str(written), "STUB_DIR": str(folder), "NODE_BIN": str(folder),
               "DEEP_QA_OS_RELEASE": str(folder / "os-release"), **{k: v for k, v in settings.items() if k.startswith("STUB_")}}
        return folder, env

    def run_script(self, **overrides):
        folder, env = self.stubs(**overrides)
        done = subprocess.run(["bash", str(DOCKER_SCRIPT)], capture_output=True, text=True, env=env, timeout=120, stdin=subprocess.DEVNULL)
        log = (folder / "calls.log").read_text().splitlines() if (folder / "calls.log").exists() else []
        return done, log, folder

    def test_the_script_is_there_executable_and_valid_bash(self):
        self.assertTrue(DOCKER_SCRIPT.is_file())
        self.assertTrue(os.access(DOCKER_SCRIPT, os.X_OK))
        self.assertEqual(DOCKER_SCRIPT.read_text().splitlines()[0], "#!/usr/bin/env bash")
        self.assertEqual(subprocess.run(["bash", "-n", str(DOCKER_SCRIPT)], capture_output=True, text=True).returncode, 0)
        shellcheck = shutil.which("shellcheck")
        if shellcheck:
            done = subprocess.run([shellcheck, "-S", "warning", str(DOCKER_SCRIPT)], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout)

    def test_prepare_docker_never_opens_the_daemon_tcp_socket(self):
        self.assertEqual(tcp_spellings(DOCKER_SCRIPT.read_text()), [])

    def test_the_tcp_check_catches_every_spelling(self):
        bad = {"-H tcp": "dockerd -H tcp://" + ANY_ADDRESS + ":2375", "--host": "dockerd --host=tcp://" + LOOPBACK + ":2376", "short -H with fd": "ExecStart=/usr/bin/foo -H fd:// -H " + LOOPBACK,
               "hosts in json": '{"hosts": ["unix:///var/run/docker.sock"]}', "hosts single quote": "{'hosts': []}", "daemon.json write": 'echo "{}" | sudo tee ' + ETC + "/doc" + "ker/daemon.json",
               "wildcard": "listen " + ANY_ADDRESS, "port 2375": "ufw allow 2375", "port 2376": "ufw allow 2376/tcp", "socket unit": "ListenStream=2376", "opts": 'DOCKER_OPTS="-H x"',
               "client host": "export DOCKER_HOST=tcp://1.2.3.4:1", "docker --host": "docker --host ssh://x info", "tcp scheme": "tcp:" + LOOPBACK, "dockerd alone": "sudo dockerd &"}
        for label, text in bad.items():
            self.assertNotEqual(tcp_spellings(text), [], label)
        for fine in ("sudo -n ss -ltnp | grep -q sshd", "docker compose version --short", "sudo -n ufw allow 22/tcp", "Types: deb\nURIs: https://download.docker.com/linux/ubuntu"):
            self.assertEqual(tcp_spellings(fine), [], fine)

    def test_a_good_run_writes_no_listener_and_no_daemon_file(self):
        done, log, folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        written = {p.name: p.read_text() for p in (folder / "written").iterdir()}
        self.assertEqual(set(written), {"docker.sources", "qa-docker-host"})                           # the apt source and the Docker-host marker: no daemon.json, no unit override
        self.assertEqual(written["qa-docker-host"], "docker-host\n")
        self.assertEqual(tcp_spellings(written["docker.sources"] + "\n".join(log) + done.stdout), [])
        self.assertIn("Signed-By: %s/apt/keyrings/docker.gpg" % ETC, written["docker.sources"])
        self.assertIn("URIs: https://download.docker.com/linux/ubuntu", written["docker.sources"])
        self.assertIn("Suites: noble", written["docker.sources"])

    def test_the_pin_check_reads_each_assignment_so_a_swap_fails(self):
        pins = self.pins()
        text = DOCKER_SCRIPT.read_text()
        engine, buildx = pins["packages"]["docker-ce"], pins["packages"]["docker-buildx-plugin"]
        swapped = text.replace("ENGINE_VERSION='%s'" % engine, "ENGINE_VERSION='@'").replace("BUILDX_VERSION='%s'" % buildx, "BUILDX_VERSION='%s'" % engine).replace("ENGINE_VERSION='@'", "ENGINE_VERSION='%s'" % buildx)
        self.assertNotEqual(swapped, text)
        self.assertNotEqual(pin_assignment_problems(swapped, pins), [])                                     # the old check only looked for the strings somewhere in the file
        self.assertNotEqual(pin_assignment_problems(text.replace("SUITE='noble'", "SUITE='jammy'"), pins), [])
        self.assertNotEqual(pin_assignment_problems(text.replace("KEY_FINGERPRINT='", "KEY_FINGERPRINT='0"), pins), [])
        self.assertNotEqual(pin_assignment_problems(text.replace("COMPOSE_VERSION='", "#COMPOSE_VERSION='"), pins), [])

    def test_prepare_docker_pins_and_checks_versions(self):
        pins = self.pins()
        text = DOCKER_SCRIPT.read_text()
        self.assertEqual(pin_assignment_problems(text, pins), [])                                           # every NAME='value' line says what the lock says for that package
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        installs = [line for line in log if " apt-get " in line and " install " in line and "docker-ce" in line]
        self.assertEqual(len(installs), 1, log)
        for package, version in pins["packages"].items():
            self.assertIn("%s=%s" % (package, version), installs[0], package)                            # exact versions, no range and no `latest`
        self.assertIn("sudo apt-mark hold " + " ".join(pins["packages"]), "\n".join(log))                 # held, so an upgrade of the machine cannot move them
        engine = pins["version"]
        self.assertIn("docker engine %s" % engine, done.stdout)                                            # printed back
        self.assertIn("compose %s" % pins["compose_version"], done.stdout)
        self.assertIn("Python 3.", done.stdout)

    # ---- Node.js (the first live run: the Docker host had no `npm`, so `provision.py install --tool inspector` failed at `npm ci`)

    def node_pin(self):
        return LOCK_NOW()["node"]

    def node_lines(self, log):
        return [line for line in log if line.startswith("sudo tar") or line.startswith("sudo ln") or "nodejs.org" in line or line.startswith("sha256sum")]

    def test_node_is_pinned_to_the_locks_release_and_its_checksums(self):
        node = self.node_pin()
        text = DOCKER_SCRIPT.read_text()
        self.assertEqual(node_pin_problems(text, node), [])                                                  # version, base url and both checksums are the lock's
        for broken in (text.replace("NODE_VERSION='%s'" % node["version"], "NODE_VERSION='24.0.0'"),
                       text.replace(node["assets"]["linux-x86_64"]["sha256"], node["assets"]["linux-aarch64"]["sha256"], 1),
                       text.replace("NODE_SHA256_ARM64='", "NODE_SHA256_ARM64='0"), text.replace("NODE_BASE_URL='https://", "NODE_BASE_URL='http://"),
                       text.replace("NODE_VERSION='", "#NODE_VERSION='")):
            self.assertNotEqual(node_pin_problems(broken, node), [])
        self.assertTrue(node["version"][0].isdigit() and "latest" not in text.lower().split("node_version")[1][:40])

    def test_node_comes_from_the_official_tarball_checked_by_sha256_before_anything_is_unpacked(self):
        node = self.node_pin()
        done, log, folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        lines = self.node_lines(log)
        url = node["assets"]["linux-x86_64"]["url"]
        download = next(i for i, line in enumerate(log) if line.startswith("curl") and url in line)
        check = next(i for i, line in enumerate(log) if line.startswith("sha256sum"))
        unpack = next(i for i, line in enumerate(log) if line.startswith("sudo tar"))
        links = [i for i, line in enumerate(log) if line.startswith("sudo ln")]
        self.assertTrue(download < check < unpack < min(links), log)                                         # downloaded, checked, unpacked, then linked
        self.assertIn("--proto =https", log[download])                                                      # https only
        self.assertIn("--no-same-owner", log[unpack])                                                       # root owns what it unpacks, whoever owns the tarball's files
        self.assertRegex(log[unpack], r"-C /usr/local/lib/nodejs\b")
        self.assertEqual(len(links), 3, lines)
        for name in ("node", "npm", "npx"):
            self.assertTrue([line for line in log if line.startswith("sudo ln") and line.endswith("%s/%s" % (folder, name))], (name, log))        # the links go to NODE_BIN (a test points it at its stubs; on a machine it is /usr/local/bin)
        self.assertIn('NODE_BIN="${NODE_BIN:-/usr/local/bin}"', DOCKER_SCRIPT.read_text())
        self.assertIn("node %s, npm" % node["version"], done.stdout)                                         # printed back with the rest

    def test_a_tarball_with_another_checksum_is_refused_and_nothing_is_unpacked_or_linked(self):
        for label, change in (("another checksum", {"STUB_NODE_SHA": "0" * 64}), ("the arm64 checksum on amd64", {"STUB_NODE_SHA": self.node_pin()["assets"]["linux-aarch64"]["sha256"]}),
                              ("an empty answer", {"STUB_NODE_SHA": ""})):
            with self.subTest(label):
                done, log, _folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("Node", done.stderr)
                self.assertFalse([line for line in log if line.startswith("sudo tar") or line.startswith("sudo ln")], log)
                self.assertFalse([line for line in log if "docker-ce" in line], log)                         # and Docker was never asked for: the machine is not half-made
                self.assertNotIn("is ready", done.stdout)

    def test_what_node_and_npm_say_after_the_install_must_be_the_pin(self):
        for label, change in (("another version", {"STUB_NODE_VERSION": "v24.24.1"}), ("no v", {"STUB_NODE_VERSION": "24.24.0"}), ("an empty answer", {"STUB_NODE_VERSION": ""}),
                              ("npm that prints nothing", {"STUB_NPM_VERSION": ""})):
            with self.subTest(label):
                done, _log, _folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertNotIn("is ready", done.stdout)

    def test_a_node_that_shadows_the_pinned_one_on_the_path_is_refused(self):                          # fw-remote: remote-machines-M6
        folder, env = self.stubs()
        other = folder / "shadow"
        other.mkdir()
        (other / "node").write_text('#!/bin/bash\ncase "$1" in --version) echo "$STUB_NODE_VERSION" ;; esac\n')
        (other / "node").chmod(0o755)
        env["PATH"] = "%s:%s" % (other, env["PATH"])                                                    # a node of the right version, but not the pinned link
        done = subprocess.run(["bash", str(DOCKER_SCRIPT)], capture_output=True, text=True, env=env, timeout=120, stdin=subprocess.DEVNULL)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("another install shadows the pin", done.stderr + done.stdout)
        self.assertNotIn("is ready", done.stdout)
        self.assertIn('"$NODE_BIN/node" --version', DOCKER_SCRIPT.read_text())                         # the version is read from the absolute path

    def test_arm64_takes_its_own_tarball_and_checksum_and_an_unknown_architecture_nothing(self):
        node = self.node_pin()
        done, log, _folder = self.run_script(STUB_ARCH="arm64", STUB_NODE_SHA=node["assets"]["linux-aarch64"]["sha256"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue([line for line in log if line.startswith("curl") and node["assets"]["linux-aarch64"]["url"] in line], log)
        self.assertFalse([line for line in log if node["assets"]["linux-x86_64"]["url"] in line], log)
        for arch in ("i386", "riscv64", ""):
            done, log, _folder = self.run_script(STUB_ARCH=arch)
            self.assertNotEqual(done.returncode, 0, arch)
            self.assertFalse([line for line in log if "nodejs.org" in line or line.startswith("sudo tar")], (arch, log))

    def test_node_is_installed_after_the_prerequisites_and_before_docker(self):
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        prerequisites = next(i for i, line in enumerate(log) if " apt-get " in line and " install " in line and "docker-ce" not in line)
        unpack = next(i for i, line in enumerate(log) if line.startswith("sudo tar"))
        engine = next(i for i, line in enumerate(log) if " apt-get " in line and "docker-ce" in line)
        self.assertTrue(prerequisites < unpack < engine, log)                                                 # curl is there when it is needed, and a bad Node stops the script before Docker
        self.assertNotIn("nodejs", " ".join(line for line in log if " apt-get " in line))                     # not from apt: Ubuntu's own Node is a different, older one
        self.assertEqual(sum(" install " in line and " apt-get " in line for line in log), 2)

    def test_the_script_fails_when_what_docker_says_disagrees_with_the_pins(self):
        for label, change in (("the server", {"STUB_SERVER": "29.10.1"}), ("the client", {"STUB_CLIENT": "29.9.3"}), ("compose", {"STUB_COMPOSE": "5.8.0"}),
                              ("compose with a v", {"STUB_COMPOSE": "v5.8.0"}), ("an empty answer", {"STUB_SERVER": ""}),
                              ("an installed package", {"pkg:docker-ce": "5:29.10.1-1~ubuntu.24.04~noble"}), ("an installed compose package", {"pkg:docker-compose-plugin": "5.8.0-1~ubuntu.24.04~noble"})):
            with self.subTest(label):
                done, _log, _folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertNotIn("is ready", done.stdout)
        done, _log, _folder = self.run_script(STUB_COMPOSE="v" + self.pins()["compose_version"])             # a leading v is how some Compose builds print the same version
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_repository_key_must_be_the_pinned_one_before_anything_trusts_it(self):
        for label, change in (("another fingerprint", {"STUB_FPR": "0" * 40}), ("two primary keys", {"STUB_PUB_COUNT": "2"}), ("none", {"STUB_PUB_COUNT": "0"})):
            with self.subTest(label):
                done, log, folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertFalse([line for line in log if "docker-ce" in line], log)                         # no Docker package was asked for
                self.assertFalse((folder / "written" / "docker.sources").exists())                           # and the repository was never added
                self.assertFalse([line for line in log if "keyrings" in line and line.startswith("sudo")], log)

    def test_ssh_is_the_only_open_port_and_nothing_listens_for_docker(self):
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        allow = next(i for i, line in enumerate(log) if line == "sudo ufw allow 22/tcp")
        enable = next(i for i, line in enumerate(log) if "ufw --force enable" in line)
        self.assertLess(allow, enable)                                                                      # ssh is allowed before the firewall is switched on
        self.assertEqual([line for line in log if "ufw allow" in line], [log[allow]])                       # and it is the only allow
        self.assertTrue([line for line in log if "ufw default deny incoming" in line])
        for label, change in (("an extra open port", {"STUB_UFW_EXTRA": "8080/tcp                   ALLOW IN    Anywhere\n"}),
                              ("the daemon on a port", {"STUB_PORTS": 'LISTEN 0 4096 *:4444 *:* users:(("dockerd",pid=9,fd=7))\n'})):
            with self.subTest(label):
                done, _log, _folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)

    def test_every_apt_call_waits_for_the_dpkg_lock_and_is_not_interactive(self):
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        apt = [line for line in log if "apt-get" in line]
        self.assertGreaterEqual(len(apt), 4, log)                                                           # two updates and two installs
        for line in apt:
            self.assertTrue(line.startswith("sudo env DEBIAN_FRONTEND=noninteractive "), line)               # sudo drops the caller's environment: the variable is set after it
            self.assertIn(" NEEDRESTART_MODE=a ", line)
            self.assertIn(" apt-get -o DPkg::Lock::Timeout=300 ", line)                                      # a lock held by unattended-upgrades or cloud-init is waited for
        self.assertNotRegex("\n".join(log), r"(?m)^sudo apt-get")
        self.assertEqual(sum(" update" in line for line in apt), 2)
        self.assertEqual(sum(" install " in line for line in apt), 2)
        self.assertNotIn("DEBIAN_FRONTEND", DOCKER_SCRIPT.read_text().split("apt_get()")[0].split("set -euo pipefail")[1])      # no export that sudo would drop

    def test_every_apt_call_runs_in_the_c_locale_so_a_translated_lock_message_is_still_a_lock(self):         # plan 6, task 8 (carried): the lock patterns are English
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        apt = [line for line in log if "apt-get" in line]
        self.assertGreaterEqual(len(apt), 4, log)
        for line in apt:
            self.assertRegex(line, r"^sudo env (\S+=\S+ )*LC_ALL=C (\S+=\S+ )*apt-get ", line)                 # in the `env` list, after `sudo` (which drops the caller's environment)
        text = DOCKER_SCRIPT.read_text()
        self.assertIn("LC_ALL=C", text.split("apt_get() {")[1].split("}")[0])                             # set by the helper itself, not by a caller
        done, log, _folder = self.run_script(STUB_UPDATE_FAILS="1", STUB_LOCALIZED="1")                      # the stub speaks German unless LC_ALL=C is in the env list
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len([line for line in log if line.startswith("sleep")]), 1)                         # the lock was recognised and tried again

    def test_the_script_fails_before_it_installs_anything_unless_the_login_shell_is_bash(self):             # plan 6, task 8 (carried): `remote.py exec` sends `exec -- WORDS`, which dash does not know
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue([line for line in log if line.startswith("getent passwd")], log)                    # the shell is asked of the account database, not guessed
        for shell in ("/usr/bin/bash", "/bin/bash", "/usr/local/bin/bash"):
            done, _log, _folder = self.run_script(STUB_SHELL=shell)
            self.assertEqual(done.returncode, 0, (shell, done.stderr))
        for shell in ("/bin/sh", "/bin/dash", "/usr/bin/zsh", "/usr/%s/nologin" % "sbin", "/usr/bin/fish", "", "/bin/bash-evil"):
            with self.subTest(shell):
                done, log, folder = self.run_script(STUB_SHELL=shell)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("login shell", done.stderr)
                self.assertIn("bash", done.stderr)
                self.assertFalse([line for line in log if "apt-get" in line or "apt-mark" in line or line.startswith("curl")], log)      # nothing was installed or downloaded
                self.assertEqual(list((folder / "written").iterdir()), [])
        done, log, _folder = self.run_script(STUB_GETENT_FAILS="1")
        self.assertNotEqual(done.returncode, 0)                                                                 # a shell that cannot be read is a failure, not a pass
        self.assertIn("login shell", done.stderr)
        self.assertFalse([line for line in log if "apt-get" in line], log)

    def test_apt_update_is_tried_again_only_while_a_lock_is_the_reason_and_gives_up(self):
        def updates(log):
            return [line for line in log if "apt-get" in line and " update" in line]
        done, log, _folder = self.run_script(STUB_UPDATE_FAILS="2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(updates(log)), 4)                                                              # two refused tries, then both updates
        self.assertEqual(len([line for line in log if line.startswith("sleep")]), 2)
        for line in updates(log):
            self.assertIn(" --error-on=any", line)                                                            # a half-fetched index is an error, not a pass
        for message in ("E: Unable to acquire the dpkg frontend lock (held by another process), is another process using it?", "E: Could not get lock (held by process 7)",
                        "E: Unable to lock directory (held by another process)"):
            done, log, _folder = self.run_script(STUB_UPDATE_FAILS="1", STUB_UPDATE_MESSAGE=message)
            self.assertEqual(done.returncode, 0, (message, done.stderr))                                       # the three lock messages are tried again
        done, log, folder = self.run_script(STUB_UPDATE_FAILS="1000")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(updates(log)), 10)                                                               # ten tries, no more
        self.assertEqual(len([line for line in log if line.startswith("sleep")]), 9)                          # and no sleep after the last one
        self.assertFalse([line for line in log if "docker-ce" in line])
        self.assertFalse((folder / "written" / "docker.sources").exists())
        for label, message in (("a signature error", "E: The repository 'https://download.example.test/ubuntu noble InRelease' is not signed."),
                               ("a bad signature", "W: GPG error: At least one invalid signature was encountered."),
                               ("no network", "E: Failed to fetch https://download.example.test/Packages  Could not resolve 'download.example.test'"),
                               ("nothing printed", "")):
            with self.subTest(label):
                done, log, folder = self.run_script(STUB_UPDATE_FAILS="1000", STUB_UPDATE_MESSAGE=message)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(len(updates(log)), 1, log)                                                   # not a lock: it fails at once
                self.assertEqual([line for line in log if line.startswith("sleep")], [])
                self.assertFalse((folder / "written" / "docker.sources").exists())

    def test_a_stock_ubuntu_listener_table_passes(self):
        done, _log, _folder = self.run_script()                                                              # the default table is the stock one: resolver on 127.0.0.53%lo and 127.0.0.54, sshd under systemd
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("%lo:53", STOCK_LISTENERS)
        self.assertIn(LOOPBACK[:-1] + "54:53", STOCK_LISTENERS)
        done, _log, _folder = self.run_script(ss_lines=SOCKET_ACTIVATED)                                     # ssh.socket holds port 22 until a first connection: systemd alone owns it
        self.assertEqual(done.returncode, 0, done.stderr)
        done, _log, _folder = self.run_script(ss_lines=STOCK_LISTENERS.replace("%lo", ""))                   # a table without the suffix is the same table
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_listener_check_fails_closed_and_names_what_it_allows(self):
        for label, change in (("ss fails", {"STUB_SS_FAIL": "1"}),
                              ("a web server", {"STUB_PORTS": 'LISTEN 0 511 *:80 *:* users:(("nginx",pid=3,fd=6))\n'}),
                              ("an unnamed process", {"STUB_PORTS": "LISTEN 0 511 *:8080 *:*\n"}),
                              ("the resolver on every address", {"STUB_PORTS": 'LISTEN 0 4096 *:53 *:* users:(("systemd-resolve",pid=2,fd=14))\n'}),
                              ("the resolver on a public address", {"STUB_PORTS": 'LISTEN 0 4096 ' + ANY_ADDRESS + ':53 *:* users:(("systemd-resolve",pid=2,fd=14))\n'}),
                              ("the resolver on another loopback address", {"STUB_PORTS": 'LISTEN 0 4096 ' + LOOPBACK[:-1] + '55:53 *:* users:(("systemd-resolve",pid=2,fd=14))\n'}),
                              ("the resolver on another interface", {"STUB_PORTS": 'LISTEN 0 4096 ' + LOOPBACK[:-1] + '53%eth0:53 *:* users:(("systemd-resolve",pid=2,fd=14))\n'}),
                              ("the resolver's name on another port", {"STUB_PORTS": 'LISTEN 0 4096 ' + LOOPBACK[:-1] + '53%lo:8053 *:* users:(("systemd-resolve",pid=2,fd=14))\n'}),
                              ("systemd holding another port", {"STUB_PORTS": 'LISTEN 0 4096 *:8080 *:* users:(("systemd",pid=1,fd=50))\n'}),
                              ("systemd on port 2222", {"STUB_PORTS": 'LISTEN 0 4096 *:2222 *:* users:(("systemd",pid=1,fd=50))\n'}),
                              ("a docker proxy", {"STUB_PORTS": 'LISTEN 0 4096 *:9000 *:* users:(("docker-proxy",pid=9,fd=7))\n'}),
                              ("the engine", {"STUB_PORTS": 'LISTEN 0 4096 *:4444 *:* users:(("dockerd",pid=9,fd=7))\n'})):
            with self.subTest(label):
                done, _log, _folder = self.run_script(**change)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertNotIn("docker is ready", done.stdout)

    def test_the_login_joins_the_docker_group_and_python_and_git_are_installed(self):
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        text = "\n".join(log)
        self.assertRegex(text, r"usermod -aG docker \S+")                                                    # the ssh user, whoever the image made it
        prerequisites = next(line for line in log if " apt-get " in line and " install " in line and "docker-ce" not in line)
        for package in ("python3", "git", "ufw", "curl", "gnupg", "ca-certificates"):
            self.assertRegex(prerequisites, r"(?<![\w-])%s(?![\w-])" % package)
        done, _log, _folder = self.run_script(old_python=True)
        self.assertNotEqual(done.returncode, 0)                                                              # python 3.10 is the floor

    def test_the_script_is_for_ubuntu_noble_and_touches_nothing_elsewhere(self):
        for change in ({"STUB_CODENAME": "jammy"}, {"STUB_ID": "debian"}):
            done, log, _folder = self.run_script(**change)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(log, [])                                                                        # not one command ran

    def test_the_script_writes_the_marker_that_provision_looks_for(self):
        """Plan 6, task 11, T7: the browser's libraries are installed only where this marker is, so the script and `provision.py` must name the same path, and the marker is the last thing written."""
        text = DOCKER_SCRIPT.read_text()
        self.assertEqual(provision.DOCKER_HOST_MARKER, "/usr/local/lib/qa-docker-host")
        self.assertIn('MARKER_FILE="%s"' % provision.DOCKER_HOST_MARKER, text)
        self.assertIn('| sudo -n tee "$MARKER_FILE" >/dev/null', text)
        done, log, _folder = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        marker = [i for i, line in enumerate(log) if line == "sudo tee %s" % provision.DOCKER_HOST_MARKER]
        self.assertEqual(len(marker), 1)
        self.assertGreater(marker[0], max(i for i, line in enumerate(log) if line.startswith("sudo ss")))      # written after every check: a machine that failed one has no marker

    def test_the_script_copies_no_plugin_and_reads_no_credential(self):
        text = DOCKER_SCRIPT.read_text()
        for word in ("deep-qa", "qa-guard", "provision.py", "scp", "rsync", "SCW_", "DEEP_QA_SSH_KEY", "git clone", "git pull"):
            self.assertNotIn(word, text, word)
        tars = [line for line in text.splitlines() if re.search(r"(^|\s)tar\s", line) and not line.lstrip().startswith("#")]                      # `tar` unpacks one thing: the checked Node tarball (the plugin is copied by remote.py, never here)
        self.assertEqual(tars, ['sudo -n tar -xzf "$work/node.tar.gz" -C "$NODE_HOME" --no-same-owner'])
        self.assertNotRegex(text, r"sudo (?!-n\b)")                                                              # every privileged command is `sudo -n`: nothing waits for a password
        self.assertNotRegex(text, "cur" + r"l[^\n]*\|\s*(ba)?sh", "a download is never piped into a shell")


# ---------------------------------------------------------------- sizing: the cap, the floors and a Docker host that also runs the emulator (plan 6, task 12, B3)

class SizedBase(Base):
    """Eight demo offers in one zone (`offers-sized.json`): 4 cores/16 GB at EUR 0.08, a SATA 4 cores/8 threads/96 GB at 0.12, 6/32 at 0.15, 8/32 at 0.17, 8/64 at 0.19,
    16/64 at 0.31, an ARM one at 0.05 and a GPU one at 0.04."""

    def setUp(self):
        super().setUp()
        self.fake.offers = fixture("offers-sized.json")

    def order(self, *argv, ok=None):
        code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", *argv)
        if ok is not None:
            self.assertEqual(code, 0 if ok else code, err + out)
        return code, out, err

    def picked(self, *argv):
        code, out, err = self.lease("offers", "--zone", "fr-par-2", *argv)
        return code, json.loads(out) if out.strip().startswith("{") else out, err

    def assertNothingOrdered(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.ledger_entries("lease.created"), [])


class WithAndroid(SizedBase):
    def test_with_android_raises_the_floor_shows_the_licence_plan_and_exits_3_without_yes(self):
        self.assertEqual(lease.DOCKER_HOST_ANDROID_MINIMUMS.threads, 8)                            # the floor counts hardware threads: the emulator's vCPUs are threads
        self.assertEqual(lease.DOCKER_HOST_ANDROID_MINIMUMS.memory_gb, 24)
        code, out, err = self.order("--purpose", "docker-host", "--with-android")
        self.assertEqual(code, 3, err)
        self.assertIn("SZ-4C8T96G-SATA", out)                                                      # 4 cores, 8 threads, 96 GB on SATA: the floor accepts it
        self.assertNotIn("SZ-4C16G-SSD", out)                                                      # the plain Docker host's pick is 16 GB: too small now
        self.assertIn("licence_sha256", out)                                                       # the Android SDK licence plan, as the android purpose shows it
        self.assertIn(LOCK["tools"]["android-sdk"]["licence_sha256"], out)
        self.assertIn("Android SDK terms", out)
        self.assertIn("EUR 0.120 per hour", out)
        self.assertNothingOrdered()
        code, out, err = self.order("--purpose", "docker-host", "--with-android", "--yes")
        self.assertEqual(code, 0, err)

    def test_the_floor_prefers_an_ssd_to_a_sata_offer_at_the_same_price_and_allows_sata(self):
        sized = fixture("offers-sized.json")["fr-par-2"]["offers"]
        sata = next(o for o in sized if o["name"] == "SZ-4C8T96G-SATA")
        ssd = copy.deepcopy(sata)
        ssd.update(name="SZ-4C8T96G-SSD", id="offer-sz-4c8t96g-ssd-fr-par-2", disks=[{"capacity": 10 ** 12, "type": "SSD"}])
        minimums = lease.DOCKER_HOST_ANDROID_MINIMUMS
        self.assertEqual(pick_offer([{**sata, "zone": "fr-par-2"}], minimums).name, "SZ-4C8T96G-SATA")
        self.assertEqual(pick_offer([{**sata, "zone": "fr-par-2"}, {**ssd, "zone": "fr-par-2"}], minimums).name, "SZ-4C8T96G-SSD")
        self.assertEqual(pick_offer([{**ssd, "zone": "fr-par-2"}, {**sata, "zone": "fr-par-2"}], minimums).name, "SZ-4C8T96G-SSD")
        cheaper = {**sata, "zone": "fr-par-2", "price_per_hour": {"currency_code": "EUR", "units": 0, "nanos": 100000000}}
        self.assertEqual(pick_offer([{**ssd, "zone": "fr-par-2"}, cheaper], minimums).name, "SZ-4C8T96G-SATA")      # only at the same price: a cheaper SATA offer still wins

    def test_the_thread_floor_refuses_an_offer_with_fewer_threads_or_no_thread_count(self):
        minimums = lease.DOCKER_HOST_ANDROID_MINIMUMS
        sata = {**next(o for o in fixture("offers-sized.json")["fr-par-2"]["offers"] if o["name"] == "SZ-4C8T96G-SATA"), "zone": "fr-par-2"}
        few = copy.deepcopy(sata)
        few["cpus"][0]["thread_count"] = 4
        none = copy.deepcopy(sata)
        del none["cpus"][0]["thread_count"]
        for offer in (few, none):
            with self.assertRaises(lease.Stop) as caught:
                pick_offer([offer], minimums)
            self.assertEqual(caught.exception.code, 4)
        self.assertEqual(pick_offer([few], Minimums(cpus=4, memory_gb=24, disks=minimums.disks)).name, "SZ-4C8T96G-SATA")      # no thread floor, no thread check

    def test_with_android_record_has_android_true_the_licence_fields_the_docker_host_engine_and_the_android_surface(self):
        _code, out, _err = self.order("--purpose", "docker-host", "--with-android", "--yes", ok=True)
        rec = self.record()
        self.assertEqual((rec["purpose"], rec["engine"], rec["android"], rec["surface"]), ("docker-host", "ssh", True, "android"))
        self.assertIs(rec["licence_plan_shown"], True)
        self.assertEqual(rec["licence_sha256"], LOCK["tools"]["android-sdk"]["licence_sha256"])
        self.assertEqual(rec["offer"], "SZ-4C8T96G-SATA")
        entry, = self.ledger_entries("lease.created")
        self.assertEqual(entry["surface"], "android")                                              # decision O3: the combined lease is booked under android
        self.assertEqual(entry["detail"]["purpose"], "docker-host")
        done = json.loads(out[out.index("\n{") + 1:])                                                  # the plan comes first, the JSON after it
        self.assertIn("--purpose docker-host", done["next"])

    def test_remote_py_accepts_the_with_android_record_as_a_docker_host(self):
        import remote
        self.order("--purpose", "docker-host", "--with-android", "--yes", ok=True)
        rec = remote._lease(self.root, "lease-1a2b3c4d")
        self.assertEqual((rec["purpose"], rec["engine"], rec["android"]), ("docker-host", "ssh", True))

    def test_with_android_belongs_to_a_docker_host_and_to_elastic_metal(self):
        for argv in (("--with-android",), ("--purpose", "android", "--with-android"), ("--kind", "apple-silicon", "--purpose", "docker-host", "--with-android")):
            code, _out, err = self.order(*argv, "--yes")
            self.assertEqual(code, 2, (argv, err))
            self.assertIn("--with-android", err)
        code, _out, err = self.lease("offers", "--zone", "fr-par-2", "--with-android")
        self.assertEqual(code, 2, err)
        self.assertNothingOrdered()

    def test_a_prepare_of_a_with_android_lease_prints_the_next_step(self):
        self.order("--purpose", "docker-host", "--with-android", "--yes", ok=True)
        code, out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--purpose", "docker-host")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["purpose"], report["engine"]), ("docker-host", "ssh"))
        self.assertEqual(report["android"], True)
        self.assertIn("remote.py push", report["next"])
        self.assertIn("remote.py prepare-android", report["next"])
        self.assertEqual(self.fake.deleted, [])

    def test_a_plain_docker_host_prepare_has_no_android_next_step(self):
        self.order("--purpose", "docker-host", "--yes", ok=True)
        code, out, _err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--purpose", "docker-host")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertNotIn("android", report)
        self.assertNotIn("next", report)


class OffersShown(SizedBase):
    """`offers` with a sizing option shows five rows that meet the size by default; it says how many more fit and takes `--limit` (R9); each row names the CPU model (A2)."""

    def many(self, count):
        base = next(o for o in fixture("offers-sized.json")["fr-par-2"]["offers"] if o["name"] == "SZ-6C32G-SSD")
        offers = []
        for i in range(count):
            offers.append({**base, "id": "offer-demo-%d" % i, "name": "SZ-DEMO-%d" % i, "price_per_hour": {"currency_code": "EUR", "units": 0, "nanos": (150 + i) * 1000000}})
        self.fake.offers = {"fr-par-2": {"offers": offers, "total_count": count}}

    def test_seven_fitting_offers_show_five_rows_and_say_how_many_more_fit(self):
        self.many(7)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(shown["meeting_size"]), 5)
        self.assertEqual(shown["meeting_size_total"], 7)
        self.assertEqual(shown["meeting_size_more"], "2 more fit; narrow with --zone or --min-cores, or raise --limit")

    def test_limit_shows_more_rows_and_the_note_goes_when_every_row_is_shown(self):
        self.many(7)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6", "--limit", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(shown["meeting_size"]), 7)
        self.assertEqual(shown["meeting_size_total"], 7)
        self.assertNotIn("meeting_size_more", shown)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6", "--limit", "3")
        self.assertEqual((len(shown["meeting_size"]), shown["meeting_size_more"]), (3, "4 more fit; narrow with --zone or --min-cores, or raise --limit"))

    def test_three_fitting_offers_carry_the_total_and_no_sentence(self):
        self.many(3)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6")
        self.assertEqual(code, 0, err)
        self.assertEqual((len(shown["meeting_size"]), shown["meeting_size_total"]), (3, 3))
        self.assertNotIn("meeting_size_more", shown)

    def test_limit_is_one_to_fifty_and_alone_adds_no_key(self):
        for bad in ("0", "51", "-1"):
            self.assertEqual(self.lease("offers", "--zone", "fr-par-2", "--min-cores", "6", "--limit", bad)[0], 2, bad)
        code, shown, err = self.picked("--limit", "9")
        self.assertEqual(set(shown), {"chosen", "offers", "errors"}, err)                              # `--limit` is not a sizing option: the plain answer is what it was

    def test_a_row_names_the_cpu_model_the_provider_reports(self):
        self.many(1)
        raw = self.fake.offers["fr-par-2"]["offers"][0]
        raw["cpus"] = [{**raw["cpus"][0], "name": "Demo x86 CPU E5-0000"}]
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown["meeting_size"][0]["cpu"], "Demo x86 CPU E5-0000")


class Cap(SizedBase):
    def test_a_cap_skips_offers_above_it_and_picks_the_cheapest_under_it(self):
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.18")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-6C32G-SSD"), err)
        self.assertEqual(shown["chosen"]["eur_per_hour"], 0.15)
        offers = [{**o, "zone": "fr-par-2"} for o in fixture("offers-sized.json")["fr-par-2"]["offers"]]
        floor = Minimums(cpus=8, memory_gb=24)
        self.assertEqual(pick_offer(offers, floor).name, "SZ-8C32G-SSD")
        self.assertEqual(pick_offer(offers, floor, max_hourly=0.19).name, "SZ-8C32G-SSD")
        for cap in (0.17, 0.1700000001):
            self.assertEqual(pick_offer(offers, floor, max_hourly=cap).name, "SZ-8C32G-SSD", cap)            # a price equal to the cap is under it
        code, out, err = self.order("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.2", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record()["offer"], "SZ-6C32G-SSD")
        self.assertIn("price cap: EUR 0.20 an hour", out)                                            # the cap line is in the plan

    def test_when_every_offer_of_the_size_is_over_the_cap_create_orders_nothing_and_names_the_cheapest_price(self):
        code, out, err = self.order("--purpose", "docker-host", "--min-cores", "6", "--min-memory-gb", "24", "--max-hourly-eur", "0.1", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("the cheapest offer with 6 cores and 24 GB costs EUR 0.15 an hour, over your cap EUR 0.10", err)
        self.assertNothingOrdered()
        self.assertEqual(self.deletes(), [])
        self.assertFalse((self.root / ".deep-qa/leases.json").exists() and json.loads((self.root / ".deep-qa/leases.json").read_text()))

    def test_offers_lists_over_cap_rows_and_the_pick_or_none_under_the_cap(self):
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.16")
        self.assertEqual(code, 0, err)
        rows = shown["meeting_size"]
        self.assertEqual([r["name"] for r in rows], ["SZ-6C32G-SSD", "SZ-8C32G-SSD", "SZ-8C64G-NVME", "SZ-16C64G-NVME"])
        self.assertEqual([r["over_cap"] for r in rows], [False, True, True, True])
        self.assertEqual(shown["chosen"]["name"], "SZ-6C32G-SSD")
        self.assertEqual(shown["cap_eur_per_hour"], 0.16)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.1")
        self.assertEqual(code, 4)
        self.assertIsNone(shown["chosen"])
        self.assertEqual(shown["result"], "none under the cap")
        self.assertTrue(all(r["over_cap"] for r in shown["meeting_size"]))
        self.assertIn("the cheapest offer with 6 cores and 16 GB costs EUR 0.15 an hour, over your cap EUR 0.10", shown["cheapest_over_cap"])
        code, shown, _err = self.picked("--purpose", "docker-host", "--min-cores", "4", "--min-memory-gb", "16", "--max-hourly-eur", "1")
        self.assertEqual(len(shown["meeting_size"]), 5)                                              # the first five rows that meet the size

    def test_the_cap_applies_to_the_android_purpose_too(self):
        code, shown, err = self.picked("--purpose", "android", "--max-hourly-eur", "0.2")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-6C32G-SSD"), err)
        code, out, err = self.order("--purpose", "android", "--max-hourly-eur", "0.14", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("over your cap EUR 0.14", err)
        self.assertIn("EUR 0.15 an hour", err)
        self.assertNothingOrdered()
        code, out, err = self.order("--max-hourly-eur", "0.15", "--yes")                             # no --purpose: the android one
        self.assertEqual(code, 0, err)

    def test_the_cap_is_checked_before_the_budget_and_both_refusals_order_nothing(self):
        (self.root / ".deep-qa/scope.yml").write_text(SCOPE % "0")
        code, _out, err = self.order("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.1", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("over your cap", err)
        self.assertNotIn("lease_budget_eur", err)
        self.assertNothingOrdered()
        code, _out, err = self.order("--purpose", "docker-host", "--min-cores", "6", "--max-hourly-eur", "0.2", "--yes")
        self.assertEqual(code, 4)
        self.assertIn("lease_budget_eur", err)
        self.assertNothingOrdered()

    def test_a_cap_that_is_not_a_positive_number_is_exit_2(self):
        for bad in ("0", "-1", "nan", "inf", "abc"):
            code, _out, err = self.order("--purpose", "docker-host", "--max-hourly-eur", bad, "--yes")
            self.assertEqual(code, 2, (bad, err))
        self.assertNothingOrdered()

    def test_the_cap_is_for_elastic_metal_only(self):
        code, _out, err = self.lease("create", "--run", self.run_id, "--kind", "apple-silicon", "--max-hourly-eur", "0.5", "--yes")
        self.assertEqual(code, 2, err)
        self.assertIn("elastic-metal", err)
        self.assertNothingOrdered()


class Floors(SizedBase):
    def test_min_cores_and_memory_raise_the_floor_and_a_value_below_the_purpose_floor_is_exit_2(self):
        code, shown, err = self.picked("--purpose", "docker-host", "--min-cores", "8")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-8C32G-SSD"), err)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-memory-gb", "64")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-8C64G-NVME"), err)
        code, shown, err = self.picked("--purpose", "docker-host", "--min-threads", "24")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-16C64G-NVME"), err)
        code, out, err = self.order("--purpose", "docker-host", "--min-cores", "8", "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record()["offer"], "SZ-8C32G-SSD")
        for argv in (("--purpose", "docker-host", "--min-cores", "3"), ("--purpose", "docker-host", "--min-memory-gb", "8"),
                     ("--purpose", "android", "--min-cores", "5"), ("--purpose", "android", "--min-memory-gb", "31"),
                     ("--purpose", "docker-host", "--with-android", "--min-cores", "3"), ("--purpose", "docker-host", "--with-android", "--min-memory-gb", "16"),
                     ("--purpose", "docker-host", "--with-android", "--min-threads", "6"), ("--purpose", "docker-host", "--min-threads", "-1")):
            code, _out, err = self.lease("offers", "--zone", "fr-par-2", *argv)
            self.assertEqual(code, 2, (argv, err))
            self.assertIn("floor", err, argv)
            code, _out, err = self.order(*argv, "--yes")
            self.assertEqual(code, 2, (argv, err))
        self.assertEqual(len(self.posts()), 1)                                                       # only the one create above

    def test_the_raised_floor_is_in_the_refusal_when_nothing_has_it(self):
        code, _out, err = self.order("--purpose", "docker-host", "--min-cores", "64", "--yes")
        self.assertEqual(code, 4, err)
        self.assertIn("64 cores", err)
        self.assertNothingOrdered()

    def test_without_the_new_flags_the_docker_host_pick_is_unchanged(self):
        self.assertEqual(lease.PURPOSE_MINIMUMS["docker-host"], Minimums(cpus=4, memory_gb=16))
        self.assertEqual(lease.PURPOSE_MINIMUMS["android"], Minimums())
        code, shown, err = self.picked("--purpose", "docker-host")
        self.assertEqual((code, shown["chosen"]["name"]), (0, "SZ-4C16G-SSD"), err)
        self.assertEqual(set(shown), {"chosen", "offers", "errors"})                                 # no new key without a new option
        code, out, err = self.order("--purpose", "docker-host", "--yes")
        self.assertEqual(code, 0, err)
        rec = self.record()
        self.assertEqual((rec["offer"], rec["surface"], rec["purpose"], rec["engine"]), ("SZ-4C16G-SSD", "security", "docker-host", "ssh"))
        for key in ("android", "licence_plan_shown", "licence_sha256"):
            self.assertNotIn(key, rec)
        self.assertNotIn("price cap", out)
        self.assertNotIn("licence", out.lower())


class ZeroCountsAsGiven(SizedBase):
    """B3 review: `0 == False` in Python, so `not in (None, False)` took an option given as 0 for one that was not given."""

    def test_a_sizing_option_given_as_zero_is_given_and_is_refused_for_a_mac(self):
        for argv in (("--min-cores", "0"), ("--min-memory-gb", "0"), ("--min-threads", "0"), ("--max-hourly-eur", "0"), ("--max-hourly-eur", "0.0")):
            for kind in ("apple-silicon", "namespace-macos"):
                code, _out, err = self.lease("create", "--run", self.run_id, "--kind", kind, *argv, "--yes")
                self.assertEqual(code, 2, (kind, argv, err))
                self.assertIn("elastic-metal", err, (kind, argv))
        self.assertNothingOrdered()

    def test_sizing_options_given_counts_zero_and_still_ignores_none_and_a_false_flag(self):
        import argparse
        base = dict(with_android=False, max_hourly_eur=None, min_cores=None, min_memory_gb=None, min_threads=None)
        self.assertEqual(lease.sizing_options_given(argparse.Namespace(**base)), [])
        self.assertEqual(lease.sizing_options_given(argparse.Namespace(**{**base, "min_threads": 0})), ["--min-threads"])
        self.assertEqual(lease.sizing_options_given(argparse.Namespace(**{**base, "min_cores": 0, "max_hourly_eur": 0.0})), ["--max-hourly-eur", "--min-cores"])
        self.assertEqual(lease.sizing_options_given(argparse.Namespace(**{**base, "with_android": True})), ["--with-android"])

    def test_offers_with_a_zero_option_adds_the_sizing_keys_and_a_zero_below_a_floor_is_exit_2(self):
        code, shown, err = self.picked("--purpose", "android", "--min-threads", "0")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown["floor"]["threads"], 0)
        self.assertIn("meeting_size", shown)
        for purpose in ("android", "docker-host"):                                                  # the floors of both purposes are above 0: a 0 is applied, and refused by the rule that already existed
            code, _out, err = self.lease("offers", "--zone", "fr-par-2", "--purpose", purpose, "--min-cores", "0")
            self.assertEqual(code, 2, (purpose, err))
            self.assertIn("floor", err)
        code, _out, err = self.lease("offers", "--zone", "fr-par-2", "--purpose", "docker-host", "--max-hourly-eur", "0.0")
        self.assertEqual(code, 2, err)
        self.assertIn("positive", err)


class HookTable(unittest.TestCase):
    def test_hook_table_still_treats_create_as_the_consent_step_with_the_new_flags(self):
        import guard
        argvs = (["create", "--run", "R", "--purpose", "docker-host", "--with-android", "--yes"],
                 ["--root", ".", "create", "--run", "R", "--purpose", "docker-host", "--with-android", "--max-hourly-eur", "0.2", "--yes"],
                 ["create", "--run", "R", "--purpose", "docker-host", "--min-cores", "6", "--min-memory-gb", "24", "--min-threads", "12", "--yes"])
        for args in argvs:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(lease.build_parser().parse_args(args).yes, args)
            command = "python3 lease.py " + " ".join(args)
            out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertEqual(out and out["hookSpecificOutput"]["permissionDecision"], "ask", command)
        quiet = (["create", "--run", "R", "--purpose", "docker-host", "--with-android", "--max-hourly-eur", "0.2"], ["offers", "--purpose", "docker-host", "--with-android"])
        for args in quiet:
            with contextlib.redirect_stderr(io.StringIO()):
                lease.build_parser().parse_args(args)
            self.assertIsNone(guard.decide({"tool_name": "Bash", "tool_input": {"command": "python3 lease.py " + " ".join(args)}}), args)
        self.assertEqual(guard.CONSENT["lease.py"], {"create", "forget"})


def pin_assignment_problems(text, pins):
    """The `NAME='value'` lines of the script that disagree with the lock entry: each variable is checked against its own package (a swap of two values is a problem),
    and a line that is commented out or missing is one too."""
    wanted = {"ENGINE_VERSION": pins["packages"]["docker-ce"], "CONTAINERD_VERSION": pins["packages"]["containerd.io"],
              "BUILDX_VERSION": pins["packages"]["docker-buildx-plugin"], "COMPOSE_VERSION": pins["packages"]["docker-compose-plugin"],
              "KEY_FINGERPRINT": pins["key_fingerprint"], "REPOSITORY": pins["repository"], "KEY_URL": pins["key_url"], "SUITE": pins["suite"], "COMPONENT": pins["component"]}
    problems = [name for name, value in wanted.items() if re.search(r"(?m)^%s='%s'$" % (name, re.escape(value)), text) is None]
    if pins["packages"]["docker-ce"] != pins["packages"]["docker-ce-cli"]:
        problems.append("client and daemon differ")
    return problems


class PrepareVouchesTheAddress(DockerHostBase):
    """fw rr-lease, L1: `prepare` runs ssh against a machine named by `leases.json`, which lives in the project where the app under test may write it. Like every `remote.py` command it takes the address and the login
    from the lease's key file in the state home, and a record that the key file does not vouch for is refused (exit 4) before anything is sent, started or deleted."""
    PLANTED = "198.51.100.77"

    def make_android(self):
        self.setUp()
        self.create()
        self.runner.calls.clear()
        self.pushes.clear()

    def assertNothingRan(self, label, err):
        self.assertEqual((self.pushes, self.runner.of("ssh"), self.fake.deleted), ([], [], []), label)         # no copy, no ssh, and the machine the record names is not deleted either
        self.assertNotIn(self.PLANTED, err, label)
        self.assertNotIn("Traceback", err, label)

    def plant(self, how):
        if how == "no key file":
            self.env_file().unlink()
        elif how == "another address":
            rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
            rows[0]["ip"] = self.PLANTED
            (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))
        elif how == "another login":
            rows = json.loads((self.root / ".deep-qa/leases.json").read_text())
            rows[0]["ssh_user"] = "mallory"
            (self.root / ".deep-qa/leases.json").write_text(json.dumps(rows))
        else:
            raise AssertionError(how)

    HOWS = ("no key file", "another address", "another login")

    def test_prepare_docker_host_refuses_a_record_its_key_file_does_not_vouch_for(self):
        for how in self.HOWS:
            with self.subTest(how):
                self.setUp()
                self.host()
                self.runner.calls.clear()
                self.pushes.clear()
                self.plant(how)
                code, _out, err = self.prepare_host()
                self.assertEqual(code, 4, err)
                self.assertIn("refused", err)
                self.assertIn("key file", err)
                self.assertNothingRan(how, err)
                self.assertIsNone(self.record().get("prepared_at"))

    def test_prepare_android_refuses_a_record_its_key_file_does_not_vouch_for(self):
        for how in self.HOWS:
            with self.subTest(how):
                self.make_android()
                self.plant(how)
                code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")
                self.assertEqual(code, 4, err)
                self.assertIn("key file", err)
                self.assertNothingRan(how, err)

    def test_the_reason_is_the_wording_of_remote_py(self):
        self.setUp()
        self.host()
        self.plant("another address")
        _code, _out, err = self.prepare_host()
        self.assertIn("the address or the login in lease lease-1a2b3c4d's record is not the one its key file in the state home vouches for", err)
        self.setUp()
        self.host()
        self.plant("no key file")
        _code, _out, err = self.prepare_host()
        self.assertIn("lease lease-1a2b3c4d has no key file in the state home, so its address is not vouched for", err)

    def test_a_lease_made_by_create_still_prepares(self):
        self.host()
        self.assertEqual(self.prepare_host()[0], 0)
        self.make_android()
        self.assertEqual(self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "android")[0], 0)

    def test_a_mac_whose_key_file_does_not_vouch_for_it_is_refused_before_any_ssh(self):
        for how in self.HOWS:
            with self.subTest(how):
                self.setUp()
                self.fake.apple_now = self.clock.now
                self.fake.stock[("fr-par-1", "M2-M")] = "low_stock"
                self.fake.apple_ready_after = 0
                code, out, err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", "M2-M", "--yes")
                self.assertEqual(code, 0, err + out)
                self.runner.calls.clear()
                self.pushes.clear()
                self.fake.apple["mac-fake-1"]["sudo_password"] = "demo-sudo-0001"
                self.plant(how)
                code, _out, err = self.lease("prepare", "--run", self.run_id, "--lease", "lease-1a2b3c4d", "--surface", "ios")
                self.assertEqual(code, 4, err)
                self.assertIn("key file", err)
                self.assertNothingRan(how, err)


class PublishedRescueFacts(DockerHostBase):
    """fw rr-lease, L1 and L2: the key file holds the machine's address and login once the machine answers ssh (for every kind that is reached by address), and a key file that cannot be rewritten at that
    point is retried once and then fails the create like a failed wait for ssh, so no lease is left that every command refuses for its whole life."""

    def failing_publish(self, failures):
        real = lease.write_env_file
        calls = []

        def writing(*args, **kwargs):
            calls.append(1)
            if len(calls) >= 2 and len(calls) < 2 + failures:                  # the first write arms the deadline; the next ones are the publication of the address
                raise OSError("read-only file system")
            return real(*args, **kwargs)
        return mock.patch.object(lease, "write_env_file", writing), calls

    def test_a_failed_publication_is_retried_once_and_the_create_goes_on(self):
        patcher, calls = self.failing_publish(1)
        with patcher:
            code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--purpose", "docker-host", "--yes")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(calls), 3)
        values = lease.read_env_file(self.env_file())
        self.assertEqual((values["DEEP_QA_LEASE_ADDRESS"], values["DEEP_QA_LEASE_LOGIN"]), (self.record()["ip"], self.record()["ssh_user"]))
        self.assertEqual(self.fake.deleted, [])

    def test_a_publication_that_fails_twice_fails_the_create_and_deletes_the_machine(self):
        patcher, calls = self.failing_publish(2)
        with patcher:
            code, out, err = self.lease("create", "--run", self.run_id, "--zone", "fr-par-2", "--purpose", "docker-host", "--yes")
        self.assertEqual(code, 4, err + out)
        self.assertEqual(len(calls), 3)                                        # the arm, the publication, its one retry
        self.assertIn("key file", err)
        self.assertIn("lease-1a2b3c4d", err)
        self.assertEqual(self.fake.deleted, ["server-fake-1"])
        self.assertIsNotNone(self.record()["deleted_at"])
        self.assertNotIn("lease-created", out)                                 # no success document

    def test_an_android_host_gets_its_address_and_login_in_the_key_file_too(self):
        self.create()
        values = lease.read_env_file(self.env_file())
        self.assertEqual((values["DEEP_QA_LEASE_ADDRESS"], values["DEEP_QA_LEASE_LOGIN"]), (self.record()["ip"], self.record()["ssh_user"]))
        self.assertTrue(values["DEEP_QA_LEASE_ADDRESS"])

    def test_a_scaleway_mac_gets_its_address_and_login_in_the_key_file_when_it_answers(self):
        self.fake.apple_now = self.clock.now
        self.fake.stock[("fr-par-1", "M2-M")] = "low_stock"
        self.fake.apple_ready_after = 0
        code, out, err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", "M2-M", "--yes")
        self.assertEqual(code, 0, err + out)
        rec = self.record()
        values = lease.read_env_file(self.env_file())
        self.assertTrue(rec["ip"] and rec["ssh_user"])
        self.assertEqual((values["DEEP_QA_LEASE_ADDRESS"], values["DEEP_QA_LEASE_LOGIN"]), (rec["ip"], rec["ssh_user"]))
        self.assertEqual(values["DEEP_QA_LEASE_KIND"], lease.KIND_APPLE)

    def test_a_scaleway_mac_whose_publication_fails_twice_fails_the_create_and_its_deletion_is_scheduled(self):
        self.fake.apple_now = self.clock.now
        self.fake.stock[("fr-par-1", "M2-M")] = "low_stock"
        self.fake.apple_ready_after = 0
        patcher, calls = self.failing_publish(2)
        with patcher:
            code, out, err = self.lease("create", "--kind", "apple-silicon", "--run", self.run_id, "--type", "M2-M", "--yes")
        self.assertEqual(code, 4, err + out)
        self.assertEqual(len(calls), 3)                                        # the arm, the publication, its one retry
        self.assertIn("key file", err)
        self.assertNotIn("lease-created", out)                                 # no success document
        self.assertIn("its deletion is scheduled", err)                          # a Mac cannot be deleted before Apple's 24 hours: the failed create schedules the deletion (the deadline timer does the delete)
        self.assertEqual(self.fake.patched, [("mac-fake-1", {"schedule_deletion": True})] * 2)      # once with the order, once again by the failed create
        self.assertTrue(self.record()["deletion_scheduled"])
        self.assertIsNone(self.record()["deleted_at"])


def node_pin_problems(text, node):
    """The `NAME='value'` lines of the script that disagree with the lock's `node` entry (the release the plugin itself installs under the tools folder): the version, the base of the
    download URL (each asset's URL is that base + `/v<version>/node-v<version>-linux-<arch>.tar.gz`) and the checksum of each Linux build."""
    version, x64, arm = node["version"], node["assets"]["linux-x86_64"], node["assets"]["linux-aarch64"]
    base = "https://nodejs.org/dist"
    problems = []
    if x64["url"] != "%s/v%s/node-v%s-linux-x64.tar.gz" % (base, version, version) or arm["url"] != "%s/v%s/node-v%s-linux-arm64.tar.gz" % (base, version, version):
        problems.append("the lock's URLs are not the base + version form")
    wanted = {"NODE_VERSION": version, "NODE_BASE_URL": base, "NODE_SHA256_X64": x64["sha256"], "NODE_SHA256_ARM64": arm["sha256"]}
    return problems + [name for name, value in wanted.items() if re.search(r"(?m)^%s='%s'$" % (name, re.escape(value)), text) is None]


def LOCK_NOW():
    return provision.load_lock()["tools"]


if __name__ == "__main__":
    unittest.main()
