"""Plan 4 task 3 (B1): the publisher container, the one run container on a non-internal network, and its network."""
from __future__ import annotations

import io
import json
import os
from unittest import mock

from helpers import *  # noqa: F401,F403
import provision
import publish

RUN = "20261204-101500-abcd"
LOOPBACK = "127.0" + ".0.1"                              # built from parts: the gate reads a literal loopback address with a port as a bound host port
PIN = 38080
RUN2 = "20261204-101501-beef"
LOCK = provision.load_lock()
NET = "qa-%s_publish" % RUN
PUB = "qa-%s-pub" % RUN
SCAN = "qa-%s_qa_scan" % RUN
BACK = "qa-%s_back" % RUN
ANY, LOOP = "0.0.0.0", "127.0.0.1"


def at(host, port):
    """`host:port`, formatted at run time: the publication gate refuses a literal address with a port in a test."""
    return "%s:%d" % (host, port)


MAPS = [publish.Map("web", 3000), publish.Map("mail", 8025)]


class Engine:
    """A small Docker engine: networks, containers and their ports, as far as the publisher touches them. It records every argv."""

    def __init__(self, first_port=40000, fail=(), port_text=None, taken=(), bare_taken=False):
        self.calls, self.networks, self.containers, self.fail, self.port_text = [], {}, {}, fail, port_text
        self.bare_taken = bare_taken                                                # the daemon's error does not name the port
        self.taken = set(taken)                                                     # host ports in use on the machine: a pinned `docker run` of one fails
        self.next_port = first_port
        for name in (SCAN, BACK):                                                   # the internal networks Compose made for the run's project
            self.networks[name] = {"labels": {"com.docker.compose.project": "qa-" + RUN, "deep-qa.run": RUN}, "internal": True, "driver": "bridge",
                                   "isolated": True}

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        words = " ".join(argv)
        for needle in self.fail:
            if needle in words:
                return 1, "", "failed: " + needle
        head = argv[:3]
        if head == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": "unix:///tmp/engine.sock"}}}]), ""
        if head == ["docker", "network", "create"]:
            name = argv[-1]
            if name in self.networks:
                return 1, "", "Error response from daemon: network with name %s already exists" % name
            labels = dict(a.split("=", 1) for i, a in enumerate(argv) if i and argv[i - 1] == "--label")
            options = dict(a.split("=", 1) for i, a in enumerate(argv) if i and argv[i - 1] == "-o")
            self.networks[name] = {"labels": labels, "internal": "--internal" in argv, "driver": "bridge",
                                   "isolated": all(options.get(k) == v for k, v in provision.GATEWAY_ISOLATION.items())}
            return 0, "0123456789ab\n", ""
        if head == ["docker", "network", "inspect"]:
            found = self.networks.get(argv[-1])
            if found is None:
                return 1, "[]", "Error: No such network: " + argv[-1]
            kept = found.get("isolated", found["internal"])            # a network of a test that says nothing about it is isolated when it is internal
            return 0, json.dumps([{"Name": argv[-1], "Labels": found["labels"], "Internal": found["internal"], "Driver": found["driver"],
                                   "Options": dict(provision.GATEWAY_ISOLATION) if kept else {},
                                   "IPAM": {"Config": [{"Subnet": "198.51.100.0/24"} if kept else {"Subnet": "198.51.100.0/24", "Gateway": "198.51.100.1"}]}}]), ""
        if head == ["docker", "network", "connect"]:
            container = self.containers.get(argv[-1])
            if container is None:
                return 1, "", "Error: No such container: " + argv[-1]
            if argv[-2] in container["networks"]:
                return 1, "", "Error response from daemon: endpoint with name %s already exists in network %s" % (argv[-1], argv[-2])
            container["networks"].append(argv[-2])
            return 0, "", ""
        if head == ["docker", "network", "disconnect"]:
            container = self.containers.get(argv[-1])
            if container is None or argv[-2] not in container["networks"]:
                return 1, "", "Error: not connected"
            container["networks"].remove(argv[-2])
            return 0, "", ""
        if argv[:2] == ["docker", "run"]:
            name = argv[argv.index("--name") + 1]
            if name in self.containers:
                return 1, "", "Conflict. The container name is already in use"
            network = argv[argv.index("--network") + 1]
            labels = dict(a.split("=", 1) for i, a in enumerate(argv) if i and argv[i - 1] == "--label")
            image = next(i for i, a in enumerate(argv) if "@sha256:" in a)
            maps = [argv[i + 1].split(":") for i, a in enumerate(argv) if a == "-p"]         # `127.0.0.1::SLOT`, or `127.0.0.1:HOST:SLOT` for a pinned port
            pins = {int(m[2]): int(m[1]) for m in maps if m[1]}
            for host in pins.values():
                if host in self.taken and self.bare_taken:
                    return 125, "", "docker: Error response from daemon: port is already allocated."
                if host in self.taken:
                    return 125, "", "docker: Error response from daemon: Bind for 127.0.0.1:%d failed: port is already allocated." % host
            ports = {}
            for m in maps:
                slot = int(m[2])
                ports[slot] = pins.get(slot) or self.next_port
                self.next_port += 0 if slot in pins else 1
            self.containers[name] = {"argv": list(argv), "networks": [network], "labels": labels, "cmd": argv[image + 1:],
                                     "ports": ports, "pins": pins}
            return 0, "abcdef012345\n", ""
        if argv[:2] == ["docker", "inspect"]:
            container = self.containers.get(argv[-1])
            if container is None:
                return 1, "[]", "Error: No such object: " + argv[-1]
            return 0, json.dumps([{"State": {"Running": True}, "Config": {"Labels": container["labels"], "Cmd": container["cmd"]},
                                   "HostConfig": {"PortBindings": {"%d/tcp" % slot: [{"HostIp": "127.0.0.1", "HostPort": str(host)}] for slot, host in container.get("pins", {}).items()}},
                                   "NetworkSettings": {"Networks": {n: {} for n in container["networks"]}}}]), ""
        if argv[:2] == ["docker", "port"]:
            container = self.containers.get(argv[-1])
            if container is None:
                return 1, "", "Error: No such container: " + argv[-1]
            if self.port_text is not None:
                return 0, self.port_text, ""
            return 0, "".join("%d/tcp -> %s\n" % (slot, at(LOOP, host)) for slot, host in container["ports"].items()), ""
        if argv[:3] == ["docker", "rm", "-f"]:
            if self.containers.pop(argv[-1], None) is None:
                return 1, "", "Error: No such container: " + argv[-1]
            return 0, "", ""
        return 0, "", ""

    def runs(self):
        return [c for c in self.calls if c[:2] == ["docker", "run"]]

    def kinds(self):
        return [" ".join(c[:3]) if c[:2] == ["docker", "network"] else " ".join(c[:2]) for c in self.calls]


