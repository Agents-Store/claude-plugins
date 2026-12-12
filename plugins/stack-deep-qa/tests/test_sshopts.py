"""The shared ssh option set (`sshopts`): every ssh command line this plugin builds carries it, whoever builds it. No process starts here."""
from __future__ import annotations

import os
import re
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import doctor
import kvm
import lease
import sshopts
from test_doctor import make_runner, make_which, host

SET = ("ControlMaster=no", "ControlPath=none", "ControlPersist=no", "ForwardAgent=no", "ForwardX11=no", "HashKnownHosts=yes", "PermitLocalCommand=no")
HOST = "203.0.113.7"
KEY = "id_demo"


def settings(argv):
    return [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]


class Shared(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.run_id = "20261210-101500-abcd"
        (self.root / ".deep-qa/runs" / self.run_id).mkdir(parents=True)
        self.environ = {"DEEP_QA_KVM_SSH": "tester@" + HOST, "DEEP_QA_MAC_SSH": "mac-alias", "DEEP_QA_SSH_KEY": str(self.root / KEY)}
        self.rec = {"id": "lease-one", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": self.run_id, "server_id": "srv-1",
                    "name": "deepqa-%s-abcd" % self.run_id, "ip": "203.0.113.9", "ssh_user": "ubuntu", "prepared_at": "2026-12-10T12:00:00Z"}

    def builders(self):
        """`{name: (argv, is_tunnel, reads_user_config)}` for every ssh command line the plugin can build."""
        lease.save_record(self.root, self.rec)
        found = {"lease.ssh_argv": (lease.ssh_argv(self.rec, self.environ, "true", self.root), False, False)}
        env_host = kvm.host_from_env(self.root, self.run_id, self.environ)
        lease_host = kvm.host_from_lease(self.root, self.run_id, "lease-one", self.environ)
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
            options = settings(argv)
            for setting in SET:
                self.assertIn(setting, options, (name, argv))
            self.assertEqual(options.count(sshopts.CLEAR_FORWARDINGS) == 1, not tunnel, (name, argv))        # every call but the tunnel clears the forwards
            self.assertIn("--", argv, name)

    def test_a_lease_never_reads_the_users_ssh_configuration_and_a_named_host_always_does(self):
        for name, (argv, _tunnel, reads_config) in self.builders().items():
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
