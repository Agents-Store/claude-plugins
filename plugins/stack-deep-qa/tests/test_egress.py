"""The per-run Squid allow-list proxy (`egress.py`): the config it writes, the two networks and one container it starts,
what `down` removes, and which targets are allowed into it. No test here touches a real Docker engine: a scripted
engine answers every command."""
from __future__ import annotations

import io
import json
import os
import stat
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import egress
import provision
import sandbox
import scope as guard_scope

LOCK = provision.load_lock()
RUN = "20261209-101500-abcd"
RUN2 = "20261209-101501-beef"
PROXY = "qa-%s-egress" % RUN
NET_IN = "qa-%s_egress_in" % RUN
NET_OUT = "qa-%s_egress_out" % RUN
LABEL = provision.RUN_LABEL


def prefixes(calls, size=4):
    return [list(c[:size]) for c in calls]


class Engine:
    """A scripted Docker engine: containers and networks it was told to create, the commands it saw."""

    def __init__(self, *, image_ok=True, parse_ok=True, ready=True, running=True, networks=None, containers=None):
        self.calls = []
        self.image_ok, self.parse_ok, self.ready, self.running = image_ok, parse_ok, ready, running
        self.containers = dict(containers or {})     # name -> {"labels": {...}, "argv": [...]}
        self.networks = dict(networks or {})         # name -> {"labels": {...}, "internal": bool, "options": {...}}
        self.rm_fail = ()

    @staticmethod
    def _labels(argv):
        found = {}
        for index, word in enumerate(argv[:-1]):
            if word == "--label":
                key, _, value = argv[index + 1].partition("=")
                found[key] = value
        return found

    @staticmethod
    def _options(argv):
        found = {}
        for index, word in enumerate(argv[:-1]):
            if word == "-o":
                key, _, value = argv[index + 1].partition("=")
                found[key] = value
        return found

    def __call__(self, argv, **kw):
        argv = list(argv)
        self.calls.append(argv)
        head = argv[:3]
        if head == ["docker", "image", "inspect"]:
            return (0, "[]", "") if self.image_ok else (1, "", "No such image")
        if argv[:2] == ["docker", "run"]:
            if "parse" in argv and "-k" in argv:
                return (0, "", "") if self.parse_ok else (1, "", "FATAL: Bungled configuration line 9")
            name = argv[argv.index("--name") + 1]
            self.containers[name] = {"labels": self._labels(argv), "argv": argv}
            return 0, "abc123\n", ""
        if head == ["docker", "network", "inspect"]:
            name = argv[3]
            net = self.networks.get(name)
            if net is None:
                return 1, "", "Error: No such network: " + name
            return 0, json.dumps([{"Name": name, "Internal": net["internal"], "Labels": net["labels"],
                                   "Options": net["options"], "IPAM": {"Config": [{"Subnet": "198.51.100.0/24"}]}}]), ""
        if head == ["docker", "network", "create"]:
            self.networks[argv[-1]] = {"labels": self._labels(argv), "internal": "--internal" in argv,
                                       "options": self._options(argv)}
            return 0, "net-id\n", ""
        if head == ["docker", "network", "connect"]:
            return 0, "", ""
        if head == ["docker", "network", "rm"]:
            if argv[3] in self.rm_fail:
                return 1, "", "network has active endpoints"
            self.networks.pop(argv[3], None)
            return 0, "", ""
        if head == ["docker", "network", "ls"]:
            rows = [{"Name": n, "Labels": ",".join("%s=%s" % kv for kv in v["labels"].items())}
                    for n, v in self.networks.items()]
            return 0, "\n".join(json.dumps(r) for r in rows), ""
        if argv[:2] == ["docker", "exec"]:
            return (0, "", "") if self.ready else (1, "", "squid: ERROR: No running copy")
        if argv[:2] == ["docker", "logs"]:
            if self.ready:
                return 0, "", "2026/12/09 10:15:00| Accepting HTTP Socket connections at conn3 local=[::]:3128\n"
            return 0, "", "2026/12/09 10:15:00| Starting Squid Cache version 7.2\n"
        if argv[:2] == ["docker", "inspect"]:
            found = self.containers.get(argv[-1])
            if found is None:
                return 1, "", "Error: No such object"
            return 0, json.dumps([{"State": {"Running": self.running, "Status": "running" if self.running else "exited"},
                                   "Config": {"Labels": found["labels"]}}]), ""
        if argv[:2] == ["docker", "rm"]:
            self.containers.pop(argv[-1], None)
            return 0, "", ""
        if argv[:2] == ["docker", "ps"]:
            rows = [{"ID": "%012x" % (index + 1), "Names": name, "State": "running", "Status": "Up 5 seconds",
                     "Labels": ",".join("%s=%s" % kv for kv in v["labels"].items())}
                    for index, (name, v) in enumerate(self.containers.items())]
            return 0, "\n".join(json.dumps(r) for r in rows), ""
        return 0, "", ""

    def words(self):
        return [" ".join(c) for c in self.calls]