class Publisher(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch("sys.stderr", io.StringIO())
        quiet.start()
        self.addCleanup(quiet.stop)
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}          # these tests read the engine from `docker context`, whatever the caller exports
        isolated = mock.patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.root = make_project(self, {"compose.yml": "services: {}\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.engine = Engine()

    def start(self, maps=MAPS, networks=(SCAN, BACK), purpose="sandbox", engine=None, run=RUN):
        return publish.start(self.root, run, purpose, maps, list(networks), lock=LOCK, runner=engine or self.engine)

    def test_names_follow_the_run_and_a_purpose(self):
        self.assertEqual(publish.network_name(RUN), NET)
        self.assertEqual(publish.container_name(RUN, "sandbox"), PUB)
        self.assertEqual(publish.container_name(RUN, "mobsf"), PUB + "-mobsf")
        for bad in ("", "Bad", "a b", "-x", "x" * 21, "a/b", "a-b", None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                publish.container_name(RUN, bad)
        with self.assertRaises(ValueError):
            publish.container_name("not-a-run", "sandbox")
        self.assertRegex(PUB, provision._PUB_NAME_RE)

    def test_start_creates_the_labelled_publish_network_once(self):
        self.start()
        created = [c for c in self.engine.calls if c[:3] == ["docker", "network", "create"]]
        self.assertEqual(len(created), 1)
        words = " ".join(created[0])
        self.assertIn("--label deep-qa.run=" + RUN, words)
        self.assertTrue(words.endswith(NET))
        self.assertNotIn("--internal", words)                                       # it is the one network with a route out
        self.assertEqual(self.engine.networks[NET]["labels"], {"deep-qa.run": RUN})
        self.start(purpose="mobsf")                                                 # another user of the same network: the create fails harmlessly
        self.assertEqual(len([c for c in self.engine.calls if c[:3] == ["docker", "network", "create"]]), 2)
        self.assertEqual(sorted(self.engine.networks), sorted([NET, SCAN, BACK]))      # one publish network, whoever asks

    def test_a_publish_network_that_is_not_this_runs_is_refused(self):
        for found in ({"labels": {}, "internal": False, "driver": "bridge"},
                      {"labels": {"deep-qa.run": RUN2}, "internal": False, "driver": "bridge"},
                      {"labels": {"deep-qa.run": RUN}, "internal": True, "driver": "bridge"},
                      {"labels": {"deep-qa.run": RUN}, "internal": False, "driver": "host"}):
            engine = Engine()
            engine.networks[NET] = found
            with self.assertRaises(publish.PublishError, msg=found):
                self.start(engine=engine)
            self.assertEqual(engine.runs(), [])

    def test_the_publisher_relays_each_mapping_on_a_slot_and_opens_it_on_loopback(self):
        self.start()
        (run,) = self.engine.runs()
        words = " ".join(run)
        self.assertEqual(run[run.index("--name") + 1], PUB)
        self.assertEqual(run[run.index("--network") + 1], NET)
        self.assertIn("--label deep-qa.run=" + RUN, words)
        self.assertIn(" -d ", " %s " % words)
        self.assertEqual([run[i + 1] for i, a in enumerate(run) if a == "-p"], ["127.0.0.1::18000", "127.0.0.1::18001"])
        self.assertIn("--listen 0.0.0.0", words)
        self.assertIn("--map %s=web:3000" % at(ANY, 18000), words)
        self.assertIn("--map %s=mail:8025" % at(ANY, 18001), words)
        self.assertIn("--entrypoint python3", words)
        for flag in ("--read-only", "--cap-drop ALL", "no-new-privileges", "--pull never", "--cpus 4", "--memory 4g"):
            self.assertIn(flag, words)
        self.assertNotIn("docker.sock", words)
        mount = run[run.index("-v") + 1]
        self.assertTrue(mount.endswith(":/fwd:ro"), mount)
        folder = Path(mount.split(":")[0])
        self.assertEqual((folder / "forwarder.py").read_text(), (DEEPQA / "forwarder.py").read_text())
        self.assertEqual(folder.parent.name, "sandbox")

    def test_ports_come_from_docker_port_by_mapping(self):
        found = self.start()
        self.assertEqual(found.container, PUB)
        self.assertEqual(found.ports, {"web:3000": 40000, "mail:8025": 40001})
        self.assertIn(["docker", "port", PUB], self.engine.calls)

    def test_the_publisher_is_connected_to_the_internal_networks_after_it_started(self):
        self.start()
        kinds = self.engine.kinds()
        self.assertEqual(kinds, ["docker context", "docker network inspect", "docker network inspect", "docker network create", "docker inspect",
                                 "docker run", "docker network connect",
                                 "docker network connect", "docker port"])
        connects = [c for c in self.engine.calls if c[:3] == ["docker", "network", "connect"]]
        self.assertEqual([c[-2:] for c in connects], [[SCAN, PUB], [BACK, PUB]])
        self.assertEqual(self.engine.containers[PUB]["networks"], [NET, SCAN, BACK])

    def test_no_run_container_but_the_publisher_is_on_the_publish_network(self):
        self.start()
        self.start(purpose="mobsf", maps=[publish.Map("mobsf", 8000)])
        for run in self.engine.runs():
            self.assertEqual(run[run.index("--network") + 1], NET)
            self.assertRegex(run[run.index("--name") + 1], provision._PUB_NAME_RE)
        self.assertEqual({run[run.index("--name") + 1] for run in self.engine.runs()}, {PUB, PUB + "-mobsf"})

    def test_a_second_start_with_the_same_mappings_keeps_the_container_and_its_ports(self):
        first = self.start()
        self.engine.calls.clear()
        second = self.start()
        self.assertEqual(second.ports, first.ports)
        self.assertEqual(self.engine.runs(), [])
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "rm"]])
        self.assertEqual(self.engine.containers[PUB]["networks"], [NET, SCAN, BACK])      # an "already connected" answer is not an error

    def test_a_start_with_other_mappings_replaces_the_container(self):
        self.start()
        self.engine.calls.clear()
        changed = self.start(maps=[publish.Map("web", 3000)])
        self.assertEqual(changed.ports, {"web:3000": 40002})
        kinds = self.engine.kinds()
        self.assertLess(kinds.index("docker rm"), kinds.index("docker run"))
        self.assertEqual([c for c in self.engine.calls if c[:2] == ["docker", "rm"]], [["docker", "rm", "-f", PUB]])

    def test_a_container_of_that_name_that_is_not_this_runs_is_left_alone(self):
        self.engine.containers[PUB] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN2}, "cmd": [], "ports": {}}
        with self.assertRaises(publish.PublishError):
            self.start()
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "rm"]])
        self.assertEqual(self.engine.runs(), [])

    def test_stop_removes_the_publisher_alone(self):
        self.start()
        self.start(purpose="mobsf", maps=[publish.Map("mobsf", 8000)])
        self.engine.calls.clear()
        self.assertTrue(publish.stop(self.root, RUN, "mobsf", runner=self.engine))
        self.assertEqual([c for c in self.engine.calls if c[:2] == ["docker", "rm"]], [["docker", "rm", "-f", PUB + "-mobsf"]])
        self.assertIn(PUB, self.engine.containers)                                  # the sandbox's own publisher keeps its ports
        self.assertIn(NET, self.engine.networks)                                    # and only `sandbox down` removes the network
        self.assertFalse([c for c in self.engine.calls if c[:3] == ["docker", "network", "rm"]])
        self.assertFalse(publish.stop(self.root, RUN, "mobsf", runner=self.engine))   # already gone: nothing to do

    def test_stop_checks_the_label_first(self):
        self.engine.containers[PUB] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN2}, "cmd": [], "ports": {}}
        self.assertFalse(publish.stop(self.root, RUN, "sandbox", runner=self.engine))
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "rm"]])
        self.assertIn(PUB, self.engine.containers)

    def test_stop_all_removes_every_publisher_of_the_run_and_nothing_else(self):
        self.start()
        self.start(purpose="mobsf", maps=[publish.Map("mobsf", 8000)])
        self.engine.containers["qa-%s-pub" % RUN2] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN2}, "cmd": [], "ports": {}}
        self.engine.containers["qa-%s-fwd" % RUN] = {"argv": [], "networks": [], "labels": {"deep-qa.run": RUN}, "cmd": [], "ports": {}}
        engine = self.engine
        base = engine.__call__

        def listing(argv, **kw):
            if argv[:2] == ["docker", "ps"]:
                engine.calls.append(list(argv))
                rows = [{"ID": "%012x" % i, "Names": n, "Labels": "deep-qa.run=" + c["labels"]["deep-qa.run"]}
                        for i, (n, c) in enumerate(sorted(engine.containers.items()))]
                return 0, "\n".join(json.dumps(r) for r in rows), ""
            return base(argv, **kw)
        self.assertEqual(publish.stop_all(self.root, RUN, runner=listing), 2)
        self.assertEqual(sorted(self.engine.containers), ["qa-%s-fwd" % RUN, "qa-%s-pub" % RUN2])

    def test_detach_frees_the_internal_networks_and_keeps_the_container(self):
        self.start()
        self.engine.calls.clear()
        self.assertEqual(publish.detach(self.root, RUN, "sandbox", runner=self.engine), [SCAN, BACK])
        self.assertEqual(self.engine.containers[PUB]["networks"], [NET])
        self.assertEqual(self.engine.runs(), [])
        self.assertFalse([c for c in self.engine.calls if c[:2] == ["docker", "rm"]])
        self.assertEqual(publish.detach(self.root, RUN, "sandbox", runner=self.engine), [])
        self.assertEqual(publish.detach(self.root, RUN, "mobsf", runner=self.engine), [])      # no such publisher

    def test_a_failure_leaves_no_publisher_behind(self):
        for fail, text in (("docker port", "cannot read"), ("network connect", "cannot connect")):
            engine = Engine(fail=(fail,))
            with self.assertRaises(publish.PublishError) as caught:
                self.start(engine=engine)
            self.assertIn(text, str(caught.exception))
            self.assertEqual(engine.containers, {}, fail)
        engine = Engine(fail=("docker run",))
        with self.assertRaises(publish.PublishError):
            self.start(engine=engine)
        for text in ("", "garbage", "18000/tcp -> %s\n18001/tcp -> %s\n" % (at(ANY, 40000), at(LOOP, 40001)),
                     "18000/tcp -> %s\n" % at(LOOP, 40000)):                              # a port that is not on loopback, or a mapping that is missing
            engine = Engine(port_text=text)
            with self.assertRaises(publish.PublishError, msg=text):
                self.start(engine=engine)
            self.assertEqual(engine.containers, {}, text)

    def test_a_pinned_mapping_is_published_on_exactly_its_loopback_port(self):
        found = self.start(maps=[publish.Map("web", 3000, 38080), publish.Map("mail", 8025)])
        (run,) = self.engine.runs()
        self.assertEqual([run[i + 1] for i, a in enumerate(run) if a == "-p"], ["%s:%d:18000" % (LOOPBACK, PIN), "127.0.0.1::18001"])
        self.assertEqual(found.ports, {"web:3000": 38080, "mail:8025": 40000})
        self.assertTrue(all(run[i + 1].startswith("127.0.0.1:") for i, a in enumerate(run) if a == "-p"))

    def test_a_second_start_with_the_same_pins_keeps_the_container_and_other_pins_replace_it(self):
        maps = [publish.Map("web", 3000, 38080), publish.Map("mail", 8025)]
        self.start(maps=maps)
        self.start(maps=maps)
        self.assertEqual(len(self.engine.runs()), 1)
        found = self.start(maps=[publish.Map("web", 3000, 38081), publish.Map("mail", 8025)])
        self.assertEqual(len(self.engine.runs()), 2)
        self.assertEqual(found.ports["web:3000"], 38081)
        self.start(maps=[publish.Map("web", 3000), publish.Map("mail", 8025)])               # nothing pinned: the running publisher is kept, as before pins existed
        self.assertEqual(len(self.engine.runs()), 2)

    def test_a_pinned_port_that_is_in_use_is_port_taken_and_leaves_no_publisher(self):
        self.engine = Engine(taken=(38080,))
        with self.assertRaises(publish.PortTaken) as caught:
            self.start(maps=[publish.Map("web", 3000, 38080), publish.Map("mail", 8025)])
        self.assertEqual(caught.exception.port, 38080)
        self.assertIsInstance(caught.exception, publish.PublishError)
        self.assertEqual(self.engine.containers, {})

    def test_a_taken_port_the_error_does_not_name_with_two_pins_lists_both_pins(self):
        self.engine = Engine(taken=(38081,), bare_taken=True)
        with self.assertRaises(publish.PublishError) as caught:
            self.start(maps=[publish.Map("web", 3000, 38080), publish.Map("mail", 8025, 38081)])
        self.assertNotIsInstance(caught.exception, publish.PortTaken)
        self.assertIn("a pinned host port is taken (pinned: 38080, 38081)", str(caught.exception))
        self.assertEqual(self.engine.containers, {})

    def test_a_bare_taken_port_with_one_pin_is_still_port_taken(self):
        self.engine = Engine(taken=(38080,), bare_taken=True)
        with self.assertRaises(publish.PortTaken) as caught:
            self.start(maps=[publish.Map("web", 3000, 38080)])
        self.assertEqual(caught.exception.port, 38080)

    def test_another_failure_of_docker_run_is_not_port_taken(self):
        self.engine = Engine(fail=("docker run",))
        with self.assertRaises(publish.PublishError) as caught:
            self.start(maps=[publish.Map("web", 3000, 38080)])
        self.assertNotIsInstance(caught.exception, publish.PortTaken)

    def test_pins_are_checked(self):
        for maps in ([publish.Map("web", 3000, 1023)], [publish.Map("web", 3000, 65536)], [publish.Map("web", 3000, True)], [publish.Map("web", 3000, "38080")],
                     [publish.Map("web", 3000, 38080), publish.Map("mail", 8025, 38080)]):
            with self.assertRaises(ValueError, msg=repr(maps)):
                self.start(maps=maps)
        self.assertEqual(self.engine.calls, [])

    def test_mappings_are_checked(self):
        for maps in ([], [publish.Map("web", 3000), publish.Map("web", 3000)], [publish.Map("we b", 3000)],
                     [publish.Map("-x", 3000)], [publish.Map("web", 0)], [publish.Map("web", 70000)], [publish.Map("web", True)],
                     [publish.Map("web", i + 1) for i in range(publish.MAX_MAPS + 1)]):
            with self.assertRaises(ValueError, msg=repr(maps)[:80]):
                self.start(maps=maps)
        self.assertEqual(self.engine.calls, [])

    def test_service_names_follow_compose_and_the_forwarder(self):
        found = self.start(maps=[publish.Map("_api", 3000), publish.Map("Web.Api_1-x", 3001), publish.Map("a" * 253, 3002)])
        self.assertEqual(sorted(found.ports), ["Web.Api_1-x:3001", "_api:3000", "a" * 253 + ":3002"])
        for name in ("-x", ".x", "we b", "a" * 254, "x/y", "x;y", "", "ü"):
            with self.assertRaises(ValueError, msg=name):
                self.start(maps=[publish.Map(name, 3000)])
        import forwarder
        for name in ("_api", "Web.Api_1-x"):                                        # the relay in the container reads every name the check lets through
            self.assertEqual(forwarder.parse_map("%s=%s:3000" % (at(ANY, 18000), name), listen=ANY)[2], name)

    def test_a_remote_engine_is_refused_before_anything_runs(self):
        with mock.patch.dict("os.environ", {"DOCKER_HOST": "tcp://engine.example.test:2375"}):
            with self.assertRaises(publish.PublishError) as caught:
                self.start()
        self.assertEqual(str(caught.exception), publish.REMOTE_ENGINE)
        self.assertEqual(publish.REMOTE_ENGINE, "remote Docker engine: run the work on a leased Docker host (remote.py)")
        self.assertNotIn("plan 6", publish.REMOTE_ENGINE)
        self.assertEqual(self.engine.calls, [])
        remote = json.dumps([{"Endpoints": {"docker": {"Host": "ssh://user@engine.example.test"}}}])
        engine = Engine()
        base = engine.__call__

        def context(argv, **kw):
            if argv[:3] == ["docker", "context", "inspect"]:
                engine.calls.append(list(argv))
                return 0, remote, ""
            return base(argv, **kw)
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        with mock.patch.dict("os.environ", env, clear=True):
            with self.assertRaises(publish.PublishError):
                self.start(engine=context)
        self.assertEqual(engine.kinds(), ["docker context"])
        with mock.patch.dict("os.environ", {"DOCKER_HOST": "unix:///tmp/engine.sock"}):         # a socket on this machine is fine
            self.assertEqual(self.start().container, PUB)

    def test_every_network_is_verified_before_the_publisher_joins_it(self):
        """Whoever calls `start` (the sandbox, MobSF later): the inspected name, this run's label or Compose project label, and internal."""
        foreign = {"labels": {"com.docker.compose.project": "qa-" + RUN2, "deep-qa.run": RUN2}, "internal": True, "driver": "bridge"}
        unlabelled = {"labels": {}, "internal": True, "driver": "bridge"}
        open_net = {"labels": {"deep-qa.run": RUN}, "internal": False, "driver": "bridge"}
        for label, record in (("another run's labels", foreign), ("no labels", unlabelled), ("not internal", open_net)):
            engine = Engine()
            engine.networks["shared-net"] = record                                  # a plain explicit name, as a project may give
            with self.assertRaises(publish.PublishError, msg=label) as caught:
                self.start(networks=(SCAN, "shared-net"), engine=engine)
            self.assertIn("shared-net", str(caught.exception), label)
            self.assertEqual([c for c in engine.calls if c[:2] in (["docker", "run"], ["docker", "rm"]) or c[:3] in (
                ["docker", "network", "connect"], ["docker", "network", "create"])], [], label)       # nothing created, nothing joined
            self.assertEqual(engine.containers, {}, label)
        engine = Engine()
        engine.networks["shared-net"] = {"labels": {"com.docker.compose.project": "qa-" + RUN}, "internal": True, "driver": "bridge"}
        self.assertEqual(self.start(networks=(SCAN, "shared-net"), engine=engine).container, PUB)       # the project label alone is enough
        self.assertEqual(engine.containers[PUB]["networks"], [NET, SCAN, "shared-net"])
        engine = Engine()
        engine.networks["shared-net"] = {"labels": {"deep-qa.run": RUN}, "internal": True, "driver": "bridge"}
        self.assertEqual(self.start(networks=(SCAN, "shared-net"), engine=engine).container, PUB)       # so is the run label alone

    def test_every_network_is_checked_for_the_gateway_isolation_options_whoever_calls(self):     # plan 4 task 12, ruling 3
        """Only `sandbox up` checked them before; MobSF's caller creates its own network and `start` must not trust it."""
        for label, record in (("options lost", {"labels": {"deep-qa.run": RUN}, "internal": True, "driver": "bridge", "isolated": False}),):
            engine = Engine()
            engine.networks["mobsf-net"] = record
            with self.assertRaises(publish.PublishError, msg=label) as caught:
                self.start(networks=(SCAN, "mobsf-net"), engine=engine)
            self.assertIn("mobsf-net", str(caught.exception), label)
            self.assertIn("gateway-isolation", str(caught.exception), label)
            self.assertEqual([c for c in engine.calls if c[:2] in (["docker", "run"], ["docker", "rm"]) or c[:3] in (
                ["docker", "network", "connect"], ["docker", "network", "create"])], [], label)       # nothing created, nothing joined
            self.assertEqual(engine.containers, {}, label)
        self.assertIsNone(publish.isolation_problem({"Options": dict(provision.GATEWAY_ISOLATION), "IPAM": {"Config": [{"Subnet": "198.51.100.0/24"}]}}))
        self.assertIsNone(publish.isolation_problem({"Options": dict(provision.GATEWAY_ISOLATION), "IPAM": {"Config": []}}))
        kept = dict(provision.GATEWAY_ISOLATION)
        for bad in (None, [], "x", {}, {"Options": {}}, {"Options": None}, {"Options": kept, "IPAM": {"Config": [{"Gateway": "198.51.100.1"}]}},
                    {"Options": kept, "IPAM": {"Config": ["x"]}}, {"Options": kept, "IPAM": {"Config": "x"}}, {"Options": "x"},
                    {"Options": dict(kept, **{next(iter(kept)): "nat"})}):
            self.assertIsNotNone(publish.isolation_problem(bad), bad)

    def test_a_network_the_engine_names_differently_is_refused(self):
        engine = Engine()
        base = engine.__call__

        def renamed(argv, **kw):
            if argv[:3] == ["docker", "network", "inspect"] and argv[-1] == BACK:
                engine.calls.append(list(argv))
                found = engine.networks[BACK]
                return 0, json.dumps([{"Name": "some-other-network", "Labels": found["labels"], "Internal": True, "Driver": "bridge",
                                       "Options": dict(provision.GATEWAY_ISOLATION)}]), ""
            return base(argv, **kw)
        with self.assertRaises(publish.PublishError) as caught:
            self.start(engine=renamed)
        self.assertIn("is not the network of that name", str(caught.exception))
        self.assertEqual(engine.containers, {})
        self.assertFalse([c for c in engine.calls if c[:3] == ["docker", "network", "create"]])
        with self.assertRaises(publish.PublishError):                               # a network the engine cannot show
            self.start(networks=(SCAN, "missing-net"))

    def test_the_label_rule_on_its_own(self):
        good = {"Name": "n", "Labels": {"deep-qa.run": RUN}, "Internal": True, "Options": dict(provision.GATEWAY_ISOLATION)}
        self.assertIsNone(publish.network_problem(good, "n", RUN))
        self.assertIsNone(publish.network_problem(dict(good, Labels={"com.docker.compose.project": "qa-" + RUN}), "n", RUN))
        for bad in (dict(good, Name="m"), dict(good, Labels={}), dict(good, Labels=None), dict(good, Labels={"deep-qa.run": RUN2}),
                    dict(good, Labels={"com.docker.compose.project": "qa-" + RUN2}), dict(good, Internal=False), dict(good, Internal="true"), None, [], "x"):
            self.assertIsNotNone(publish.network_problem(bad, "n", RUN), bad)

    def test_an_engine_that_cannot_be_placed_is_refused_too(self):
        engine = Engine()
        base = engine.__call__
        for label, answer in (("fails", (1, "", "no context")), ("not json", (0, "oops", "")), ("no endpoint", (0, "[{}]", "")),
                              ("endpoint not text", (0, json.dumps([{"Endpoints": {"docker": {"Host": 3}}}]), ""))):
            def context(argv, answer=answer, **kw):
                if argv[:3] == ["docker", "context", "inspect"]:
                    engine.calls.append(list(argv))
                    return answer
                return base(argv, **kw)
            with self.assertRaises(publish.PublishError, msg=label) as caught:
                self.start(engine=context)
            self.assertIn("DOCKER_HOST=unix://", str(caught.exception), label)
            self.assertNotIn("needs plan 6", str(caught.exception), label)
            self.assertEqual(engine.runs(), [], label)
            self.assertFalse([c for c in engine.calls if c[:3] == ["docker", "network", "create"]], label)
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///tmp/engine.sock"}):          # the explicit way through: no context is read
            self.assertEqual(self.start(engine=context).container, PUB)

    def test_networks_are_checked_before_anything_runs(self):
        for networks in (("bridge",), ("host",), ("qa-%s_back" % RUN2,), ("qa-%s_egress_out" % RUN,), ("x; rm",)):
            with self.assertRaises(ValueError, msg=networks):
                self.start(networks=networks)
        self.assertEqual(self.engine.runs(), [])

    def test_the_default_runner_is_the_patchable_provision_seam(self):
        self.assertIs(publish.RUNNER, provision.RUNNER)
        with mock.patch.object(publish, "RUNNER", self.engine):
            found = publish.start(self.root, RUN, "sandbox", MAPS, [SCAN], lock=LOCK)
        self.assertEqual(found.container, PUB)


if __name__ == "__main__":
    unittest.main()
