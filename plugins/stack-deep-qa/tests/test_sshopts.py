"""The shared ssh option set (`sshopts`): every ssh command line this plugin builds carries it, whoever builds it. No process starts here."""
from __future__ import annotations

import os
import re
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
from hopmachine import vouch_lease
import doctor
import kvm
import lease
import sshopts
from cmdkit import Stop
from test_doctor import make_runner, make_which, host

SET = ("ControlMaster=no", "ControlPath=none", "ControlPersist=no", "ForwardAgent=no", "ForwardX11=no", "HashKnownHosts=yes", "PermitLocalCommand=no")
HOST = "203.0.113.7"
KEY = "id_demo"
CONFIG = "<folder>/ssh_config"


def settings(argv):
    return [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]


class Shared(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_id = "20261210-101500-abcd"
        (self.root / ".deep-qa/runs" / self.run_id).mkdir(parents=True)
        self.environ = {"DEEP_QA_KVM_SSH": "tester@" + HOST, "DEEP_QA_MAC_SSH": "mac-alias", "DEEP_QA_SSH_KEY": str(self.root / KEY), "XDG_STATE_HOME": str(make_project(self, {}))}   # the state home holds the key file that vouches for the lease
        self.rec = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                    "name": "deepqa-%s-abcd" % self.run_id, "ip": "203.0.113.9", "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}

    def builders(self):
        """`{name: (argv, is_tunnel, reads_user_config)}` for every ssh command line the plugin can build."""
        lease.save_record(self.root, self.rec)
        vouch_lease(self.root, self.rec, self.environ)
        found = {"lease.ssh_argv": (lease.ssh_argv(self.rec, self.environ, "true", self.root), False, False)}
        env_host = kvm.host_from_env(self.root, self.run_id, self.environ)
        lease_host = kvm.host_from_lease(self.root, self.run_id, "lease-one", self.environ)
        found["kvm alias command, lease host"] = (lease_host.alias_command(CONFIG, "true"), False, False)
        for label, host_ in (("env host", env_host), ("lease host", lease_host)):
            found["kvm command, %s" % label] = (host_.command("true"), False, host_.source == "DEEP_QA_KVM_SSH")
            found["kvm tunnel, %s" % label] = (host_.tunnel([41001]), True, host_.source == "DEEP_QA_KVM_SSH")
        calls = []
        doctor.run_checks(self.root, self.environ, which=make_which(), runner=make_runner(calls=calls), host=host(), skills_dir=self.root, probe=True)
        probes = [c for c in calls if c[0] == "ssh"]
        self.assertGreaterEqual(len(probes), 3)                                           # the Mac probe, the host probe and the host check
        for number, argv in enumerate(probes):
            found["doctor probe %d" % number] = (argv, False, True)
        return found

    def test_every_ssh_command_line_carries_the_shared_set(self):
        for name, (argv, tunnel, _config) in self.builders().items():
            if "alias" in name:
                continue                                                                    # its options are in the generated configuration: the next test
            options = settings(argv)
            for setting in SET:
                self.assertIn(setting, options, (name, argv))
            self.assertEqual(options.count(sshopts.CLEAR_FORWARDINGS) == 1, not tunnel, (name, argv))        # every call but the tunnel clears the forwards
            self.assertIn("--", argv, name)

    def test_the_alias_of_a_lease_carries_the_shared_set_in_a_generated_configuration_and_no_address_on_the_command_line(self):
        lease.save_record(self.root, self.rec)
        vouch_lease(self.root, self.rec, self.environ)
        host_ = kvm.host_from_lease(self.root, self.run_id, "lease-one", self.environ)
        argv = host_.alias_command(CONFIG, "true")
        self.assertEqual(argv, ["ssh", "-F", CONFIG, "--", "deepqa-lease-lease-one", "true"])
        self.assertEqual(settings(argv), [])
        text = host_.alias_config()
        lines = [line.strip() for line in text.splitlines()]
        for setting in SET + (sshopts.CLEAR_FORWARDINGS,):
            self.assertIn(setting.replace("=", " ", 1), lines)                              # the shared set, forwards cleared
        self.assertEqual(lines[0], "Host deepqa-lease-lease-one")
        self.assertIn("HostName 203.0.113.9", lines)
        self.assertIn("User ubuntu", lines)
        self.assertIn("IdentitiesOnly yes", lines)
        self.assertIn("StrictHostKeyChecking accept-new", lines)
        self.assertEqual(sum(1 for line in lines if line.startswith("UserKnownHostsFile ")), 1)
        for word in argv:
            self.assertNotIn("203.0.113.9", word)
            self.assertNotIn("ubuntu", word)
        named = kvm.host_from_env(self.root, self.run_id, self.environ)                     # a host the user named has no alias, and keeps the user's configuration
        self.assertIsNone(named.alias)
        for call in (named.alias_command, lambda *a: named.alias_config()):
            with self.assertRaises(Exception):
                call(CONFIG, "true")

    def test_the_ssh_facts_of_a_lease_are_values_and_both_builders_use_them(self):
        lease.save_record(self.root, self.rec)
        vouch_lease(self.root, self.rec, self.environ)
        facts = lease.ssh_facts(self.rec, self.environ, self.root)
        self.assertEqual(sorted(facts), ["address", "key", "known_hosts", "user"])
        self.assertEqual((facts["address"], facts["user"], facts["key"]), ("203.0.113.9", "ubuntu", str(self.root / KEY)))
        self.assertEqual(lease.ssh_argv(self.rec, self.environ, "true", self.root), ["ssh"] + lease.ssh_options(facts) + ["--", "203.0.113.9", "true"])
        host_ = kvm.host_from_lease(self.root, self.run_id, "lease-one", self.environ)
        self.assertEqual((host_.target, host_.facts), ("203.0.113.9", {"user": "ubuntu", "key": facts["key"], "known_hosts": facts["known_hosts"]}))
        self.assertEqual(host_.options, lease.ssh_options(facts, keepalive=15, clear_forwards=False))              # not cut out of an argv
        self.assertNotIn(sshopts.CLEAR_FORWARDINGS, settings(host_.options))
        for what, record, environ, code in (("no key", self.rec, {}, 4), ("a bad login", dict(self.rec, ssh_user="Bad User"), self.environ, 5), ("no login", dict(self.rec, ssh_user=None), self.environ, 5),
                                            ("a bad address", dict(self.rec, ip="not-an-address"), self.environ, 5)):
            with self.assertRaises(Stop) as raised:
                lease.ssh_facts(record, environ, self.root)
            self.assertEqual(raised.exception.code, code, what)

    def test_a_lease_never_reads_the_users_ssh_configuration_and_a_named_host_always_does(self):
        for name, (argv, _tunnel, reads_config) in self.builders().items():
            if "alias" in name:
                self.assertNotEqual(argv[argv.index("-F") + 1], os.devnull)                  # its own generated file, which holds nothing of the user's
                continue
            if reads_config:
                self.assertNotIn("-F", argv, name)                                           # the user may have named an alias
            else:
                self.assertEqual(argv[argv.index("-F") + 1], os.devnull, name)

    def test_the_effective_configuration_probe_sees_the_users_local_command_settings(self):
        env_host = kvm.host_from_env(self.root, self.run_id, self.environ)
        probe = settings(env_host.config())
        self.assertNotIn("PermitLocalCommand=no", probe)                                    # pinned, it would hide a PermitLocalCommand yes from the check
        for setting in SET[:-1]:
            self.assertIn(setting, probe)
        self.assertNotIn(sshopts.CLEAR_FORWARDINGS, probe)                                  # and clearing the forwards would hide theirs too

    def test_no_other_module_builds_an_ssh_command_line(self):
        """A new place that starts ssh must be added here, with the shared set: the list is closed."""
        builders = set()
        for script in sorted((PLUGIN / "skills").glob("*/scripts/*.py")) + sorted(HOOKS.glob("*.py")):
            text = script.read_text(encoding="utf-8")
            if re.search(r"""\[\s*["'](?:ssh|scp|sftp|rsync)["']""", text) or re.search(r"""Popen\(\s*\[\s*["']ssh""", text):
                builders.add(script.name)
        self.assertEqual(builders, {"doctor.py", "kvm.py", "lease.py"})

    def test_the_push_to_a_lease_uses_the_lease_command_line(self):
        text = (DEEPQA / "lease.py").read_text(encoding="utf-8")
        self.assertIn('push = ssh_argv(rec, environ,', text)                                # the tar push is one of the lease's own ssh calls, not a builder of its own


if __name__ == "__main__":
    unittest.main()