def A(host="staging.example.test", port=443):
    return egress.Allowed(host, port)


class Config(unittest.TestCase):
    def test_squid_conf_allows_only_listed_pairs(self):                         # Review Focus 1
        conf = egress.squid_conf([egress.Allowed("staging.example.test", 443)])
        self.assertIn("acl t1_host dstdomain staging.example.test", conf)
        self.assertIn("acl t1_port port 443", conf)
        self.assertIn("http_access allow CONNECT t1_host t1_port", conf)
        self.assertIn("http_access allow !CONNECT t1_host t1_port", conf)
        self.assertTrue(conf.rstrip().endswith("http_access deny all"))
        self.assertNotIn("allow all", conf)
        self.assertEqual(conf.count("dstdomain"), 1)

    def test_every_pair_gets_its_own_acl_pair_and_nothing_else_is_allowed(self):
        conf = egress.squid_conf([A("staging.example.test", 443), A("api.staging.example.test", 8443), A("staging.example.test", 80)])
        for index, (host, port) in enumerate((("staging.example.test", 443), ("api.staging.example.test", 8443),
                                              ("staging.example.test", 80)), start=1):
            self.assertIn("acl t%d_host dstdomain %s" % (index, host), conf)
            self.assertIn("acl t%d_port port %d" % (index, port), conf)
            self.assertIn("http_access allow CONNECT t%d_host t%d_port" % (index, index), conf)
        allows = [line for line in conf.splitlines() if line.startswith("http_access allow")]
        self.assertEqual(len(allows), 6)                         # CONNECT and plain HTTP for each of the three pairs
        for line in allows:                                      # an allow rule always names a host ACL and a port ACL
            self.assertRegex(line, r"_host t\d+_port$")
        self.assertNotIn("dstdomain .", conf)                    # never a whole domain with its subdomains

    def test_a_pair_listed_twice_is_listed_once(self):
        conf = egress.squid_conf([A(), A(), A("other.example.test", 443)])
        self.assertEqual(conf.count("dstdomain"), 2)

    def test_the_rules_come_in_the_order_that_makes_them_safe(self):
        conf = egress.squid_conf([A("a.example.test", 443), A("b.example.test", 8443)])
        lines = [line for line in conf.splitlines() if line.startswith("http_access")]
        deny_ip = lines.index("http_access deny ip_literal")
        allow_connect = [i for i, l in enumerate(lines) if l.startswith("http_access allow CONNECT")]
        deny_connect = lines.index("http_access deny CONNECT")
        allow_plain = [i for i, l in enumerate(lines) if l.startswith("http_access allow !CONNECT")]
        self.assertEqual(deny_ip, 0)                             # an IP literal is refused before any allow rule
        self.assertTrue(max(allow_connect) < deny_connect < min(allow_plain))
        self.assertEqual(lines[-1], "http_access deny all")

    def test_the_config_has_no_cache_no_identifying_headers_and_logs_to_the_container(self):
        conf = egress.squid_conf([A()])
        for line in ("cache deny all", "via off", "forwarded_for delete", "access_log stdio:/dev/stdout",
                     "cache_log /dev/stderr", "http_port %d" % egress.PORT):
            self.assertIn(line + "\n", conf, line)
        self.assertNotIn("cache_dir", conf)
        # nothing that needs a writable system folder: the proxy runs read-only with a memory folder at /tmp only
        self.assertIn("pid_filename /tmp/squid.pid", conf)
        self.assertIn("coredump_dir /tmp", conf)

    def test_ip_literal_destinations_are_refused(self):
        self.assertIn("http_access deny ip_literal", egress.squid_conf([]))
        regex = [l for l in egress.squid_conf([]).splitlines() if l.startswith("acl ip_literal")][0]
        self.assertIn("dstdom_regex", regex)
        for bad in ("203.0.113.10", "198.51.100.7", "::1", "[::1]", "2001:db8::1", "0x7f.0.0.1", "2130706433", "198.51.100.04", ""):
            with self.assertRaises(ValueError, msg=bad):
                egress.Allowed(bad, 443)

    def test_the_ip_literal_pattern_catches_what_it_must_and_spares_real_names(self):
        import re
        regex = [l for l in egress.squid_conf([]).splitlines() if l.startswith("acl ip_literal")][0]
        patterns = regex.split()[4:]                             # after `acl ip_literal dstdom_regex -i`
        self.assertEqual(len(patterns), 2)
        compiled = [re.compile(p, re.I) for p in patterns]

        def literal(host):
            return any(p.search(host) for p in compiled)
        for host in ("203.0.113.10", "2130706433", "0177.0.0.1", "[::1]", "::1", "2001:db8::1", "[fd00::1]", "::ffff:192.0.2.1"):
            self.assertTrue(literal(host), host)
        for host in ("staging.example.test", "bad.cafe", "face.example.test", "a1.b2.example.test", "ab.cd"):
            self.assertFalse(literal(host), host)

    def test_hosts_are_validated_before_they_reach_the_config(self):            # config injection
        for bad in ("a b", "x\nhttp_access allow all", "*.example.test", "", "a\tb.example.test", "x.example.test\n",
                    "staging.example.test; deny", "Staging.Example.Test", ".example.test", "example.test.", "a..example.test",
                    "-a.example.test", "a-.example.test", "a_b.example.test", "localhost", "a" * 64 + ".example.test",
                    ("a." * 130) + "test", "stagïng.example.test", "staging.example.test:443", "http://staging.example.test",
                    "staging.example.test/path", "user@staging.example.test"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                egress.Allowed(bad, 443)
        for bad in (None, 7, b"staging.example.test", ["staging.example.test"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                egress.Allowed(bad, 443)

    def test_ports_are_validated(self):
        for bad in (0, -1, 65536, 99999, True, False, "443", 443.0, None, "443; allow all"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                egress.Allowed("staging.example.test", bad)
        self.assertEqual(egress.Allowed("staging.example.test", 1).port, 1)
        self.assertEqual(egress.Allowed("staging.example.test", 65535).port, 65535)

    def test_good_names_pass(self):
        for good in ("staging.example.test", "api-1.staging.example.test", "a.b", "xn--bcher-kva.example.test", "s1.example.test",
                     "a" * 63 + ".example.test"):
            self.assertEqual(egress.Allowed(good, 443).host, good)

    def test_the_config_never_carries_a_value_that_was_not_validated(self):
        with self.assertRaises(ValueError):
            egress.squid_conf(["staging.example.test"])                 # a bare string is not an Allowed
        with self.assertRaises(ValueError):
            egress.squid_conf([A()] * 1 + [object()])
        many = [egress.Allowed("h%d.example.test" % i, 443) for i in range(egress.MAX_ALLOWED + 1)]
        with self.assertRaises(ValueError):
            egress.squid_conf(many)
        egress.squid_conf(many[:-1])

    def test_an_allowed_pair_cannot_be_forged_by_assigning_after_the_fact(self):
        pair = A()
        with self.assertRaises(Exception):
            pair.host = "x\nhttp_access allow all"                      # frozen


class Start(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"README.md": "demo\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        (self.root / ".deep-qa/runs" / RUN2).mkdir(parents=True)
        self.engine = Engine()
        patcher = mock.patch.object(egress, "RUNNER", self.engine)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch.object(egress, "_sleep", lambda seconds: None)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def start(self, allowed=None, **kw):
        return egress.start(self.root, RUN, allowed if allowed is not None else [A()], lock=LOCK, **kw)

    def conf_path(self, run=RUN):
        return self.root / ".deep-qa/runs" / run / "egress/squid.conf"

    def test_the_result_names_the_network_the_proxy_url_and_the_container(self):
        got = self.start()
        self.assertEqual(got.network, NET_IN)
        self.assertEqual(got.proxy_url, "http://%s:3128" % PROXY)
        self.assertEqual(got.container, PROXY)
        self.assertEqual(egress.PORT, 3128)

    def test_start_creates_two_networks_and_one_proxy(self):                    # fake RUNNER
        self.start()
        calls = self.engine.calls
        self.assertIn(["docker", "network", "create", "--internal"], prefixes(calls))
        creates = [c for c in calls if c[:3] == ["docker", "network", "create"]]
        self.assertEqual(sorted(c[-1] for c in creates), sorted([NET_IN, NET_OUT]))
        self.assertTrue(any("qa-%s-egress" % RUN in " ".join(c) for c in calls))
        proxies = [c for c in calls if c[:2] == ["docker", "run"] and "-d" in c]
        self.assertEqual(len(proxies), 1)
        self.assertEqual([c for c in calls if c[:3] == ["docker", "network", "connect"]],
                         [["docker", "network", "connect", NET_IN, PROXY]])

    def test_the_internal_network_drops_the_gateway_and_the_outer_one_is_ordinary(self):
        self.start()
        inner = self.engine.networks[NET_IN]
        outer = self.engine.networks[NET_OUT]
        self.assertTrue(inner["internal"])
        self.assertEqual(inner["options"], provision.GATEWAY_ISOLATION)
        self.assertFalse(outer["internal"])
        self.assertEqual(outer["options"], {})
        for net in (inner, outer):
            self.assertEqual(net["labels"], {LABEL: RUN})

    def test_the_proxy_runs_hardened_on_the_outer_network_and_publishes_no_port(self):
        self.start()
        argv = [c for c in self.engine.calls if c[:2] == ["docker", "run"] and "-d" in c][0]
        text = " ".join(argv)
        for part in ("--network " + NET_OUT, "--name " + PROXY, "--read-only", "--cap-drop ALL",
                     "--security-opt no-new-privileges", "--label %s=%s" % (LABEL, RUN), "--pull never", "--pids-limit 512",
                     "--entrypoint " + egress.SQUID_BIN, "--user 584792:584792", "-e DO_NOT_TRACK=1"):
            self.assertIn(part, text)
        self.assertNotIn(" -p ", text)
        self.assertNotIn("--publish", text)
        self.assertNotIn("--network bridge", text)
        self.assertNotIn("--network host", text)
        self.assertTrue(text.endswith("-N -f " + egress.CONF_DST), text)
        self.assertIn(provision.image_ref("squid", LOCK), argv)
        self.assertRegex(provision.image_ref("squid", LOCK), r"^ubuntu/squid@sha256:[0-9a-f]{64}$")
        mount = [argv[i + 1] for i, w in enumerate(argv) if w == "-v"]
        self.assertEqual(len(mount), 1)
        self.assertTrue(mount[0].endswith(":" + egress.CONF_DST + ":ro"), mount)
        self.assertEqual(mount[0].split(":", 1)[0], str(self.conf_path().resolve()))

    def test_the_config_is_written_in_a_private_folder_and_the_proxy_user_can_read_it(self):
        self.start([A("staging.example.test", 443), A("api.example.test", 8443)])
        path = self.conf_path()
        self.assertEqual(path.read_text(encoding="utf-8"), egress.squid_conf([A("staging.example.test", 443), A("api.example.test", 8443)]))
        self.assertEqual(stat.S_IMODE(os.stat(str(path.parent)).st_mode), 0o700)
        mode = stat.S_IMODE(os.stat(str(path)).st_mode)
        self.assertEqual(mode & 0o444, 0o444)                    # the proxy's own user (not the caller) reads it
        self.assertEqual(mode & 0o222, 0o200)                    # and only the owner writes it

    def test_the_config_is_checked_before_anything_is_created(self):
        self.start()
        calls = self.engine.calls
        parse = [i for i, c in enumerate(calls) if c[:2] == ["docker", "run"] and "parse" in c]
        first_create = [i for i, c in enumerate(calls) if c[:3] == ["docker", "network", "create"]][0]
        self.assertEqual(len(parse), 1)
        self.assertLess(parse[0], first_create)
        argv = calls[parse[0]]
        self.assertIn("--network none", " ".join(argv))
        self.assertIn("-d", [w for w in calls[[i for i, c in enumerate(calls) if "-d" in c and c[:2] == ["docker", "run"]][0]]])
        self.assertNotIn("-d", argv)
        self.assertIn("--label %s=%s" % (LABEL, RUN), " ".join(argv))

    def test_a_config_squid_does_not_accept_creates_nothing(self):
        self.engine.parse_ok = False
        with self.assertRaises(egress.EgressError) as caught:
            self.start()
        self.assertIn("Bungled", str(caught.exception))
        self.assertFalse(self.engine.networks)
        self.assertFalse(self.engine.containers)

    def test_a_missing_image_is_a_clear_error_and_creates_nothing(self):
        self.engine.image_ok = False
        with self.assertRaises(egress.EgressError) as caught:
            self.start()
        self.assertIn("provision.py install --tool squid", str(caught.exception))
        self.assertFalse(self.engine.networks)
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "run"]])

    def test_nothing_to_allow_starts_no_proxy(self):
        with self.assertRaises(egress.EgressError):
            self.start([])
        self.assertFalse(self.engine.calls)

    def test_a_bad_run_id_or_a_missing_run_is_refused(self):
        for run in ("../x", "20261209-101500-ABCD", "x", ""):
            with self.assertRaises(ValueError):
                egress.start(self.root, run, [A()], lock=LOCK)
        with self.assertRaises(egress.EgressError):
            egress.start(self.root, "20261209-101502-0000", [A()], lock=LOCK)
        self.assertFalse(self.engine.calls)

    def test_a_proxy_that_never_answers_is_removed_with_the_networks_this_call_made(self):
        self.engine.ready = False
        clock = iter(range(0, 1000, 5))
        with mock.patch.object(egress, "_monotonic", lambda: next(clock)):
            with self.assertRaises(egress.EgressError) as caught:
                self.start()
        self.assertIn("did not answer", str(caught.exception))
        self.assertFalse(self.engine.containers)
        self.assertFalse(self.engine.networks)

    def test_a_proxy_that_exits_is_reported_with_its_log(self):
        self.engine.running, self.engine.ready = False, False
        with self.assertRaises(egress.EgressError) as caught:
            self.start()
        self.assertIn("stopped before it answered", str(caught.exception))
        self.assertFalse(self.engine.containers)
        self.assertFalse(self.engine.networks)

    def test_a_failed_proxy_start_removes_what_this_call_created(self):
        original = self.engine.__call__

        def failing(argv, **kw):
            if argv[:3] == ["docker", "network", "connect"]:
                self.engine.calls.append(list(argv))
                return 1, "", "cannot connect"
            return original(argv, **kw)
        with mock.patch.object(egress, "RUNNER", failing):
            with self.assertRaises(egress.EgressError):
                self.start()
        self.assertFalse(self.engine.containers)
        self.assertFalse(self.engine.networks)

    def test_the_health_check_asks_squid_inside_the_container(self):
        self.start()
        checks = [c for c in self.engine.calls if c[:2] == ["docker", "exec"]]
        self.assertTrue(checks)
        self.assertEqual(checks[0][:3], ["docker", "exec", PROXY])
        self.assertIn("-k check", " ".join(checks[0]))

    def test_a_second_start_replaces_the_first_and_never_adds_to_it(self):
        self.start([A("staging.example.test", 443)])
        first = self.engine.containers[PROXY]["argv"]
        self.engine.calls.clear()
        again = self.start([A("api.example.test", 8443)])
        text = self.conf_path().read_text(encoding="utf-8")
        self.assertIn("api.example.test", text)
        self.assertNotIn("staging.example.test", text)            # never a union
        removed = [c for c in self.engine.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(removed, [["docker", "rm", "-f", PROXY]])
        order = self.engine.words()
        self.assertLess([i for i, w in enumerate(order) if w == "docker rm -f " + PROXY][0],
                        [i for i, w in enumerate(order) if w.startswith("docker run") and " -d " in w][0])
        self.assertFalse([c for c in self.engine.calls if c[:3] == ["docker", "network", "create"]])   # the networks are reused
        self.assertEqual(again.proxy_url, "http://%s:3128" % PROXY)
        self.assertEqual(len([n for n in self.engine.containers]), 1)
        self.assertIsNot(self.engine.containers[PROXY]["argv"], first)

    def test_a_second_start_never_touches_another_runs_proxy(self):
        other = "qa-%s-egress" % RUN2
        self.engine.containers[other] = {"labels": {LABEL: RUN2}, "argv": []}
        self.start()
        self.assertIn(other, self.engine.containers)
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "rm"] and other in c])

    def test_a_network_with_that_name_that_the_run_does_not_own_is_never_used_or_removed(self):
        self.engine.networks[NET_IN] = {"labels": {}, "internal": True, "options": dict(provision.GATEWAY_ISOLATION)}
        with self.assertRaises(egress.EgressError):
            self.start()
        self.assertIn(NET_IN, self.engine.networks)
        self.assertFalse([c for c in self.engine.calls if c[:3] == ["docker", "network", "rm"] and NET_IN in c])

    def test_a_leftover_internal_network_that_lost_its_isolation_is_refused(self):
        self.engine.networks[NET_IN] = {"labels": {LABEL: RUN}, "internal": True, "options": {}}
        with self.assertRaises(egress.EgressError):
            self.start()
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "run"] and "-d" in c])

    def test_a_proxy_container_of_another_run_under_this_name_is_refused(self):
        self.engine.containers[PROXY] = {"labels": {LABEL: RUN2}, "argv": []}
        with self.assertRaises(egress.EgressError):
            self.start()
        self.assertIn(PROXY, self.engine.containers)


class Stop(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"README.md": "demo\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)

    def started(self, engine=None):
        engine = engine or Engine()
        with mock.patch.object(egress, "RUNNER", engine), mock.patch.object(egress, "_sleep", lambda s: None):
            egress.start(self.root, RUN, [A()], lock=LOCK)
        return engine

    def test_stop_removes_the_proxy_and_both_networks_and_counts_them(self):
        engine = self.started()
        engine.calls.clear()
        self.assertEqual(egress.stop(self.root, RUN, runner=engine), 3)
        self.assertFalse(engine.containers)
        self.assertFalse(engine.networks)
        self.assertEqual([c for c in engine.calls if c[:2] == ["docker", "rm"]], [["docker", "rm", "-f", PROXY]])

    def test_stop_with_nothing_started_is_quiet_and_counts_zero(self):
        engine = Engine()
        self.assertEqual(egress.stop(self.root, RUN, runner=engine), 0)
        self.assertFalse([c for c in engine.calls if c[1] in ("rm", "network") and c[:3] != ["docker", "network", "inspect"]])

    def test_stop_leaves_every_object_that_does_not_carry_this_runs_label(self):
        engine = Engine(containers={PROXY: {"labels": {LABEL: RUN2}, "argv": []}},
                        networks={NET_IN: {"labels": {LABEL: RUN2}, "internal": True, "options": {}},
                                  NET_OUT: {"labels": {}, "internal": False, "options": {}}})
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(egress.stop(self.root, RUN, runner=engine), 0)
        self.assertIn(PROXY, engine.containers)
        self.assertEqual(sorted(engine.networks), sorted([NET_IN, NET_OUT]))

    def test_a_network_that_cannot_be_removed_is_reported_not_counted(self):
        engine = self.started()
        engine.rm_fail = (NET_IN,)
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(egress.stop(self.root, RUN, runner=engine), 2)
        self.assertIn(NET_IN, err.getvalue())
        self.assertIn(NET_IN, engine.networks)

    def test_stop_uses_the_module_runner_when_none_is_given(self):
        engine = self.started()
        with mock.patch.object(egress, "RUNNER", engine):
            self.assertEqual(egress.stop(self.root, RUN), 3)

    def test_down_removes_the_egress_objects(self):                             # Review Focus 5
        engine = self.started()
        probe = "qa-%s_probe" % RUN
        engine.networks[probe] = {"labels": {LABEL: RUN}, "internal": True, "options": {}}   # left by a killed `sandbox up`
        foreign = "qa-%s_egress_in" % RUN2
        engine.networks[foreign] = {"labels": {LABEL: RUN2}, "internal": True, "options": {}}
        engine.calls.clear()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", engine), mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(self.root), "down", "--run", RUN])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertNotIn(PROXY, engine.containers)
        self.assertNotIn(NET_IN, engine.networks)
        self.assertNotIn(NET_OUT, engine.networks)
        self.assertNotIn(probe, engine.networks)                                  # every network with the run label goes
        self.assertIn(foreign, engine.networks)                                   # another run's network stays
        removed = [c[3] for c in engine.calls if c[:3] == ["docker", "network", "rm"]]
        self.assertEqual(sorted(removed), sorted([NET_IN, NET_OUT, probe]))
        for words in engine.words():
            self.assertNotIn(RUN2, words)
            self.assertNotIn("prune", words)

    def test_down_removes_the_networks_even_when_compose_down_fails(self):
        engine = self.started()
        original = engine.__call__

        def compose_fails(argv, **kw):
            if argv[:2] == ["docker", "compose"] and "down" in argv:
                engine.calls.append(list(argv))
                return 1, "", "compose down failed"
            return original(argv, **kw)
        with mock.patch.object(sandbox, "RUNNER", compose_fails), mock.patch("sys.stdout", io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()):
            rc = sandbox.main(["--root", str(self.root), "down", "--run", RUN])
        self.assertEqual(rc, 4)
        self.assertFalse(engine.networks)

    def test_status_lists_the_egress_objects_of_a_run(self):
        engine = self.started()
        engine.networks["qa-%s_probe" % RUN] = {"labels": {LABEL: RUN}, "internal": True, "options": {}}
        out = io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", engine), mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            rc = sandbox.main(["--root", str(self.root), "status", "--json"])
        self.assertEqual(rc, 0)
        rows = json.loads(out.getvalue())
        names = {(r["project"], r.get("kind"), r["run"]) for r in rows}
        self.assertIn((PROXY, "tool", RUN), names)
        self.assertIn((NET_IN, "network", RUN), names)
        self.assertIn((NET_OUT, "network", RUN), names)
        self.assertIn(("qa-%s_probe" % RUN, "network", RUN), names)

    def test_status_calls_an_egress_network_of_an_ended_run_a_leftover(self):
        engine = self.started()
        (self.root / ".deep-qa/runs" / RUN / "plan.json").write_text(json.dumps({"ended_at": "2026-12-09T11:00:00Z"}))
        out = io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", engine), mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            sandbox.main(["--root", str(self.root), "status", "--json"])
        states = {r["project"]: r["state"] for r in json.loads(out.getvalue())}
        self.assertEqual(states[NET_IN], "leftover")
        self.assertEqual(states[PROXY], "leftover")


def staging_scope():
    text = (
        "version: 1\n"
        "project: demo\n"
        "capability_level: L0\n"
        "targets:\n"
        "  - id: staging\n"
        "    kind: host\n"
        "    match: staging.example.test\n"
        "    env: staging\n"
        "    classes: [observe, mutate, active-scan]\n"
        "  - id: api\n"
        "    kind: host\n"
        "    match: api.example.test\n"
        "    env: staging\n"
        "    classes: [observe]\n"
        "  - id: prod\n"
        "    kind: host\n"
        "    match: www.example.test\n"
        "    env: production\n"
        "    classes: [observe, active-scan]\n"
        "  - id: sandbox\n"
        "    kind: host\n"
        "    match: 192.0.2.10\n"
        "    env: local\n"
        "    classes: [observe, active-scan]\n"
        "third_party:\n"
        "  - https://cdn.example.test\n")
    return guard_scope.parse_scope(text, {})


class Judge:
    """What `qa_guard.Judge.decide` does for a staging scope: the scope decides; ownership is proven for `staging` only."""

    def __init__(self, scope, owned=("staging", "api")):
        self.scope, self.owned = scope, owned
        self.asked = []

    def decide(self, target, cls):
        self.asked.append((target, cls))
        return guard_scope.decide(self.scope, target, cls, ownership_ok=lambda t: t.id in self.owned,
                                  approval_ok=lambda t, c: False)


class AllowedFor(unittest.TestCase):
    def test_allowed_for_keeps_only_allowed_targets(self):
        scope = staging_scope()
        judge = Judge(scope)
        got = egress.allowed_for(scope, ["https://staging.example.test", "https://api.example.test",
                                         "https://www.example.test", "https://elsewhere.example.test",
                                         "https://cdn.example.test"], "active-scan", judge)
        # staging: allowed. api: the class `active-scan` is not in its classes. www: production needs approval (`ask`).
        # elsewhere: not in the scope. cdn: a third party is observe-only, so the guard denies it for an active scan.
        self.assertEqual(got, [egress.Allowed("staging.example.test", 443)])
        asked = [t for t, _ in judge.asked]
        self.assertIn("https://www.example.test", asked)           # the guard saw every target, not only the survivors

    def test_a_third_party_origin_the_guard_allows_for_observe_keeps_its_pair(self):          # ruling J2
        scope = staging_scope()
        judge = Judge(scope)
        got = egress.allowed_for(scope, ["https://cdn.example.test", "https://elsewhere.example.test"], "observe", judge)
        self.assertEqual(got, [egress.Allowed("cdn.example.test", 443)])                    # the guard's `third-party-observe` allow
        for cls in ("mutate", "active-scan", "exploit"):                                    # the guard denies it for anything else
            self.assertEqual(egress.allowed_for(scope, ["https://cdn.example.test"], cls, Judge(scope)), [], cls)

    def test_the_class_of_the_action_decides(self):
        scope = staging_scope()
        got = egress.allowed_for(scope, ["https://staging.example.test", "https://api.example.test"], "observe", Judge(scope))
        self.assertEqual(sorted(a.host for a in got), ["api.example.test", "staging.example.test"])
        self.assertEqual(egress.allowed_for(scope, ["https://staging.example.test"], "exploit", Judge(scope)), [])

    def test_a_target_the_guard_has_no_proof_for_is_not_allowed(self):
        scope = staging_scope()
        self.assertEqual(egress.allowed_for(scope, ["https://staging.example.test"], "active-scan", Judge(scope, owned=())), [])

    def test_ip_literals_never_become_an_allowed_pair(self):
        scope = staging_scope()
        judge = Judge(scope)
        got = egress.allowed_for(scope, ["http://192.0.2.10:8080", "https://[2001:db8::1]", "http://192.0.2.10"], "active-scan", judge)
        self.assertEqual(got, [])                                  # the guard allows the local sandbox address; the proxy never does

    def test_ports_follow_the_scheme_and_an_explicit_port_wins(self):
        scope = staging_scope()
        got = egress.allowed_for(scope, ["http://staging.example.test", "https://staging.example.test",
                                         "https://staging.example.test:8443/app?x=1", "http://staging.example.test:80"],
                                 "observe", Judge(scope))
        self.assertEqual([(a.host, a.port) for a in got],
                         [("staging.example.test", 80), ("staging.example.test", 443), ("staging.example.test", 8443)])

    def test_a_bare_host_without_a_port_and_other_target_kinds_are_skipped(self):
        scope = staging_scope()
        got = egress.allowed_for(scope, ["staging.example.test", "app:com.example.shop", "file:/etc/passwd", "", "x y",
                                         "https://staging.example.test"], "observe", Judge(scope))
        self.assertEqual(got, [egress.Allowed("staging.example.test", 443)])

    def test_the_host_is_the_one_the_guard_normalised(self):
        scope = staging_scope()
        got = egress.allowed_for(scope, ["https://STAGING.example.test./path"], "observe", Judge(scope))
        self.assertEqual(got, [egress.Allowed("staging.example.test", 443)])

    def test_without_a_scope_or_a_judge_nothing_is_allowed(self):
        self.assertEqual(egress.allowed_for(None, ["https://staging.example.test"], "observe", None), [])
        scope = staging_scope()
        self.assertEqual(egress.allowed_for(scope, ["https://staging.example.test"], "active-scan", None), [])

    def test_a_judge_that_raises_allows_nothing(self):
        class Broken:
            def decide(self, target, cls):
                raise RuntimeError("no scope")
        self.assertEqual(egress.allowed_for(staging_scope(), ["https://staging.example.test"], "observe", Broken()), [])

    def test_a_verdict_other_than_allow_is_not_allow(self):
        class Asking:
            def decide(self, target, cls):
                return guard_scope.Decision("ask", "approval-required", "staging", "staging")
        self.assertEqual(egress.allowed_for(staging_scope(), ["https://staging.example.test"], "observe", Asking()), [])


class Wiring(unittest.TestCase):
    def test_egress_has_no_command_line(self):
        import inspect
        self.assertFalse(hasattr(egress, "main"))
        self.assertFalse(hasattr(egress, "build_parser"))
        self.assertNotIn("__main__", inspect.getsource(egress))

    def test_the_lock_pins_squid_by_digest_and_runs_it_without_pebble_folders(self):
        entry = LOCK["tools"]["squid"]
        self.assertEqual(entry["source"], "docker")
        self.assertEqual(entry["image"], "ubuntu/squid")
        self.assertEqual(entry["version"], "7.2-26.04")
        self.assertEqual(entry["digest"], "sha256:51e524f1b8c72b5ce15c288ba0b1618771cee09dc1a317b0dd7d81dc4f441312")
        self.assertEqual(entry["license"], "GPL-2.0-or-later")
        self.assertIsNone(entry["class"])
        self.assertEqual(entry["user"], "584792:584792")

    def test_the_tag_is_not_read_as_squids_version(self):
        """The image tag `7.2-26.04` is the rock's, the binary inside reports Squid 7.7 (read from the proxy's own error page)."""
        entry = LOCK["tools"]["squid"]
        self.assertIn("7.7", entry["note"])
        self.assertIn("tag", entry["note"])
        readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
        row = [line for line in readme.splitlines() if line.startswith("| `squid` |")][0]
        self.assertIn("7.2-26.04", row)
        self.assertIn("Squid 7.7", row)
        reference = (PLUGIN / "skills/deep-qa/references/provisioning.md").read_text(encoding="utf-8")
        self.assertIn("Squid 7.7", [line for line in reference.splitlines() if line.startswith("| `squid` |")][0])

    def test_the_squid_image_is_installed_by_the_same_command_as_every_other(self):
        self.assertIn("squid", {e["name"] for e in provision.status(LOCK, {}, lambda argv, **kw: (1, "", ""))})


if __name__ == "__main__":
    unittest.main()
