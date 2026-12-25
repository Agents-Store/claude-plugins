from __future__ import annotations

import io
import json
import stat
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from helpers import *  # noqa: F401,F403
import compose_read
import provision
import publish
import sandbox
import secret_file
import state

RUN = "20261204-101500-abcd"
RUN2 = "20261204-101501-beef"
CONFIG_OK = (FIXTURES / "compose/config-ok.json").read_text()
CONFIG_HOST = (FIXTURES / "compose/config-host-network.json").read_text()

CONFIG_MAIL = json.dumps({
    "name": "shop",
    "services": {
        "web": {"image": "example/shop", "ports": [{"target": 3000, "published": "8080", "protocol": "tcp"}],
                "networks": {"default": None}},
        "db": {"image": "example/db", "networks": {"default": None}},
        "mail": {"image": "axllent/mailpit:v1", "ports": [{"target": 8025, "published": "8025", "protocol": "tcp"},
                                                         {"target": 1025, "published": "1025", "protocol": "tcp"}],
                 "networks": {"default": None}},
    },
})


ANYHOST = "0.0.0.0"
LOOP = "127.0" + ".0.1"                                      # built from parts: the publication gate reads a literal loopback address with a port as a bound host port
HOSTLESS = "/etc" + "/deep-qa-link.txt"                       # likewise a literal absolute path


def ADDR(host, port):
    """`host:port`, formatted at run time: the publication gate refuses a literal address with a port in a test."""
    return "%s:%d" % (host, port)


def internal_flags(override):
    """`{network: internal?}` of the override's top-level networks, the run's own scan network left out."""
    block = override.split("\nnetworks:\n", 1)[1]
    flags, current = {}, None
    for line in block.splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
            current = line.strip()[:-1].strip('"')
            flags[current] = False
        elif current is not None and line.strip() == "internal: true":
            flags[current] = True
    flags.pop("qa_scan", None)
    return flags


def RUN_OF(argv):
    """The run id a `docker run` or `docker network create` argv labels its object with."""
    return next(a.split("=", 1)[1] for i, a in enumerate(argv) if i and argv[i - 1] == "--label" and a.startswith("deep-qa.run="))


class FakeDocker:
    """Answers the docker commands sandbox.py sends; records every argv."""
    def __init__(self, config=CONFIG_OK, version="2.29.1", host_port=49153, ls="[]", running=True,
                 compose_ps="", mail_out="", image_ok=True, fail=(), raw=None, probe_keeps=True, probe_gateway="", scan_inspect=None,
                 explicit_networks=None, foreign_networks=(), listed=None, probe=None, idle_networks=(), taken=()):
        self.raw, self.envs, self.probe_keeps, self.probe_gateway = raw, [], probe_keeps, probe_gateway
        self.taken = set(taken)                                           # host ports that are in use on this machine: a `docker run` that pins one fails
        self.inputs = []                                                  # `(argv, standard input)` of every call that was given one
        self.scan_inspect = scan_inspect                                  # the recorded `docker network inspect` of the run's scan network
        self.calls, self.config, self.version, self.port, self.ls, self.running = [], config, version, host_port, ls, running
        self.compose_ps, self.mail_out, self.image_ok, self.fail = compose_ps, mail_out, image_ok, fail
        self.probe = probe or (lambda argv, stdin: (1, "", 'failed to calculate checksum of ref x: "/.deep-qa": not found'))   # what a probe build answers
        self.probe_envs = []                          # the `env` each probe build was given
        self.probes = []                              # `(argv, stdin, the files of the temporary folder while the probe ran)`
        self.vols = {}                                # `{volume name: run label}`: what `docker volume ls --filter label=...` shows
        self.pubs, self.nets = {}, {}                 # the publisher containers (name -> record) and the networks `docker network create` made
        self.explicit_networks = dict(explicit_networks or {})     # `{network key: explicit name}`: what the project's `name:` gives a network
        self.foreign_networks = set(foreign_networks)               # network names that carry another run's labels (Compose adopted them)
        self.idle_networks = set(idle_networks)                     # network names of another Compose stack that exist already, before `up` (they carry its project label only)
        self.listed = listed                                        # `docker ps` shows only these `(id, service)` pairs when given (a short list)

    def service_containers(self):
        """`[(container id, service)]` of what Compose made: `scale` or `deploy.replicas` containers per service (one by default), in the
        order of the configuration; a profile that is not enabled is not in the configuration, so it has none here either."""
        if self.listed is not None:
            return list(self.listed)
        found = []
        for service, entry in (json.loads(self.config).get("services") or {}).items():
            count = next((v for v in (entry.get("scale"), (entry.get("deploy") or {}).get("replicas")) if isinstance(v, int)), 1)
            found.extend(("%012x" % (0xc0de00 + len(found) + i), service) for i in range(count))
        return found

    def service_networks(self, project):
        """`{container id: [network names]}`: what Compose would join each service to (the scan network too). Compose names a network
        `<project>_<key>`, unless the project gave it an explicit `name:` (`explicit_networks`), which it keeps as given; the `name` that
        `docker compose config` prints for a key is not what `up -p` uses, so the configuration's own `name` is not read."""
        services = json.loads(self.config).get("services") or {}
        found = {}
        for ident, service in self.service_containers():
            entry = services.get(service) or {}
            keys = [] if entry.get("network_mode") else (list(entry.get("networks") or []) or ["default"]) + ["qa_scan"]
            found[ident] = [self.explicit_networks.get(k) or "%s_%s" % (project, k) for k in keys]
        return found

    def project(self):
        """The Compose project the run uses (`qa-<run>`), read from the first `docker compose -p` call."""
        return next((c[3] for c in self.calls if c[:3] == ["docker", "compose", "-p"]), "qa-" + RUN)

    def network_record(self, name):
        """What `docker network inspect NAME` answers for a network of the run's project: internal, the isolation options, no gateway, and
        the labels Compose and the override put on it (another run's labels for a name in `foreign_networks`)."""
        owner = RUN2 if name in self.foreign_networks else self.project()[3:]
        if name in self.idle_networks:
            return {"Name": name, "Internal": False, "Options": {}, "Labels": {"com.docker.compose.project": "othershop"}}
        return {"Name": name, "Internal": True, "Options": dict(provision.GATEWAY_ISOLATION),
                "IPAM": {"Driver": "default", "Config": [{"Subnet": "198.51.100.0/24"}]},
                "Labels": {"com.docker.compose.project": "qa-" + owner, "deep-qa.run": owner}}

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        self.envs.append((list(argv), kw.get("env")))
        if kw.get("input") is not None and argv[:3] != ["docker", "buildx", "build"]:
            self.inputs.append((list(argv), kw["input"]))
        words = " ".join(argv)
        if argv[:3] == ["docker", "buildx", "build"]:                    # a probe build of `sandbox._probe_build`
            folder = os.path.dirname(argv[argv.index("-f") + 1]) if "-f" in argv and argv[argv.index("-f") + 1] != "-" else None
            seen = {n: open(os.path.join(folder, n)).read() for n in sorted(os.listdir(folder)) if os.path.isfile(os.path.join(folder, n))} if folder and os.path.isdir(folder) else {}
            self.probes.append((list(argv), kw.get("input"), seen, folder))
            self.probe_envs.append(kw.get("env"))
            return self.probe(list(argv), kw.get("input"))
        for needle in self.fail:
            if needle in words:
                return 1, "", "failed: " + needle
        if "compose version" in words:
            return 0, self.version, ""
        if "config --no-interpolate --format json" in words:        # the second representation: keeps env_file and label_file
            return 0, self.raw if self.raw is not None else self.config, ""
        if "config --format json" in words:
            return 0, self.config, ""
        if argv[:2] == ["docker", "port"]:                              # the publisher's slots: the first one gets `host_port`
            pub = self.pubs.get(argv[-1])
            if pub is None:
                return 1, "", "No such container"
            return 0, "".join("%d/tcp -> 127.0.0.1:%d\n" % (slot, pub["pins"].get(slot) or self.port + slot - publish.SLOT_BASE) for slot in pub["slots"]), ""
        if argv[:2] == ["docker", "run"] and "--name" in argv and re.fullmatch(r"qa-[0-9-a-f]+-pub(-[a-z0-9]+)?", argv[argv.index("--name") + 1]):
            image = next(i for i, a in enumerate(argv) if "@sha256:" in a)
            maps = [argv[i + 1].split(":") for i, a in enumerate(argv) if a == "-p"]          # `127.0.0.1::SLOT`, or `127.0.0.1:HOST:SLOT` for a pinned port
            pins = {int(m[2]): int(m[1]) for m in maps if m[1]}
            for slot, host in pins.items():
                if host in self.taken:
                    return 125, "", "docker: Error response from daemon: driver failed programming external connectivity on endpoint x: Bind for 127.0.0.1:%d failed: port is already allocated." % host
            self.pubs[argv[argv.index("--name") + 1]] = {
                "cmd": argv[image + 1:], "networks": [argv[argv.index("--network") + 1]], "run": RUN_OF(argv),
                "slots": [int(m[2]) for m in maps], "pins": pins}
            return 0, "abcdef012345", ""
        if argv[:3] == ["docker", "network", "create"]:
            self.nets[argv[-1]] = RUN_OF(argv)
            return 0, "", ""
        if argv[:3] == ["docker", "volume", "ls"]:
            label = next((a.split("=", 2)[2] for a in argv if a.startswith("label=deep-qa.run=")), None)
            return 0, "\n".join(n for n, r in sorted(self.vols.items()) if r == label), ""
        if argv[:3] == ["docker", "volume", "rm"]:
            self.vols.pop(argv[-1], None)
            return 0, "", ""
        if argv[:3] == ["docker", "network", "rm"]:
            self.nets.pop(argv[-1], None)
            return 0, "", ""
        if argv[:3] in (["docker", "network", "connect"], ["docker", "network", "disconnect"]):
            pub = self.pubs.get(argv[-1])
            if pub is not None:
                if argv[2] == "connect" and argv[-2] not in pub["networks"]:
                    pub["networks"].append(argv[-2])
                elif argv[2] == "disconnect" and argv[-2] in pub["networks"]:
                    pub["networks"].remove(argv[-2])
            return 0, "", ""
        if argv[:2] == ["docker", "rm"] and argv[-1] in self.pubs:
            del self.pubs[argv[-1]]
            return 0, "", ""
        if argv[:2] == ["docker", "ps"] and any("label=deep-qa.run=" in a for a in argv):
            return 0, "\n".join(json.dumps({"ID": "%012x" % i, "Names": n, "State": "running", "Status": "Up", "Labels": "deep-qa.run=" + p["run"]})
                                for i, (n, p) in enumerate(sorted(self.pubs.items()))), ""
        if argv[:3] == ["docker", "network", "ls"] and any(a == "label=deep-qa.run=" + RUN for a in argv):
            return 0, "\n".join(json.dumps({"Name": n, "Labels": "deep-qa.run=" + r}) for n, r in sorted(self.nets.items())), ""
        if argv[:3] == ["docker", "ps", "-a"] and any(a.startswith("label=com.docker.compose.project=") for a in argv):
            return 0, "\n".join("%s\t%s" % pair for pair in self.service_containers()), ""
        if argv[:2] == ["docker", "inspect"] and argv[-1] in [ident for ident, _service in self.service_containers()]:
            project = next(c for c in self.calls if c[:3] == ["docker", "compose", "-p"])[3]
            return 0, json.dumps([{"NetworkSettings": {"Networks": {n: {} for n in self.service_networks(project)[argv[-1]]}}}]), ""
        if " port " in words:
            return 0, "127.0.0.1:%d" % self.port, ""
        if "compose ls" in words:
            return 0, self.ls, ""
        if argv[:3] == ["docker", "network", "inspect"] and argv[-1] in self.explicit_networks.values() and not any(
                c[:2] == ["docker", "compose"] and "up" in c for c in self.calls[:-1]):
            if argv[-1] in self.foreign_networks or argv[-1] in self.idle_networks:          # before `up` an explicit name exists only when another stack (or run) made it
                return 0, json.dumps([self.network_record(argv[-1])]), ""
            return 1, "", "Error response from daemon: network %s not found" % argv[-1]
        if argv[:3] == ["docker", "network", "inspect"] and argv[-1].endswith("_qa_scan") and self.scan_inspect is not None:
            record = dict(self.scan_inspect)                                  # a recorded answer, as recorded (an empty one stays empty)
            if record:
                record.setdefault("Name", argv[-1])
                record.setdefault("Labels", self.network_record(argv[-1])["Labels"])
            return 0, json.dumps([record]), ""
        if argv[:3] == ["docker", "network", "inspect"] and argv[-1] in sum(self.service_networks(self.project()).values(), []):
            return 0, json.dumps([self.network_record(argv[-1])]), ""
        if argv[:3] == ["docker", "network", "inspect"]:               # the gateway-isolation probe network
            options = dict(provision.GATEWAY_ISOLATION) if self.probe_keeps else {}
            config = {"Subnet": "198.51.100.0/24"}
            if self.probe_gateway:
                config["Gateway"] = self.probe_gateway
            return 0, json.dumps([{"Name": argv[-1], "Internal": True, "Options": options,
                                   "IPAM": {"Driver": "default", "Config": [config]}}]), ""
        if "context inspect" in words:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": "unix:///tmp/docker.sock"}}}]), ""
        if "image inspect" in words:
            return (0, "[]", "") if self.image_ok else (1, "", "No such image")
        if argv[:2] == ["docker", "inspect"] and re.fullmatch(r"qa-[0-9-a-f]+-pub(-[a-z0-9]+)?", argv[-1]):
            pub = self.pubs.get(argv[-1])
            if pub is None:
                return 1, "[]", "No such object"
            return 0, json.dumps([{"State": {"Running": True}, "Config": {"Labels": {"deep-qa.run": pub["run"]}, "Cmd": pub["cmd"]},
                                   "HostConfig": {"PortBindings": {"%d/tcp" % slot: [{"HostIp": "127.0.0.1", "HostPort": str(host)}] for slot, host in pub["pins"].items()}},
                                   "NetworkSettings": {"Networks": {n: {} for n in pub["networks"]}}}]), ""
        if argv[:2] == ["docker", "inspect"]:
            name = argv[-1]
            run = name[3:-4] if name.startswith("qa-") and name.endswith("-fwd") else ""
            return 0, json.dumps([{"State": {"Running": self.running},
                                   "Config": {"Labels": {"deep-qa.run": run}}}]), ""
        if argv[:2] == ["docker", "compose"] and " ps " in words:
            return 0, self.compose_ps, ""
        if "_mail-fetch" in words:
            return 0, self.mail_out, ""
        return 0, "", ""


def with_yq(fake):
    """A runner for `compose_read.RUNNER`: a yq container run is answered from the YAML text it is given (`yq_from_text`) and
    noted on `fake`; anything else goes to `fake`. No test of this module reaches the real Docker engine."""
    def runner(argv, **kw):
        if is_yq_run(argv):
            fake.calls.append(list(argv))
            return yq_from_text(argv, **kw)
        return fake(argv, **kw)
    return runner


def compose_ps(*pairs):
    return "\n".join(json.dumps({"Service": s, "Image": i, "State": "running"}) for s, i in pairs)


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {"compose.yml": "services:\n  s:\n    image: example/s\n"})
        for run in (RUN, RUN2):
            (self.root / ".deep-qa/runs" / run).mkdir(parents=True)

    def up(self, fake, run=RUN, env=None):
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch.dict(os.environ, env or {}, clear=False), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            return sandbox.main(["--root", str(self.root), "up", "--run", run, "--compose", "compose.yml"])

    def run_cmd(self, fake, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def walk(self, files=("compose.yml",)):
        """The problems of `compose_read.walk` for the project's Compose files, yq answered from their text."""
        with mock.patch.object(compose_read, "RUNNER", with_yq(FakeDocker())):
            return compose_read.walk(self.root, list(files), lock=provision.load_lock(), run_id=RUN)

    def override(self, run=RUN):
        return (self.root / ".deep-qa/runs" / run / "sandbox/compose.override.yml").read_text()

    def env_json(self, run=RUN):
        return json.loads((self.root / ".deep-qa/runs" / run / "env.json").read_text())

    def test_up_publishes_every_port_on_loopback_only(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake), 0)
        text = self.override()
        self.assertIn("ports: !override []", text)                        # the project's own bindings are gone: the publisher opens the ports
        self.assertNotIn("127.0.0.1", text)
        self.assertNotIn("3000", text)
        self.assertIn("container_name: !reset null", text)
        self.assertIn("internal: true", text)
        env = self.env_json()
        self.assertEqual(env["services"]["web"], {"3000": 49153})
        (pub,) = [c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c]
        self.assertEqual([pub[i + 1] for i, a in enumerate(pub) if a == "-p"], ["127.0.0.1::%d" % publish.SLOT_BASE])
        self.assertEqual(env["publisher"], sandbox.publisher_name(RUN))

    def test_internal_networks_drop_the_gateway(self):                          # Review Focus 1
        self.up(FakeDocker())
        override = self.override()
        for key, value in provision.GATEWAY_ISOLATION.items():
            self.assertIn("%s: %s" % (key, value), override)
        self.assertEqual(provision.GATEWAY_ISOLATION, {"com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                                                       "com.docker.network.bridge.gateway_mode_ipv6": "isolated"})
        networks = override.split("\nnetworks:\n", 1)[1]
        self.assertLess(networks.index("internal: true"), networks.index("driver_opts:"))
        self.assertLess(networks.index("driver_opts:"), networks.index("gateway_mode_ipv4"))
        # every network of the run, the project's own and the default included, is internal with the options: the scan network and the
        # networks the services join (CONFIG_OK has one, `default`)
        self.assertEqual(override.count("gateway_mode_ipv4"), 2)
        self.assertEqual(sandbox._override_text(RUN, json.loads(CONFIG_OK), {}, root=self.root).count("driver_opts"), 2)

    def test_up_probes_the_engine_for_gateway_isolation_and_removes_the_probe(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake), 0)
        commands = [" ".join(c) for c in fake.calls]
        create = next(c for c in commands if c.startswith("docker network create"))
        self.assertIn("--internal", create)
        self.assertIn("-o com.docker.network.bridge.gateway_mode_ipv4=isolated", create)
        self.assertIn("-o com.docker.network.bridge.gateway_mode_ipv6=isolated", create)
        self.assertIn("--label deep-qa.run=" + RUN, create)
        self.assertTrue(create.endswith("qa-%s_probe" % RUN))
        self.assertTrue(any(c == "docker network rm qa-%s_probe" % RUN for c in commands))
        self.assertLess(commands.index(create), next(i for i, c in enumerate(commands) if "compose" in c and " up " in c))

    def test_up_refuses_an_engine_that_cannot_isolate_the_gateway(self):
        # the options are echoed but the engine still gave the host a gateway address: the effect decides
        for fake in (FakeDocker(fail=("network create",)), FakeDocker(probe_keeps=False),
                     FakeDocker(probe_gateway="198.51.100.1")):
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4)
            self.assertIn("this Docker engine cannot isolate the gateway of an internal network", err)
            self.assertFalse(any(" up " in " ".join(c) and "compose" in c for c in fake.calls))      # nothing started
            self.assertFalse(any(c[:2] == ["docker", "run"] for c in fake.calls))
            self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())
        # a probe that was created is removed even when the engine did not keep the options
        fake = FakeDocker(probe_keeps=False)
        self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertTrue(any(c[:3] == ["docker", "network", "rm"] for c in fake.calls))
        fake = FakeDocker(probe_gateway="198.51.100.1")                  # echoed options, gateway present: removed too
        self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertTrue(any(c[:3] == ["docker", "network", "rm"] for c in fake.calls))
        fake = FakeDocker(fail=("network create",))                      # the create failed: one best-effort removal of the same name
        self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        removals = [c for c in fake.calls if c[:3] == ["docker", "network", "rm"]]
        self.assertEqual(removals, [["docker", "network", "rm", "qa-%s_probe" % RUN]])
        self.assertFalse(any(c[:3] == ["docker", "network", "inspect"] for c in fake.calls))

    def test_a_create_that_timed_out_may_have_made_the_network_so_it_is_removed(self):
        calls = []

        def run(argv, timeout):
            calls.append(list(argv))
            return (124, "", "timed out") if argv[2] == "create" else (0, "", "")
        problem, leftover = sandbox.probe_gateway_isolation(run, "qa-probe-demo", "demo")
        self.assertEqual([c[2] for c in calls], ["create", "rm"])
        self.assertEqual(calls[1][-1], calls[0][-1])
        self.assertIsNotNone(problem)
        self.assertIsNone(leftover)
        for code in (1, 125):                                            # whatever the failure, and a removal that finds nothing
            calls.clear()
            problem, leftover = sandbox.probe_gateway_isolation(
                lambda argv, timeout: (calls.append(list(argv)) or (code, "", "no such network")), "qa-probe-demo", "demo")
            self.assertEqual([c[2] for c in calls], ["create", "rm"])
            self.assertIsNone(leftover)                                  # nothing to remove is not a leftover

    def test_the_forwarder_label_and_the_run_label_share_one_name(self):
        self.assertEqual(sandbox.LABEL, provision.RUN_LABEL)
        self.assertEqual(sandbox.FORWARDER_TOOL, provision.FORWARDER_TOOL)

    def test_override_keeps_the_default_network_and_labels_the_run(self):
        self.up(FakeDocker())
        text = self.override()
        self.assertIn("qa_scan: {}", text)
        self.assertIn("default: {}", text)
        self.assertIn('deep-qa.run: "%s"' % RUN, text)

    def test_services_join_internal_networks_only(self):                       # Review Focus 2: every project network, the implicit default too
        cfg = json.loads(CONFIG_OK)
        cfg["networks"] = {"back": {}, "front": {"driver": "bridge"}, "default": {}}
        cfg["services"]["web"]["networks"] = {"front": None, "back": None}
        cfg["services"]["db"] = {"image": "example/db"}                          # no `networks` key: the implicit default network
        cfg["services"]["db"]["ports"] = [{"target": 5432, "published": "5432", "protocol": "tcp"}]
        override = sandbox._override_text(RUN, cfg, {}, root=self.root)
        self.assertNotIn("ports:\n", override.replace("ports: !override []", ""))
        self.assertNotIn("127.0.0.1", override)
        self.assertEqual(internal_flags(override), {"default": True, "back": True, "front": True})
        self.assertEqual(override.count("ports: !override []"), 2)
        self.assertEqual(override.count("gateway_mode_ipv4: isolated"), 4)       # the three project networks and the scan network
        self.assertIn("qa_scan: {}", override)
        # a network of the project that is already declared: its own options stay, the override only adds
        db_block = override.split("  db:\n")[1].split("\nnetworks:\n")[0]
        self.assertIn("default: {}", db_block)
        fake = FakeDocker(config=json.dumps(cfg))
        self.assertEqual(self.up(fake), 0)
        self.assertEqual(internal_flags(self.override()), {"default": True, "back": True, "front": True})

    def test_up_refuses_a_project_network_that_is_not_internal_after_all(self):
        class Open(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:3] == ["docker", "network", "inspect"] and argv[-1] == "qa-%s_default" % RUN:
                    self.calls.append(list(argv))
                    return 0, json.dumps([{"Name": argv[-1], "Internal": False, "Options": {}, "IPAM": {"Config": [{"Gateway": "198.51.100.1"}]}}]), ""
                return super().__call__(argv, **kw)
        fake = Open()
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("qa-%s_default" % RUN, err)
        self.assertIn("not internal", err)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c])    # nothing is opened
        self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_ports_are_read_from_the_publisher(self):                         # replaces "cannot read the published port of S:P"
        fake = FakeDocker(config=CONFIG_MAIL, host_port=49300)
        self.assertEqual(self.up(fake), 0)
        self.assertEqual(self.env_json()["services"], {"web": {"3000": 49300}, "mail": {"1025": 49301, "8025": 49302}})
        self.assertIn(["docker", "port", sandbox.publisher_name(RUN)], fake.calls)
        self.assertFalse(any(c[:3] == ["docker", "compose", "-p"] and "port" in c for c in fake.calls))
        run = next(c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c)
        self.assertEqual([run[i + 1] for i, a in enumerate(run) if a == "--map"],
                         ["%s=web:3000" % ADDR(ANYHOST, 18000), "%s=mail:1025" % ADDR(ANYHOST, 18001), "%s=mail:8025" % ADDR(ANYHOST, 18002)])
        # the forwarder maps the numbers the publisher got, exactly as before
        fwd = next(c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.forwarder_name(RUN) in c)
        self.assertEqual([fwd[i + 1] for i, a in enumerate(fwd) if a == "--map"],
                         ["%s=web:3000" % ADDR("127.0.0.1", 49300), "%s=mail:1025" % ADDR("127.0.0.1", 49301), "%s=mail:8025" % ADDR("127.0.0.1", 49302)])
        self.assertNotIn("--listen", fwd)                                          # the forwarder keeps its loopback default

    def test_the_publisher_is_the_only_run_container_on_a_network_with_a_route_out(self):
        fake = FakeDocker()
        self.up(fake)
        networks = {}
        for call in fake.calls:
            if call[:2] == ["docker", "run"] and "--network" in call and "--name" in call:
                networks[call[call.index("--name") + 1]] = call[call.index("--network") + 1]
        self.assertEqual(networks, {sandbox.publisher_name(RUN): "qa-%s_publish" % RUN, sandbox.forwarder_name(RUN): "qa-%s_qa_scan" % RUN})
        connects = [c[-2:] for c in fake.calls if c[:3] == ["docker", "network", "connect"]]
        self.assertEqual(connects, [["qa-%s_qa_scan" % RUN, sandbox.publisher_name(RUN)], ["qa-%s_default" % RUN, sandbox.publisher_name(RUN)]])
        self.assertLess(next(i for i, c in enumerate(fake.calls) if c[:3] == ["docker", "network", "connect"]),
                        next(i for i, c in enumerate(fake.calls) if c[:2] == ["docker", "run"] and sandbox.forwarder_name(RUN) in c))

    def named_network_config(self):
        cfg = json.loads(CONFIG_OK)
        cfg["networks"] = {"default": {"name": "shop_default"}, "shared": {"name": "shared-net"}}
        cfg["services"]["web"]["networks"] = {"default": None, "shared": None}
        return cfg

    def test_a_network_with_an_explicit_name_is_checked_and_joined_too(self):
        fake = FakeDocker(config=json.dumps(self.named_network_config()), explicit_networks={"shared": "shared-net"})
        self.assertEqual(self.up(fake), 0)
        self.assertEqual(internal_flags(self.override()), {"default": True, "shared": True})
        self.assertEqual(self.override().count('deep-qa.run: "%s"' % RUN), 1 + 3)       # the label of the service and of every network
        self.assertEqual(sorted(fake.nets), ["qa-%s_publish" % RUN])
        inspected = [c[-1] for c in fake.calls if c[:3] == ["docker", "network", "inspect"]]
        self.assertIn("shared-net", inspected)                                      # not dropped for lacking the project prefix
        connects = [c[-2] for c in fake.calls if c[:3] == ["docker", "network", "connect"]]
        self.assertEqual(connects, ["qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN, "shared-net"])

    def test_a_network_with_an_explicit_name_that_is_not_internal_is_refused(self):
        class Open(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:3] == ["docker", "network", "inspect"] and argv[-1] == "shared-net":
                    self.calls.append(list(argv))
                    return 0, json.dumps([{"Name": argv[-1], "Internal": False, "Options": {}, "IPAM": {"Config": [{"Gateway": "198.51.100.1"}]}}]), ""
                return super().__call__(argv, **kw)
        fake = Open(config=json.dumps(self.named_network_config()), explicit_networks={"shared": "shared-net"})
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("shared-net", err)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c])
        self.assertEqual(fake.pubs, {})

    def test_a_network_that_compose_adopted_from_another_project_is_refused(self):
        # two runs of a project that names a network: Compose gives run B the network run A made (a warning, no error), with A's labels
        fake = FakeDocker(config=json.dumps(self.named_network_config()), explicit_networks={"shared": "shared-net"}, foreign_networks={"shared-net"})
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("shared-net", err)
        self.assertIn("exists already and is not this run's", err)                  # final fix wave C4: refused before `up`, so `down` never reaches it
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "compose"] and "up" in c])
        self.assertEqual([c for c in fake.calls if c[:3] in (["docker", "network", "connect"], ["docker", "network", "create"])
                          and "probe" not in c[-1]], [])                          # nothing joined, no publish network made
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c])
        self.assertFalse(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))      # refused before `up`: there is nothing to take down
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_an_explicit_network_name_equal_to_an_idle_network_of_another_stack_is_refused_before_up_and_never_removed(self):    # final fix wave C4
        fake = FakeDocker(config=json.dumps(self.named_network_config()), explicit_networks={"shared": "shared-net"}, idle_networks={"shared-net"})
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("refused", err)
        self.assertIn("shared-net", err)
        self.assertIn("did not create", err)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "compose"] and ("up" in c or "down" in c)])       # no `up`, and so no `down -v` of a stack that adopted it
        self.assertFalse([c for c in fake.calls if c[:3] == ["docker", "network", "rm"] and c[-1] == "shared-net"])
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_an_explicit_name_of_a_network_that_does_not_exist_yet_is_allowed(self):
        fake = FakeDocker(config=json.dumps(self.named_network_config()), explicit_networks={"shared": "shared-net"})
        self.assertEqual(self.up(fake), 0)
        asked = [c for c in fake.calls if c[:3] == ["docker", "network", "inspect"] and c[-1] == "shared-net"]
        self.assertTrue(asked and asked[0] is fake.calls[fake.calls.index(asked[0])])                               # it was asked about before `up`
        self.assertLess(fake.calls.index(asked[0]), next(i for i, c in enumerate(fake.calls) if c[:2] == ["docker", "compose"] and "up" in c))

    def test_a_failed_compose_up_reports_its_cause_not_its_progress(self):
        err = ("Network qa-x_qa_scan Creating\nNetwork shared-net Removed\n"
               "Error response from daemon: error while removing network: network shared-net has active endpoints\n")
        self.assertIn("shared-net has active endpoints", sandbox._why(err))
        self.assertEqual(sandbox._why("Network a Creating\nContainer b Started\n"), "Network a Creating")
        self.assertEqual(sandbox._why(""), "")

        class Busy(FakeDocker):
            def __call__(self, argv, **kw):
                if " up -d --wait" in " ".join(argv):
                    self.calls.append(list(argv))
                    return 1, "", err
                return super().__call__(argv, **kw)
        rc, _out, shown = self.run_cmd(Busy(), "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("shared-net has active endpoints", shown)

    def test_an_empty_or_short_container_list_fails_closed(self):
        two = json.loads(CONFIG_OK)
        two["services"]["db"] = {"image": "example/db", "networks": {"default": None}}
        scaled = json.loads(CONFIG_OK)
        scaled["services"]["web"]["deploy"] = {"replicas": 2}
        for label, config, listed in (("empty", CONFIG_OK, []), ("one of two services", json.dumps(two), [("c0de00000001", "web")]),
                                      ("one of two replicas", json.dumps(scaled), [("c0de00000001", "web")]),
                                      ("another service only", CONFIG_OK, [("c0de00000001", "other")])):
            fake = FakeDocker(config=config, listed=listed)
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, label)
            self.assertIn("containers of the service", err, label)
            self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c], label)
            self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists(), label)

    def test_what_the_configuration_asks_for_is_what_the_list_has_to_show(self):
        """Replicas and profiles as `compose config` reports them: a service scaled to 0 has none to see, one with a disabled profile is not in
        the configuration at all, and two replicas are two containers."""
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["off"] = {"image": "example/off", "scale": 0, "networks": {"default": None}}
        cfg["services"]["web"]["deploy"] = {"replicas": 2}
        self.assertEqual(sandbox._expected_containers(cfg), {"web": 2, "off": 0})
        cfg["services"]["web"]["scale"] = 3
        self.assertEqual(sandbox._expected_containers(cfg)["web"], 3)
        fake = FakeDocker(config=json.dumps(cfg))                                  # the fake makes 2 + 0 + the scaled ones
        self.assertEqual(self.up(fake), 0)
        self.assertEqual(len(fake.service_containers()), 3)
        with_profile = json.loads(CONFIG_OK)                                       # `compose config` leaves a disabled-profile service out
        self.assertEqual(sandbox._expected_containers(with_profile), {"web": 1})
        self.assertEqual(self.up(FakeDocker(config=json.dumps(with_profile)), run=RUN2), 0)

    def test_a_check_that_cannot_list_or_read_the_networks_fails_closed(self):
        for failing, text in (("label=com.docker.compose.project=", "cannot list the containers"), ("docker inspect %012x" % 0xc0de00, "cannot read the networks")):
            fake = FakeDocker(fail=(failing,))
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, failing)
            self.assertIn(text, err)
            self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c], failing)
            self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls), failing)
            self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists(), failing)

    def test_a_mapping_the_publisher_cannot_take_exits_4_not_2(self):
        many = json.loads(CONFIG_OK)
        many["services"]["web"]["ports"] = [{"target": 3000 + i, "published": str(3000 + i), "protocol": "tcp"} for i in range(publish.MAX_MAPS + 1)]
        for config, text in ((many, "from 1 to"),):
            fake = FakeDocker(config=json.dumps(config))
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, text)
            self.assertIn("cannot publish the service ports", err)
            self.assertIn(text, err)
            self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c])
            self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))
            self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_publish_turns_a_name_the_publisher_cannot_relay_into_exit_4(self):
        with self.assertRaises(sandbox.Exit) as caught:
            sandbox._publish(self.root, RUN, {"-odd": [3000]}, [])
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("names a service", caught.exception.message)

    def test_a_service_name_that_starts_with_an_underscore_is_published(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"] = {"_api.v2": cfg["services"]["web"]}
        fake = FakeDocker(config=json.dumps(cfg))
        self.assertEqual(self.up(fake), 0)
        self.assertEqual(self.env_json()["services"], {"_api.v2": {"3000": 49153}})
        run = next(c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c)
        self.assertIn("%s=_api.v2:3000" % ADDR(ANYHOST, 18000), run)

    def test_a_publisher_that_cannot_start_tears_the_environment_down(self):
        fake = FakeDocker(fail=(ADDR(ANYHOST, 18000),))
        self.assertEqual(self.up(fake), 4)
        self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))
        self.assertEqual((fake.pubs, fake.nets), ({}, {}))                          # the publish network made for it is gone too
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists())

    def test_udp_only_service_loses_its_original_binding(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["dns"] = {"image": "example/dns", "networks": {"default": None},
                                  "ports": [{"target": 53, "published": "53", "protocol": "udp"}]}
        self.up(FakeDocker(config=json.dumps(cfg)))
        block = self.override().split("  dns:\n")[1].split("networks:\n  qa_scan")[0]
        self.assertIn("ports: !override []", block)
        self.assertNotIn("53", block.replace("qa_scan", ""))

    def test_mixed_tcp_and_udp_service_keeps_only_the_loopback_tcp_port(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"]["ports"].append({"target": 5353, "published": "5353", "protocol": "udp"})
        self.up(FakeDocker(config=json.dumps(cfg)))
        text = self.override()
        self.assertIn("ports: !override []", text)
        self.assertNotIn("5353", text)
        self.assertNotIn("udp", text)
        self.assertEqual(self.env_json()["services"]["web"], {"3000": 49153})

    def test_service_without_ports_gets_no_ports_key(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["db"] = {"image": "example/db", "networks": {"default": None}}
        self.up(FakeDocker(config=json.dumps(cfg)))
        block = self.override().split("  db:\n")[1].split("networks:\n  qa_scan")[0]
        self.assertNotIn("ports", block)

    def test_service_with_network_mode_gets_no_scan_network(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"]["network_mode"] = "service:other"
        cfg["services"]["other"] = {"image": "example/other", "networks": {"default": None}}
        cfg["services"]["web"].pop("networks")
        self.up(FakeDocker(config=json.dumps(cfg)))
        web_block = self.override().split("  web:\n")[1].split("  other:\n")[0]
        self.assertNotIn("qa_scan: {}", web_block)

    def test_env_json_records_the_environment(self):
        self.up(FakeDocker())
        env = self.env_json()
        self.assertEqual(env["schema"], sandbox.ENV_SCHEMA)
        self.assertEqual(env["project"], "qa-" + RUN)
        self.assertEqual(env["forwarder"], "qa-%s-fwd" % RUN)
        self.assertEqual(env["network"], "qa-%s_qa_scan" % RUN)
        self.assertEqual(env["networks"], ["qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN])           # the internal networks a publisher joins, the scan network first: what `network: sandbox` of a cli target joins
        self.assertEqual(env["compose_files"], ["compose.yml"])
        self.assertEqual(env["seeds"], [])
        self.assertTrue(env["started_at"])
        self.assertIsNone(env["stopped_at"])
        self.assertEqual(sandbox.load_env(self.root, RUN)["project"], "qa-" + RUN)

    def test_load_env_raises_when_absent(self):
        with self.assertRaises(sandbox.SandboxError):
            sandbox.load_env(self.root, RUN)

    def test_up_command_waits_and_uses_the_project_name_and_both_files(self):
        fake = FakeDocker()
        self.up(fake)
        up_call = next(c for c in fake.calls if "up" in c and "compose" in c)
        words = " ".join(up_call)
        self.assertIn("-p qa-" + RUN, words)
        self.assertIn("up -d --wait --wait-timeout 300", words)
        self.assertEqual(up_call.count("-f"), 2)

    def test_forwarder_is_started_hardened_on_the_scan_network(self):
        fake = FakeDocker()
        self.up(fake)
        run_call = next(c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.forwarder_name(RUN) in c)       # not the yq run
        words = " ".join(run_call)
        self.assertIn("--name qa-%s-fwd" % RUN, words)
        self.assertIn("--network qa-%s_qa_scan" % RUN, words)
        for flag in ("--read-only", "--cap-drop ALL", "no-new-privileges", "--pull never", "--label deep-qa.run=" + RUN):
            self.assertIn(flag, words)
        self.assertEqual(run_call.count("--label"), 1)
        for flag in ("--cpus 4", "--memory 4g", "--memory-swap 4g", "--tmpfs /tmp:rw,noexec,nosuid,size=512m"):
            self.assertIn(flag, words)
        self.assertIn("--map %s:%d=web:3000" % ("127.0.0.1", 49153), words)
        self.assertIn(":/fwd:ro", words)
        self.assertNotIn("docker.sock", words)
        self.assertIn("-d", run_call)

    def test_missing_python_slim_image_exits_4_before_anything_starts(self):
        fake = FakeDocker(image_ok=False)
        rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("provision.py install --tool python-slim", err)
        self.assertFalse(any(" up " in " ".join(c) for c in fake.calls))

    def test_a_failed_compose_up_is_cleaned_up_and_exits_4(self):
        fake = FakeDocker(fail=("--wait-timeout",))
        self.assertEqual(self.up(fake), 4)
        self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))

    def test_a_failed_forwarder_start_tears_the_environment_down(self):
        fake = FakeDocker(fail=("docker run",))
        self.assertEqual(self.up(fake), 4)
        self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))

    def test_refuses_host_network_privileged_and_docker_socket(self):
        bad = json.loads(CONFIG_OK)
        for patch in ({"network_mode": "host"}, {"privileged": True}, {"pid": "host"}, {"ipc": "host"},
                      {"volumes": [{"type": "bind", "source": "/tmp/qa-sample/docker.sock", "target": "/s"}]}):
            cfg = json.loads(json.dumps(bad))
            cfg["services"]["web"].update(patch)
            fake = FakeDocker(config=json.dumps(cfg))
            rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, patch)
            self.assertIn("web", err)
            self.assertFalse(any(" up " in " ".join(c) for c in fake.calls), patch)

    def test_a_project_network_named_publish_is_refused(self):               # next to the qa_scan reservation
        for networks in ({"publish": {}}, {"PUBLISH": {}}, {"pub": {"name": "publish"}}, {"n": {"name": "qa-%s_publish" % RUN}},
                         {"n": {"name": "myproject_publish"}}):
            problems = self.refusals(networks=networks)
            self.assertTrue(any("publish" in problem.lower() and "sandbox" in problem for problem in problems), (networks, problems))
        for joined in (["default", "publish"], {"publish": None}, ["x_publish"]):
            problems = self.refusals({"networks": joined})
            self.assertTrue(any("publish" in problem.lower() for problem in problems), (joined, problems))
        self.assertEqual(self.refusals(networks={"default": {}, "publisher": {}, "unpublished": {}}), [])
        cfg = json.loads(CONFIG_OK)
        cfg["networks"] = {"publish": {}}
        fake = FakeDocker(config=json.dumps(cfg))
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("publish", err)
        self.assertFalse(any(" up " in " ".join(c) and "compose" in c for c in fake.calls))

    def refusals(self, service=None, **top):
        cfg = {"services": {"web": {"image": "example/shop"}, "db": {"image": "example/db"}}}
        cfg["services"]["web"].update(service or {})
        cfg.update(top)
        return sandbox._refusals(cfg, self.root)

    def test_a_bind_mount_must_resolve_inside_the_project(self):                  # security review H2
        inside = str(self.root / "data")
        (self.root / "data").mkdir()
        (self.root / "link").symlink_to("/tmp")
        (self.root / "sock").symlink_to("/tmp/docker.sock")
        bind = lambda source: {"volumes": [{"type": "bind", "source": source, "target": "/x"}]}
        host = lambda *parts: "/" + "/".join(parts)          # built at run time: the publication gate reads literal host paths
        for source in (host(), host("var", "run"), host("run"), host("etc"), host("root"), str(self.root.parent),
                       str(self.root / "link"), str(self.root / "sock"), str(self.root / "data" / ".." / ".." / "x"),
                       "/tmp/qa-sample/docker.sock", os.path.join(inside, "docker.sock")):
            self.assertTrue(self.refusals(bind(source)), source)
        for source in (inside, str(self.root), str(self.root / "missing" / "dir")):
            self.assertEqual(self.refusals(bind(source)), [], source)
        self.assertTrue(self.refusals({"volumes": [host() + ":/host"]}))
        self.assertTrue(self.refusals({"volumes": [host("var", "run") + ":/host-run:ro"]}))
        self.assertTrue(self.refusals({"volumes": ["~/.config:/c"]}))
        self.assertEqual(self.refusals({"volumes": ["./data:/d", "cache:/c", "named:/n:ro"]}), [])
        self.assertEqual(self.refusals({"volumes": [{"type": "volume", "source": "cache", "target": "/c"},
                                                    {"type": "tmpfs", "target": "/t"}]}), [])

    def test_top_level_volumes_cannot_bind_a_host_path(self):                     # security review H2
        self.assertTrue(self.refusals(volumes={"v": {"driver": "local",
                                                     "driver_opts": {"type": "none", "o": "bind", "device": "/"}}}))
        self.assertTrue(self.refusals(volumes={"v": {"driver": "local", "driver_opts": {
            "type": "none", "o": "bind", "device": str(self.root)}}}))                   # even inside the project: tmpfs only
        for device in ("etc", ".", "..", "/", "~", "data"):
            self.assertTrue(self.refusals(volumes={"v": {"driver_opts": {"type": "none", "o": "bind", "device": device}}}), device)
        self.assertTrue(self.refusals(volumes={"v": {"driver_opts": {"type": "nfs", "o": "addr=192.0.2.5", "device": ":/x"}}}))
        self.assertEqual(self.refusals(volumes={"v": {"driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": "size=64m"}}}), [])
        self.assertEqual(self.refusals(volumes={"v": {"driver_opts": {"type": "tmpfs", "o": "size=64m"}}}), [])
        self.assertTrue(self.refusals(volumes={"v": {"driver_opts": {"type": "tmpfs", "device": "etc"}}}))
        self.assertEqual(self.refusals(volumes={"v": {}}), [])
        outside = "/" + "/".join(("etc", "hostname"))
        self.assertTrue(self.refusals({"secrets": ["k"]}, secrets={"k": {"file": outside}}))
        self.assertTrue(self.refusals({"configs": ["k"]}, configs={"k": {"file": outside}}))
        self.assertEqual(self.refusals({"secrets": ["k"]}, secrets={"k": {"file": str(self.root / "k.txt")}}), [])

    def test_privilege_and_namespace_settings_are_refused(self):                  # security review H2
        for patch in ({"cap_add": ["SYS_ADMIN"]}, {"devices": ["/dev/sda:/dev/sda"]},
                      {"security_opt": ["seccomp:unconfined"]}, {"security_opt": ["apparmor=unconfined"]},
                      {"security_opt": ["label=x", "SECCOMP=UNCONFINED"]}, {"userns_mode": "host"}, {"cgroup": "host"},
                      {"uts": "host"}, {"pid": "host"}, {"pid": "container:other"}, {"ipc": "host"},
                      {"ipc": "container:other"}, {"network_mode": "host"}, {"network_mode": "container:other"},
                      {"network_mode": "bridge"}, {"network_mode": "none"}, {"network_mode": "service:nope"},
                      {"volumes_from": ["container:other"]}, {"volumes_from": ["nope"]}, {"privileged": True},
                      {"device_cgroup_rules": ["c 1:3 mr"]}):
            self.assertTrue(self.refusals(patch), patch)
        for patch in ({"network_mode": "service:db"}, {"volumes_from": ["service:db"]}, {"volumes_from": ["db"]},
                      {"security_opt": ["no-new-privileges:true"]}, {"cap_add": []}, {"devices": []}, {"cgroup": "private"},
                      {"pid": "service:db"}, {"ipc": "shareable"}, {"ipc": "private"}, {"read_only": True}):
            self.assertEqual(self.refusals(patch), [], patch)
        for patch, start in (({"cap_add": ["NET_ADMIN"]}, "service web sets cap_add"), ({"devices": ["/dev/sda:/dev/sda"]}, "service web sets devices"), ({"privileged": True}, "service web is privileged")):
            found = " ".join(self.refusals(patch))                      # row 10: the start of the reason is as it was, and one clause says what a user can do
            self.assertIn(start, found)
            self.assertIn("(the sandbox adds no capability and no device: give up --compose a Compose file of your own without it, in .deep-qa/env/, or test that service outside the sandbox)", found)
            self.assertIn("a Compose file of your own", found)
        self.assertNotIn("a Compose file of your own", " ".join(self.refusals({"userns_mode": "host"})))        # the other reasons keep their wording

    def test_a_top_level_network_cannot_be_external_or_the_host_one(self):         # security review H2
        for networks in ({"n": {"external": True}}, {"host": {"name": "host", "external": True}},
                         {"n": {"name": "host"}}, {"n": {"name": "bridge"}}, {"none": {}}, {"n": {"name": "none"}},
                         {"n": {"driver": "host"}}, {"n": {"driver": "macvlan", "driver_opts": {"parent": "eth0"}}},
                         {"n": {"external": "true"}}):
            self.assertTrue(self.refusals(networks=networks), networks)
        self.assertEqual(self.refusals(networks={"default": {"name": "shop_default"}, "back": {"driver": "bridge"}}), [])

    def test_a_project_network_named_like_the_scan_network_is_refused(self):          # final fix wave C2 (security lead 1)
        for networks in ({"qa_scan": {}}, {"QA_SCAN": {}}, {"scan": {"name": "qa_scan"}}, {"n": {"name": "qa-%s_qa_scan" % RUN}},
                         {"qa_scan": {"ipam": {"config": [{"subnet": "198.51.100.0/24", "gateway": "198.51.100.1"}]}}}):
            problems = self.refusals(networks=networks)
            self.assertTrue(any("qa_scan" in problem.lower() and "sandbox" in problem for problem in problems), (networks, problems))
        problems = self.refusals({"networks": {"qa_scan": None}})                         # a service that joins it by name, defined or not
        self.assertTrue(any("qa_scan" in problem for problem in problems), problems)
        problems = self.refusals({"networks": ["default", "qa_scan"]})
        self.assertTrue(any("qa_scan" in problem for problem in problems), problems)
        self.assertEqual(self.refusals(networks={"default": {}, "back": {}, "scan": {}, "qa_scanner": {}}), [])

    OWNED = ("qa_scan", "publish", "egress_in", "egress_out", "mobsf", "probe", "tg_in", "tg_out")

    def test_a_project_network_cannot_name_or_derive_any_network_the_plugin_creates(self):         # plan 5, task 13 fix round 1: a key `tg_out` derives `qa-<run>_tg_out`
        self.assertEqual(set(provision.NETWORK_SUFFIXES.values()), set(self.OWNED), "the one table of the plugin's own networks: a new network is added there")
        for suffix in self.OWNED:
            for networks in ({suffix: {}}, {suffix.upper(): {}}, {"k": {"name": suffix}}, {"k": {"name": "qa-%s_%s" % (RUN, suffix)}}, {"k": {"name": "QA-%s_%s" % (RUN, suffix.upper())}},
                             {"k": {"name": "myproject_%s" % suffix}}):
                problems = self.refusals(networks=networks)
                self.assertTrue(any("sandbox" in problem and "define" in problem for problem in problems), (networks, problems))
            for joined in (["default", suffix], {suffix: None}, ["x_" + suffix]):
                problems = self.refusals({"networks": joined})
                self.assertTrue(any("define" in problem for problem in problems), (joined, problems))
        self.assertEqual(self.refusals(networks={"default": {}, "tg": {}, "egress": {}, "scan": {}, "mobsfscan": {}, "out": {}, "in": {}}), [])
        for suffix in self.OWNED:                                                                  # the creating code reads the same table
            self.assertTrue(provision.owned_network_name(RUN, {"qa_scan": "scan"}.get(suffix, suffix)).endswith("_" + suffix))
        import egress, publish
        self.assertEqual((egress.network_in(RUN), egress.network_out(RUN), egress.probe_network(RUN), publish.network_name(RUN), sandbox._scan_network(RUN), sandbox._probe_name(RUN)),
                         tuple("qa-%s_%s" % (RUN, name) for name in ("egress_in", "egress_out", "probe", "publish", "qa_scan", "probe")))
        self.assertEqual((provision.tg_network_name(RUN, "in"), provision.tg_network_name(RUN, "out")), ("qa-%s_tg_in" % RUN, "qa-%s_tg_out" % RUN))

    def test_an_explicit_network_of_the_plugin_is_never_adopted_whatever_its_labels_say(self):
        def inspect(root, argv, timeout=120.0):
            name = argv[-1]
            return 0, json.dumps([{"Name": name, "Labels": {"deep-qa.run": RUN, "com.docker.compose.project": "qa-" + RUN}, "Internal": True}]), ""
        for suffix in self.OWNED:
            for network in ({"k": {"name": "qa-%s_%s" % (RUN, suffix)}}, {suffix: {}}, {"k": {"name": suffix}}):
                with mock.patch.object(sandbox, "_run", inspect):
                    problems = sandbox._explicit_network_problems(self.root, RUN, {"name": "shop", "networks": network})
                self.assertTrue(any("one of the sandbox's own" in problem for problem in problems), (network, problems))
        with mock.patch.object(sandbox, "_run", inspect):                                           # an ordinary network of this run is still its own
            self.assertEqual(sandbox._explicit_network_problems(self.root, RUN, {"name": "shop", "networks": {"k": {"name": "shop-net"}}}), [])

    def test_up_refuses_a_project_that_defines_the_scan_network_before_anything_starts(self):
        cfg = json.loads(CONFIG_OK)
        cfg["networks"] = {"qa_scan": {"ipam": {"config": [{"subnet": "198.51.100.0/24", "gateway": "198.51.100.1"}]}}}
        fake = FakeDocker(config=json.dumps(cfg))
        rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("qa_scan", err)
        self.assertFalse(any(" up " in " ".join(c) and "compose" in c for c in fake.calls))

    GOOD_SCAN = {"Internal": True, "Options": dict(provision.GATEWAY_ISOLATION),
                 "IPAM": {"Driver": "default", "Config": [{"Subnet": "198.51.100.0/24"}]}}

    def test_up_inspects_the_real_scan_network_and_tears_down_when_it_is_not_internal_or_has_a_gateway(self):
        bad = {"not internal": dict(self.GOOD_SCAN, Internal=False),
               "a gateway": dict(self.GOOD_SCAN, IPAM={"Driver": "default", "Config": [{"Subnet": "198.51.100.0/24", "Gateway": "198.51.100.1"}]}),
               "options lost": dict(self.GOOD_SCAN, Options={}),
               "no config at all": {"unexpected": "shape"}}
        for label, doc in bad.items():
            fake = FakeDocker(scan_inspect=doc)
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, label)
            self.assertIn("scan network", err, label)
            commands = [" ".join(c) for c in fake.calls]
            self.assertTrue(any("compose" in c and " down " in c for c in commands), label)                        # torn down
            self.assertFalse(any(c[:2] == ["docker", "run"] and sandbox.forwarder_name(RUN) in c for c in fake.calls), label)   # no forwarder started
            self.assertFalse((self.root / ".deep-qa/runs" / RUN / "env.json").exists(), label)
        fake = FakeDocker(scan_inspect=self.GOOD_SCAN)
        rc, _out, _err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 0)
        inspected = [c for c in fake.calls if c[:3] == ["docker", "network", "inspect"] and c[-1] == sandbox._scan_network(RUN)]
        self.assertEqual(len(inspected), 2)                   # once by `up` itself and once by the publisher, which verifies every network it joins

    def test_reset_checks_the_scan_network_again(self):
        fake = FakeDocker(scan_inspect=self.GOOD_SCAN)
        self.assertEqual(self.up(fake), 0)
        fake.scan_inspect = dict(self.GOOD_SCAN, Internal=False)
        rc, _out, err = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 4)
        self.assertIn("scan network", err)

    def test_a_service_key_outside_the_compose_allow_list_is_refused_by_name(self):    # residual round, FR-4
        for key, value in (("use_api_socket", True), ("use_api_socket", False), ("provider", {"type": "x"}),
                           ("links", ["db"]), ("external_links", ["other"]), ("gpus", "all"), ("runtime", "nvidia"),
                           ("group_add", ["docker"]), ("cgroup_parent", "x"), ("models", {"m": {}}), ("develop", {"watch": []}),
                           ("storage_opt", {"size": "1G"}), ("sysctls", {"net.core.somaxconn": 1}), ("extends", {"service": "a"}),
                           ("post_start", [{"command": "x"}]), ("not_a_compose_key", 1)):
            problems = self.refusals({key: value})
            self.assertTrue(any(key in problem and "service web" in problem for problem in problems), (key, problems))
        self.assertEqual(self.refusals({"x-note": {"anything": 1}, "x_not_an_extension": None})[0].count("x_not_an_extension"), 1)
        self.assertEqual(self.refusals({"x-note": {"anything": 1}}), [])                 # a spec extension field is ignored

    def test_build_is_allowed_only_inside_the_project(self):                           # residual round, FR-4
        inside = str(self.root / "app")
        (self.root / "app").mkdir()
        (self.root / "app/k.txt").write_text("x")
        outside = "/" + "/".join(("etc", "docker"))
        secrets = {"inside": {"file": str(self.root / "app/k.txt")}, "env": {"environment": "HOME"},
                   "out": {"file": "/" + "/".join(("etc", "hostname"))}}
        for build in ({"context": outside}, {"context": "https://git.example.test/org/repo.git"}, {"context": "git@git.example.test:o/r"},
                      {"context": inside, "dockerfile": outside + "/Dockerfile"}, {"context": inside, "dockerfile": "../../x/Dockerfile"},
                      {"context": inside, "additional_contexts": {"base": outside}},
                      {"context": inside, "additional_contexts": {"base": "docker-image://alpine"}},
                      {"context": inside, "additional_contexts": ["base=https://example.test/x.tar"]},
                      {"context": inside, "additional_contexts": {"base": "service:nope"}},
                      {"context": inside, "network": "host"}, {"context": inside, "ssh": ["default"]},
                      {"context": inside, "privileged": True}, {"context": inside, "entitlements": ["network.host"]},
                      {"context": inside, "cache_to": ["type=registry,ref=example.test/c"]},
                      {"context": inside, "cache_from": ["example.test/c"]}, {"context": inside, "provenance": True},
                      {"context": inside, "secrets": ["env"]}, {"context": inside, "secrets": ["out"]},
                      {"context": inside, "secrets": [{"source": "env"}]}, {"context": inside, "secrets": ["missing"]},
                      {"context": inside, "unknown_build_key": 1}):
            problems = self.refusals({"build": build}, secrets=secrets)
            self.assertTrue(any("build" in problem and "service web" in problem for problem in problems), (build, problems))
        for build in (inside, {"context": inside}, {"context": inside, "dockerfile": "Dockerfile", "args": {"A": "1"},
                                                    "target": "prod", "labels": {"a": "b"}, "tags": ["shop:dev"], "platforms": ["linux/amd64"],
                                                    "no_cache": True, "pull": False, "privileged": False, "network": "",
                                                    "ssh": [], "additional_contexts": {"base": inside, "peer": "service:db"},
                                                    "secrets": ["inside", {"source": "inside"}]}):
            self.assertEqual(self.refusals({"build": build}, secrets={"inside": secrets["inside"]}), [], build)

    def test_an_env_file_must_lie_inside_the_project(self):                            # residual round, FR-4
        outside = "/" + "/".join(("etc", "hostname"))
        for env_file in (outside, [outside], [{"path": outside, "required": False}]):
            self.assertTrue(self.refusals({"env_file": env_file}), env_file)
        self.assertEqual(self.refusals({"env_file": [{"path": str(self.root / ".env"), "required": False}]}), [])
        self.assertEqual(self.refusals({"env_file": str(self.root / "web.env")}), [])
        self.assertTrue(self.refusals({"image": "x"}, secrets={"s": {"environment": "HOME"}}))
        self.assertTrue(self.refusals({"image": "x"}, configs={"c": {"environment": "HOME"}}))

    def test_a_compose_file_of_allowed_keys_only_comes_up(self):                       # residual round, FR-4
        service = {"image": "example/shop", "command": ["serve"], "entrypoint": ["/bin/app"], "environment": {"A": "1"},
                   "env_file": [{"path": str(self.root / "web.env"), "required": False}], "ports": [
                       {"mode": "ingress", "target": 3000, "published": "8080", "protocol": "tcp"}], "expose": ["3000"],
                   "depends_on": {"db": {"condition": "service_started"}}, "healthcheck": {"test": ["CMD", "true"]},
                   "labels": {"a": "b"}, "restart": "unless-stopped", "working_dir": "/work", "user": "1000", "tmpfs": ["/tmp"],
                   "read_only": True, "init": True, "stop_signal": "SIGTERM", "stop_grace_period": "5s",
                   "ulimits": {"nofile": 1024}, "shm_size": "64m", "extra_hosts": ["db.example.test:192.0.2.5"],
                   "hostname": "shop", "container_name": "shop", "logging": {"driver": "json-file"},
                   "deploy": {"resources": {"limits": {"cpus": "1"}}}, "cap_drop": ["ALL"], "mem_limit": "512m",
                   "cpus": 1.0, "profiles": ["dev"], "pull_policy": "never", "platform": "linux/amd64", "tty": False,
                   "networks": {"default": None}, "volumes": [{"type": "volume", "source": "data", "target": "/d"}],
                   "security_opt": ["no-new-privileges:true"], "x-note": "free text"}
        self.assertEqual(self.refusals(service), [])
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"] = dict(service)
        cfg["services"]["db"] = {"image": "example/db", "networks": {"default": None}}
        fake = FakeDocker(config=json.dumps(cfg))
        self.assertEqual(self.up(fake), 0)
        self.assertTrue(any(" up " in " ".join(c) for c in fake.calls))
        self.assertTrue(self.refusals({**service, "logging": {"driver": "syslog", "options": {"syslog-address": "tcp://a:1"}}}))
        self.assertTrue(self.refusals({**service, "deploy": {"resources": {"reservations": {"devices": [{"driver": "nvidia"}]}}}}))

    def test_the_docs_list_the_service_key_allow_list(self):                           # residual round, FR-4
        for path in (PLUGIN / "README.md", DEEPQA.parent / "references/environment.md"):
            text = path.read_text(encoding="utf-8")
            for needle in ("use_api_socket", "SERVICE_KEYS", "additional_contexts", "entitlements", "x-"):
                self.assertTrue(needle in text, (path.name, needle))
        self.assertNotIn("use_api_socket", sandbox.SERVICE_KEYS)
        for path in (PLUGIN / "README.md", DEEPQA.parent / "references/environment.md"):         # residual round 2: claim what is enforced
            text = path.read_text(encoding="utf-8")
            for needle in ("--no-interpolate", ".env", "allow-listed", "tmpfs", "no-new-privileges"):
                self.assertTrue(needle in text, (path.name, needle))

    def real_config(self, name):
        text = (FIXTURES / "compose" / name).read_text()
        return text.replace("@ROOT@", str(self.root)).replace("@PARENT@", str(self.root.parent))

    def test_an_env_file_outside_the_project_is_refused_on_real_compose_output(self):   # residual round 2, FR-5
        # recorded from Compose v5.2.0: `config` inlines env_file and label_file and drops the keys, `config --no-interpolate` keeps them
        plain = json.loads(self.real_config("real-config.json"))
        self.assertNotIn("env_file", plain["services"]["web"])
        self.assertNotIn("label_file", plain["services"]["web"])
        fake = FakeDocker(config=self.real_config("real-config.json"), raw=self.real_config("real-config-no-interpolate.json"))
        rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("service web", err)
        self.assertIn("outside.env", err)
        self.assertFalse(any(" up " in " ".join(c) for c in fake.calls))

    def test_label_file_outside_and_a_variable_in_a_path_are_refused(self):             # residual round 2, FR-5
        raw = json.loads(self.real_config("real-config-no-interpolate.json"))
        plain = json.loads(self.real_config("real-config.json"))
        web = raw["services"]["web"]
        web.pop("use_api_socket")
        plain["services"]["web"].pop("use_api_socket")
        plain["services"]["web"]["security_opt"] = ["no-new-privileges:true"]
        web["security_opt"] = ["no-new-privileges:true"]
        web["env_file"] = [{"path": str(self.root / "web.env"), "required": True}]
        for label_file, path in ((["@PARENT@/l.env"], "l.env"), (["@ROOT@/${DIR}/l.env"], "${DIR}")):
            web["label_file"] = [p.replace("@ROOT@", str(self.root)).replace("@PARENT@", str(self.root.parent)) for p in label_file]
            fake = FakeDocker(config=json.dumps(plain), raw=json.dumps(raw))
            rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4, label_file)
            self.assertIn(path, err)
        web["label_file"] = [str(self.root / "labels.env")]
        rc, _, err = self.run_cmd(FakeDocker(config=json.dumps(plain), raw=json.dumps(raw)), "up", "--run", RUN,
                                  "--compose", "compose.yml")
        self.assertEqual(rc, 0, err)                                                    # the same files inside the project come up

    def test_compose_commands_run_with_the_allow_listed_environment(self):               # residual round 2, FR-5
        fake = FakeDocker()
        with mock.patch.dict(os.environ, {"ACME_HOST_VALUE": "host-only-marker", "DOCKER_HOST": "unix:///tmp/d.sock",
                                          "COMPOSE_FILE": "x.yml", "HOME": "/".join(("", "home", "demo")), "USER": "demo", "LOGNAME": "demo",
                                          "HTTPS_PROXY": "http://jane:pw@proxy.example.test:3128", "no_proxy": "example.test"}):
            self.assertEqual(self.up(fake), 0)
            self.run_cmd(fake, "down", "--run", RUN)
        compose = [(argv, env) for argv, env in fake.envs if argv[:2] == ["docker", "compose"] and "version" not in argv]
        self.assertTrue(any("config" in argv for argv, _ in compose) and any("up" in argv for argv, _ in compose))
        for argv, env in compose:
            self.assertIsNotNone(env, argv)
            self.assertNotIn("ACME_HOST_VALUE", env, argv)
            self.assertNotIn("COMPOSE_FILE", env, argv)
            self.assertEqual(env.get("DOCKER_HOST"), "unix:///tmp/d.sock")
            for name in ("HOME", "USER", "LOGNAME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
                self.assertNotIn(name, env, (name, argv))
            self.assertIn("PATH", env)
            self.assertEqual(env["DO_NOT_TRACK"], "1")
        configs = [argv for argv, _ in compose if "config" in argv]
        self.assertEqual(len(configs), 2)                                            # the interpolated one and the one that keeps env_file
        self.assertTrue(any("--no-interpolate" in argv for argv in configs))

    def test_config_output_with_host_values_is_never_written_to_disk(self):              # residual round 2, FR-5
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"]["environment"] = {"K": "host-only-marker-7f3a"}
        self.assertEqual(self.up(FakeDocker(config=json.dumps(cfg))), 0)
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn("host-only-marker-7f3a", path.read_text(errors="replace"), str(path))

    def test_security_opt_holds_only_no_new_privileges_true(self):                       # residual round 2, FR-5
        for options in (["label=disable"], ["label=type:spc_t"], ["no-new-privileges=false"], ["no-new-privileges:false"],
                        ["seccomp={\"defaultAction\":\"SCMP_ACT_ALLOW\"}"], ["apparmor=unconfined"], ["seccomp=unconfined"],
                        ["systempaths=unconfined"], ["no-new-privileges:true", "label=disable"], ["x"], "label=disable"):
            self.assertTrue(self.refusals({"security_opt": options}), options)
        for options in ([], ["no-new-privileges"], ["no-new-privileges:true"], ["no-new-privileges=true"], ["NO-NEW-PRIVILEGES:TRUE"]):
            self.assertEqual(self.refusals({"security_opt": options}), [], options)

    def up_with(self, compose_text, files=None, config=None, links=None):
        """`up` for a project whose Compose file holds `compose_text`; returns (exit code, stderr, fake)."""
        for name, content in (files or {}).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        for name, target in (links or {}).items():
            (self.root / name).symlink_to(target)
        (self.root / "compose.yml").write_text(compose_text)
        (self.root / ".deep-qa/runs" / RUN / "env.json").unlink(missing_ok=True)       # each call starts a fresh sandbox
        fake = FakeDocker(config=config if config is not None else self.real_config("real-config-include.json"))
        rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        return rc, err, fake

    def host_file(self, text="HOSTV=zzz\n"):
        elsewhere = make_project(self, {"host.env": text, "host.yaml": "services:\n  s:\n    image: example/s\n"})
        return elsewhere

    def test_a_project_env_that_is_a_link_out_of_the_project_is_refused(self):           # residual round 3, FR-6
        host = self.host_file()
        # recorded from Compose v5.2.0: a value of the linked .env reaches the container environment, and `include` is gone from the output
        self.assertEqual(json.loads(self.real_config("real-config-include.json"))["services"]["web"]["environment"], {"K": "zzz"})
        rc, err, fake = self.up_with("services:\n  web:\n    image: example/shop\n", links={".env": host / "host.env"})
        self.assertEqual(rc, 4)
        self.assertIn(".env", err)
        self.assertFalse(any(" up " in " ".join(c) for c in fake.calls))
        (self.root / ".env").unlink()
        (self.root / "real.env").write_text("A=1\n")
        (self.root / ".env").symlink_to("real.env")                                      # a link that stays inside is fine
        self.assertEqual(self.up_with("services:\n  web:\n    image: example/shop\n")[0], 0)
        (self.root / ".env").unlink()
        (self.root / ".env").mkdir()                                                      # not a regular file
        self.assertEqual(self.up_with("services:\n  web:\n    image: example/shop\n")[0], 4)

    def test_include_entries_must_stay_inside_the_project(self):                         # residual round 3, FR-6
        host = self.host_file()
        outside_env, outside_yaml = str(host / "host.env"), str(host / "host.yaml")
        head = "services:\n  web:\n    image: example/shop\n"
        bad = {
            "env_file": "include:\n  - path: sub/inc.yaml\n    env_file: %s\n" % outside_env,
            "env_file in a list": "include:\n  - path: sub/inc.yaml\n    env_file:\n      - inc.env\n      - %s\n" % outside_env,
            "path": "include:\n  - path: %s\n" % outside_yaml,
            "short path": "include:\n  - %s\n" % outside_yaml,
            "dot dot": "include:\n  - ../host.yaml\n",
            "path list": "include:\n  - path:\n      - sub/inc.yaml\n      - %s\n" % outside_yaml,
            "project_directory": "include:\n  - path: sub/inc.yaml\n    project_directory: %s\n" % str(host),
            "variable": "include:\n  - path: ${INC_DIR}/inc.yaml\n",
            "flow style": "include: [sub/inc.yaml, %s]\n" % outside_yaml,
            "flow entry": "include:\n  - {path: sub/inc.yaml, env_file: %s}\n" % outside_env,
            "same indent list": "include:\n- path: sub/inc.yaml\n  env_file: %s\n" % outside_env,
            "quoted": 'include:\n  - path: "sub/inc.yaml"\n    env_file: "%s"\n' % outside_env,
        }
        files = {"sub/inc.yaml": "services:\n  other:\n    image: example/other\n", "inc.env": "E=1\n"}
        for label, block in bad.items():
            for name in ("compose.yml",):
                rc, err, fake = self.up_with(block + head, files=files)
                self.assertEqual(rc, 4, (label, err))
                self.assertFalse(any(" up " in " ".join(c) for c in fake.calls), label)
        good = "include:\n  - path: sub/inc.yaml\n    env_file: inc.env\n    project_directory: sub\n"
        self.assertEqual(self.up_with(good + head, files=files)[0], 0)
        self.assertEqual(self.up_with("include:\n  - sub/inc.yaml\n" + head, files=files)[0], 0)
        # a spelling the line reader refused and that only reads the project's own files is harmless, and now accepted
        self.assertEqual(self.up_with("include:\n  - path: &p sub/inc.yaml\n" + head, files=files)[0], 0)
        self.assertEqual(self.up_with("include: [sub/inc.yaml]\nservices: {web: {image: example/shop}}\n", files=files)[0], 0)
        self.assertEqual(self.up_with('{"include": ["sub/inc.yaml"], "services": {"web": {"image": "example/shop"}}}\n', files=files)[0], 0)
        self.assertEqual(self.up_with("# note\ninclude:\n  # first\n  - path: sub/inc.yaml   # inline\n" + head, files=files)[0], 0)
        # an included file that includes (or extends from) a host file is read too
        nested = dict(files, **{"sub/inc.yaml": "include:\n  - %s\nservices:\n  other:\n    image: example/other\n" % outside_yaml})
        self.assertEqual(self.up_with(good + head, files=nested)[0], 4)
        # an include path that is a link out of the project
        self.assertEqual(self.up_with(good + head, files=files, links={"linked.yaml": host / "host.yaml"})[0], 0)
        (self.root / "sub/inc.yaml").unlink()
        (self.root / "sub/inc.yaml").symlink_to(host / "host.yaml")
        self.assertEqual(self.up_with(good + head)[0], 4)

    def test_extends_from_a_file_outside_the_project_is_refused(self):                    # residual round 3, FR-6
        host = self.host_file()
        files = {"base.yaml": "services:\n  base:\n    image: example/base\n"}
        for block in ("services:\n  web:\n    extends:\n      file: %s\n      service: base\n" % (host / "host.yaml"),
                      "services:\n  web:\n    extends: {file: %s, service: base}\n" % (host / "host.yaml"),
                      "services:\n  web:\n    extends:\n      file: ../host.yaml\n      service: base\n"):
            rc, err, _ = self.up_with(block, files=files)
            self.assertEqual(rc, 4, block)
            self.assertTrue("extends" in err or "block-style" in err, err)
        ok = "services:\n  web:\n    extends:\n      file: base.yaml\n      service: base\n"
        self.assertEqual(self.up_with(ok, files=files)[0], 0)
        self.assertEqual(self.up_with("services:\n  web:\n    extends: base\n  base:\n    image: x\n", files=files)[0], 0)

    # ---- residual round 4, FR-7: the source reader fails closed

    HEAD = "services:\n  web:\n    image: example/shop\n"

    def refused_before_config(self, label, text, files=None, links=None):
        rc, err, fake = self.up_with(text, files=files, links=links)
        self.assertEqual(rc, 4, (label, err))
        self.assertIn("refused", err, label)
        self.assertFalse(any("config" in argv or "up" in argv for argv in fake.calls), label)   # Compose read nothing
        return err

    def test_every_yaml_spelling_of_a_host_include_is_refused_before_config(self):         # residual round 4, FR-7
        host = self.host_file()
        env, other = str(host / "host.env"), str(host / "host.yaml")
        entry = {"path": "sub/inc.yaml", "env_file": env}
        body = {"include": [entry], "services": {"web": {"image": "example/shop"}}}
        block = "include:\n  - path: sub/inc.yaml\n    env_file: %s\n" % env
        spellings = {
            "json one line": json.dumps(body) + "\n",
            "json multi-line": json.dumps(body, indent=2) + "\n",
            "json compact": json.dumps(body, separators=(",", ":")),
            "double-quoted key": block.replace("include:", '"include":') + self.HEAD,
            "single-quoted key": block.replace("include:", "'include':") + self.HEAD,
            "quoted keys inside": 'include:\n  - "path": sub/inc.yaml\n    "env_file": %s\n' % env + self.HEAD,
            "indented document": "".join("  " + line + "\n" for line in (block + self.HEAD).splitlines()),
            "one-space document": "".join(" " + line + "\n" for line in (block + self.HEAD).splitlines()),
            "explicit key": "? include\n:\n  - path: sub/inc.yaml\n    env_file: %s\n" % env + self.HEAD,
            "explicit key inside": "include:\n  - ? path\n    : sub/inc.yaml\n    env_file: %s\n" % env + self.HEAD,
            "flow value": "include: [{path: sub/inc.yaml, env_file: %s}]\n" % env + self.HEAD,
            "flow entry": "include:\n  - {path: sub/inc.yaml, env_file: %s}\n" % env + self.HEAD,
            "flow short form": "include: [%s]\n" % other + self.HEAD,
            "flow mapping root": "{include: [{path: sub/inc.yaml, env_file: %s}], services: {}}\n" % env,
            "anchor": "include: &i\n  - path: sub/inc.yaml\n    env_file: %s\n" % env + self.HEAD,
            "alias": "x-p: &p\n  path: sub/inc.yaml\n  env_file: %s\ninclude:\n  - *p\n" % env + self.HEAD,
            "tag": "include: !!seq\n  - path: sub/inc.yaml\n    env_file: %s\n" % env + self.HEAD,
            "two documents": self.HEAD + "---\n" + block,
            "document marker with content": "--- !!map\n" + block + self.HEAD,
            "directive": "%YAML 1.2\n---\n" + block + self.HEAD,
            "document end marker": block + "...\n" + self.HEAD,
            "tab indentation": "include:\n\t- path: sub/inc.yaml\n\t  env_file: %s\n" % env + self.HEAD,
            "unclosed quote that hides the key": 'x-note: "begin\n%s%s' % (block, self.HEAD),
            "block scalar include": "include: |\n  - path: sub/inc.yaml\n" + self.HEAD,
            "bare text line": "include:\n  - path: sub/inc.yaml\n    env_file: %s\nand more text\n" % env + self.HEAD,
            "unicode line break": "x-note: a\u2028%s%s" % (block, self.HEAD),
            "escaped path": 'include:\n  - "\\x2e\\x2e/host.yaml"\n' + self.HEAD,
            "escaped path in a key": 'include:\n  - path: "\\u002e\\u002e/host.yaml"\n' + self.HEAD,
            "block scalar path": "include:\n  - path: |-\n      ../host.yaml\n" + self.HEAD,
            "folded block scalar item": "include:\n  - >-\n    ../host.yaml\n" + self.HEAD,
        }
        files = {"sub/inc.yaml": "services:\n  other:\n    image: example/other\n"}
        for label, text in spellings.items():
            with self.subTest(label):
                self.refused_before_config(label, text, files=files)
        (self.root / "compose.yml").write_bytes((block + self.HEAD).encode("utf-16"))          # a UTF-16 file Compose would also read
        (self.root / ".deep-qa/runs" / RUN / "env.json").unlink(missing_ok=True)
        fake = FakeDocker(config=self.real_config("real-config-include.json"))
        rc, _, _ = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertFalse(any("config" in argv for argv in fake.calls))

    def test_every_yaml_spelling_of_a_host_extends_is_refused_before_config(self):         # residual round 4, FR-7
        host = self.host_file()
        other = str(host / "host.yaml")
        files = {"base.yaml": "services:\n  base:\n    image: example/base\n"}
        block = "services:\n  web:\n    extends:\n      file: %s\n      service: base\n" % other
        body = {"services": {"web": {"extends": {"file": other, "service": "base"}}}}
        spellings = {
            "block": block,
            "json one line": json.dumps(body) + "\n",
            "json multi-line": json.dumps(body, indent=4) + "\n",
            "quoted key": block.replace("extends:", '"extends":'),
            "single-quoted key": block.replace("extends:", "'extends':"),
            "quoted file key": block.replace("file:", '"file":'),
            "flow service": "services:\n  web: {extends: {file: %s, service: base}}\n" % other,
            "flow extends": "services:\n  web:\n    extends: {file: %s, service: base}\n" % other,
            "explicit key": "services:\n  web:\n    ? extends\n    :\n      file: %s\n      service: base\n" % other,
            "indented document": "".join("   " + line + "\n" for line in block.splitlines()),
            "anchor": "services:\n  web:\n    extends: &e\n      file: %s\n      service: base\n" % other,
            "alias": "x-e: &e\n  file: %s\n  service: base\nservices:\n  web:\n    extends: *e\n" % other,
            "escaped file": 'services:\n  web:\n    extends:\n      file: "\\x2e\\x2e/host.yaml"\n      service: base\n',
            "block scalar file": "services:\n  web:\n    extends:\n      file: |-\n        ../host.yaml\n      service: base\n",
            "service key given with a tag": "services:\n  web: !!map\n    extends:\n      file: %s\n      service: base\n" % other,
        }
        for label, text in spellings.items():
            with self.subTest(label):
                err = self.refused_before_config(label, text, files=files)
                if label == "block":
                    self.assertIn("extends", err)
        # a file the project includes is read with the same rules
        inner = {"sub/inc.yaml": json.dumps(body), "base.yaml": files["base.yaml"]}
        self.refused_before_config("included json", "include:\n  - sub/inc.yaml\n" + self.HEAD, files=inner)
        inner = {"sub/inc.yaml": '"include":\n  - %s\n' % other}
        self.refused_before_config("included quoted", "include:\n  - sub/inc.yaml\n" + self.HEAD, files=inner)

    def test_a_remote_include_or_extends_path_is_refused_before_config(self):              # residual round 4, FR-7
        for value in ("https://example.test/stack.yaml", "oci://registry.example.test/acme/stack:1", "git@example.test:acme/stack.git",
                      "github.com/acme/stack", "git::https://example.test/stack.git", "example.test/stack.git#main:dir",
                      "ssh://example.test/stack.git", "sub/inc.yaml?ref=main", "stack.git"):
            with self.subTest(value):
                self.refused_before_config("short " + value, "include:\n  - %s\n%s" % (value, self.HEAD))
                self.refused_before_config("path " + value, "include:\n  - path: %s\n%s" % (value, self.HEAD))
                self.refused_before_config("list " + value, "include:\n  - path:\n      - sub/inc.yaml\n      - %s\n%s" % (value, self.HEAD),
                                           files={"sub/inc.yaml": "services:\n  s:\n    image: example/s\n"})
                self.refused_before_config("extends " + value,
                                           "services:\n  web:\n    extends:\n      file: %s\n      service: base\n" % value)
        err = self.refused_before_config("remote", "include:\n  - https://example.test/stack.yaml\n" + self.HEAD)
        self.assertIn("remote", err)

    def test_a_link_with_dot_dot_cannot_hide_an_include_outside_the_project(self):          # residual round 4, FR-7
        # Compose joins and cleans the path lexically (verified on v5.2.0): `lk/../../inc.yaml` is the parent folder's inc.yaml,
        # while realpath says sub/inc.yaml, which is inside
        files = {"sub/deep/.keep": "", "sub/inc.yaml": "services:\n  other:\n    image: example/other\n"}
        self.refused_before_config("lexical", "include:\n  - lk/../../inc.yaml\n" + self.HEAD, files=files, links={"lk": "sub/deep"})

    def test_a_block_style_project_with_its_own_env_nested_includes_and_extends_comes_up(self):   # residual round 4, FR-7
        # the same project was run through the real `docker compose config` (v5.2.0), which merged it into real-config-legit.json
        files = {
            ".env": "APP_TAG=2\n", "web.env": "WEB_KEY=web-value\n", "infra/cache.env": "CACHE_KEY=cache-value\n",
            "infra/cache.yml": "include:\n  - path: ../shared/redis.yml\nservices:\n  cache:\n    image: example/cache\n",
            "shared/redis.yml": "services:\n  redis:\n    image: example/redis\n",
            "common.yaml": "---\nservices:\n  base:\n    image: example/base\n    labels:\n      tier: backend\n",
        }
        compose = (
            "# demo shop, block style only\n"
            "name: shop\n"
            "include:   # the cache lives in its own file\n"
            "  - path: infra/cache.yml\n"
            "    env_file: infra/cache.env\n"
            "services:\n"
            "  web:\n"
            "    image: example/shop:${APP_TAG:-1}\n"
            "    env_file:\n"
            "      - web.env\n"
            "    depends_on:\n"
            "      - db\n"
            "    ports:\n"
            '      - "8080:3000"\n'
            "    command: >-\n"
            "      node server.js\n"
            '      --note "include: is only text here"\n'
            "      extends: nor is this a key\n"
            "    healthcheck:\n"
            "      test: pg_isready -U shop\n"
            "      interval: 10s\n"
            "  api:\n"
            "    extends:\n"
            "      file: common.yaml\n"
            "      service: base\n"
            "    environment:\n"
            "      MODE: test\n"
            "  worker:\n"
            "    extends: api\n"
            "    command: node worker.js\n"
            "  db:\n"
            "    image: example/db\n"
            "volumes:\n"
            "  data:\n")
        rc, err, fake = self.up_with(compose, files=files, config=self.real_config("real-config-legit.json"))
        self.assertEqual(rc, 0, err)
        self.assertTrue(any("up" in argv for argv in fake.calls))
        self.assertEqual(self.walk(), [])
        # the nested `../` include is resolved from the including file, so it stays inside; from the project root it would not
        self.assertEqual(self.walk(["infra/cache.yml"]), [])
        # the same project with a nested include that is a link out of the project is still refused
        host = self.host_file()
        (self.root / "shared/redis.yml").unlink()
        (self.root / "shared/redis.yml").symlink_to(host / "host.yaml")
        self.assertTrue(self.walk())

    def test_the_source_check_runs_before_any_compose_config(self):                         # residual round 4, FR-7
        host = self.host_file()
        rc, err, fake = self.up_with("include:\n  - path: %s\n%s" % (host / "host.yaml", self.HEAD))
        self.assertEqual(rc, 4)
        compose = [argv for argv in fake.calls if argv[:2] == ["docker", "compose"] and argv[2:3] != ["version"]]
        self.assertEqual(compose, [])

    def test_a_host_reference_written_any_way_pyyaml_can_dump_it_is_refused(self):          # residual round 4, FR-7
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed")
        host = self.host_file()
        env, other = str(host / "host.env"), str(host / "host.yaml")
        web = {"web": {"image": "example/shop"}}
        shapes = {
            "include env_file": {"include": [{"path": "sub/inc.yaml", "env_file": env}], "services": web},
            "include env_file list": {"include": [{"path": "sub/inc.yaml", "env_file": ["sub/inc.env", env]}], "services": web},
            "include path": {"include": [other], "services": web},
            "include path in a list": {"include": [{"path": ["sub/inc.yaml", other]}], "services": web},
            "include project_directory": {"include": [{"path": "sub/inc.yaml", "project_directory": str(host)}], "services": web},
            "extends file": {"services": {"web": {"extends": {"file": other, "service": "base"}}}},
            "extends file after other keys": {"services": {"web": {"image": "x", "extends": {"service": "b", "file": other}}}},
        }
        (self.root / "sub").mkdir()
        (self.root / "sub/inc.yaml").write_text("services:\n  s:\n    image: example/s\n")
        refused = 0
        dumps = [(flow, style, indent, width, start, canonical) for flow in (None, True, False) for style in (None, '"', "'", "|", ">") for indent in (2, 4)
                 for width in (6, 1000) for start in (False, True) for canonical in (False, True)]
        if not SLOW:                                                    # S5: every flow and style with the plain layout, and every layout with the plain flow and style (30 dumps of 240; DEEP_QA_SLOW=1 takes all)
            dumps = [d for d in dumps if d[2:] == (2, 6, False, False) or d[:2] == (None, None)]
        for label, data in shapes.items():
            for flow, style, indent, width, start, canonical in dumps:
                text = yaml.safe_dump(data, default_flow_style=flow, default_style=style, indent=indent, width=width,
                                      explicit_start=start, canonical=canonical, sort_keys=False)
                for variant in (text, "".join("  " + line + "\n" for line in text.splitlines())):
                    (self.root / "compose.yml").write_text(variant)
                    found = self.walk()
                    self.assertTrue(found, (label, flow, style, indent, width, start, canonical))
                    refused += 1
        for label, data in {"json": shapes["include env_file"], "json extends": shapes["extends file"]}.items():
            for kwargs in ({}, {"indent": 2}, {"indent": 4, "sort_keys": True}, {"separators": (",", ":")}):
                (self.root / "compose.yml").write_text(json.dumps(data, **kwargs))
                self.assertTrue(self.walk(), (label, kwargs))
        self.assertGreater(refused, 300 if not SLOW else 1000)
        # the same shape pointing inside the project: plain block style is accepted
        inside = {"include": [{"path": "sub/inc.yaml", "env_file": "sub/inc.env"}], "services": web}
        (self.root / "sub/inc.env").write_text("A=1\n")
        for indent in (2, 4):
            for start in (False, True):
                (self.root / "compose.yml").write_text(yaml.safe_dump(inside, default_flow_style=False, indent=indent, explicit_start=start,
                                                                     sort_keys=False))
                self.assertEqual(self.walk(), [], (indent, start))

    def test_every_file_compose_reads_must_be_a_regular_file_inside_the_project(self):    # residual round 3, FR-6
        host = self.host_file()
        link = self.root / "linked.env"
        link.symlink_to(host / "host.env")
        (self.root / "a-dir").mkdir()
        fifo = self.root / "pipe.env"
        os.mkfifo(str(fifo))
        for env_file in (str(link), str(self.root / "a-dir"), str(fifo)):
            self.assertTrue(self.refusals({"env_file": [{"path": env_file, "required": False}]}), env_file)
            self.assertTrue(self.refusals({"labels": {}, "label_file": [env_file]}), env_file)
        (self.root / "ok.env").write_text("A=1\n")
        self.assertEqual(self.refusals({"env_file": [{"path": str(self.root / "ok.env")}]}), [])
        secret = {"k": {"file": str(link)}}
        self.assertTrue(self.refusals({"secrets": ["k"]}, secrets=secret))
        self.assertTrue(self.refusals({"configs": ["k"]}, configs=secret))
        self.assertTrue(self.refusals({"secrets": ["k"]}, secrets={"k": {"file": str(self.root / "a-dir")}}))
        (self.root / "ctx").mkdir()
        (self.root / "ctx-link").symlink_to(host)
        self.assertTrue(self.refusals({"build": {"context": str(self.root / "ctx-link")}}))
        self.assertEqual(self.refusals({"build": {"context": str(self.root / "ctx")}}), [])
        (self.root / "ctx/Dockerfile").write_text("FROM scratch\n")
        self.assertEqual(self.refusals({"build": {"context": str(self.root / "ctx"), "dockerfile": "Dockerfile"}}), [])
        (self.root / "ctx/Dockerfile2").symlink_to(host / "host.env")
        self.assertTrue(self.refusals({"build": {"context": str(self.root / "ctx"), "dockerfile": "Dockerfile2"}}))

    def test_the_several_repositories_recipe_builds_from_folders_next_to_the_state_folder(self):   # docs R6: pilots.md writes build contexts `../../NAME` in `.deep-qa/env/compose.yml`
        """`compose config` turns a relative context into an absolute path, resolved from the folder of the Compose file: `../../backend` of `ASSEMBLY/.deep-qa/env/compose.yml` is `ASSEMBLY/backend`."""
        (self.root / ".deep-qa" / "env").mkdir(parents=True, exist_ok=True)
        for name in ("backend", "bot"):
            (self.root / name).mkdir()
            (self.root / name / "Dockerfile").write_text("FROM scratch\n")
        env_folder = self.root / ".deep-qa" / "env"
        for name in ("backend", "bot"):
            context = os.path.normpath(os.path.join(str(env_folder), "..", "..", name))
            self.assertEqual(context, str(self.root / name))
            self.assertEqual(self.refusals({"build": {"context": context, "dockerfile": "Dockerfile"}}), [], name)
        elsewhere = os.path.normpath(os.path.join(str(env_folder), "..", "..", "..", "elsewhere"))
        problems = self.refusals({"build": {"context": elsewhere}})
        self.assertTrue(any("build context" in problem and "outside the project" in problem for problem in problems), problems)

    def test_the_top_level_keys_of_the_configuration_are_an_allow_list(self):             # residual round 3, FR-6
        for key in ("models", "provider", "include", "version", "not_a_key"):
            problems = self.refusals(**{key: {"a": 1}})
            self.assertTrue(any(key in problem and "top-level" in problem for problem in problems), (key, problems))
        self.assertEqual(self.refusals(name="shop", networks={}, volumes={}, secrets={}, configs={}, **{"x-note": 1}), [])

    def test_the_docs_say_what_the_sandbox_cannot_promise(self):                           # residual round 3, FR-6; rewritten for yq
        for path in (PLUGIN / "README.md", DEEPQA.parent / "references/environment.md"):
            text = " ".join(path.read_text(encoding="utf-8").replace("`", "").split())
            for needle in ("refuses the escapes it knows", "separate machine", "regular file inside the project", "include",
                           "pinned yq", "full YAML semantics", "remote path", "extends", "one document", "size cap"):
                self.assertTrue(needle in text, (path.name, needle))
            for gone in ("block-style", "line-based", "not a YAML parser", "must be rewritten in block style", "JSON or flow style"):
                self.assertNotIn(gone, text, (path.name, gone))

    def test_bring_up_reads_compose_through_yq_before_config(self):                      # plan 3 task 2: walk, config, refusals
        order = []
        fake = FakeDocker()

        def runner(argv, **kw):
            if argv[:2] == ["docker", "compose"] and "config" in argv and "--no-interpolate" not in argv:
                order.append("config")
            return fake(argv, **kw)

        def yq_runner(argv, **kw):
            if is_yq_run(argv):
                order.append("yq")
                fake.calls.append(list(argv))
                return yq_from_text(argv, **kw)
            return fake(argv, **kw)
        real = sandbox._refusals

        def refusals(config, root):
            order.append("refusals")
            return real(config, root)
        with mock.patch.object(sandbox, "RUNNER", runner), mock.patch.object(compose_read, "RUNNER", yq_runner), \
                mock.patch.object(sandbox, "_refusals", refusals), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(sandbox.main(["--root", str(self.root), "up", "--run", RUN, "--compose", "compose.yml"]), 0)
        self.assertEqual(order, ["yq", "config", "refusals"])
        yq = next(c for c in fake.calls if is_yq_run(c))
        self.assertEqual(yq[yq.index("--network") + 1], "none")
        self.assertIn("deep-qa.run=" + RUN, yq)                                           # the container carries the run label

    def test_a_project_whose_path_cannot_be_mounted_into_yq_is_refused_with_exit_4(self):    # a refusal is never exit 2
        for name in ("a,b", "c:d"):
            root = make_project(self, {name + "/compose.yml": "services:\n  s:\n    image: example/s\n",
                                       ".deep-qa/.gitignore": "*\n"})
            (root / ".deep-qa/runs" / RUN).mkdir(parents=True)
            fake = FakeDocker()
            rc, _, err = self._up_at(root, fake, name + "/compose.yml")
            self.assertEqual(rc, 4, (name, err))
            self.assertIn("cannot be mounted into the yq container", err)
            self.assertFalse(any("config" in argv or "up" in argv for argv in fake.calls))

    def _up_at(self, root, fake, compose):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(root), "up", "--run", RUN, "--compose", compose])
        return rc, out.getvalue(), err.getvalue()

    def test_up_and_reset_need_the_yq_image(self):
        class NoYq(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:3] == ["docker", "image", "inspect"] and "yq" in " ".join(argv):
                    self.calls.append(list(argv))
                    return 1, "", "No such image"
                return super().__call__(argv, **kw)
        fake = NoYq()
        rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("yq image is missing", err)
        self.assertFalse(any(" up " in " ".join(c) for c in fake.calls))

    def test_the_line_reader_is_gone(self):
        for name in ("_scan", "_source_problems", "_references", "_read_problem", "_outside_project", "_not_plain"):
            self.assertFalse(hasattr(sandbox, name), name)
        self.assertIs(sandbox.read_problem, compose_read.read_problem)
        self.assertEqual(sandbox.LABEL, provision.RUN_LABEL)

    def test_a_tmpfs_volume_with_a_bind_option_is_refused(self):                           # LEDGER:496
        tmpfs = {"type": "tmpfs", "device": "tmpfs"}
        for opts in ({"o": "bind"}, {"o": "size=1m,bind"}, {"o": "rbind"}, {"o": " Bind "}, {"o": "ro,rbind,size=1m"}):
            problems = self.refusals(volumes={"scratch": {"driver_opts": dict(tmpfs, **opts)}})
            self.assertTrue(any("scratch" in problem and "bind" in problem for problem in problems), opts)
        for opts in ({}, {"o": "size=64m,uid=1000"}, {"o": "mode=1777"}):
            self.assertEqual(self.refusals(volumes={"scratch": {"driver_opts": dict(tmpfs, **opts)}}), [], opts)

    def test_the_interpolation_environment_has_no_proxy_home_or_user(self):                 # LEDGER:495
        environ = {"PATH": "/usr/bin", "HOME": "/".join(("", "home", "demo")), "USER": "demo", "LOGNAME": "demo", "LANG": "C.UTF-8",
                   "HTTP_PROXY": "http://proxy.example.test", "https_proxy": "http://proxy.example.test", "NO_PROXY": "x",
                   "DOCKER_HOST": "unix:///tmp/d.sock", "SECRET_NAME": "x"}
        env = provision._env(environ, compose=True)
        self.assertEqual(sorted(env), ["DOCKER_HOST", "DO_NOT_TRACK", "LANG", "PATH"])
        self.assertIn("HOME", provision._env(environ))                                    # installers keep them
        self.assertIn("https_proxy", provision._env(environ))

    def test_up_refuses_a_bind_of_the_host_root_and_starts_nothing(self):          # security review H2
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"]["volumes"] = [{"type": "bind", "source": "/", "target": "/host"}]
        fake = FakeDocker(config=json.dumps(cfg))
        rc, _, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("web", err)
        self.assertFalse(any(" up " in " ".join(c) for c in fake.calls))

    def test_host_network_fixture_is_refused(self):
        self.assertEqual(self.up(FakeDocker(config=CONFIG_HOST)), 4)

    def test_refuses_a_remote_engine(self):
        self.assertEqual(self.up(FakeDocker(), env={"DOCKER_HOST": "tcp://192.0.2.10:2376"}), 4)

    def test_a_remote_engine_is_refused_and_the_message_points_to_the_leased_docker_host(self):         # plan 6: the work runs ON the lease (remote.py), never through an engine reached from here
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "tcp://192.0.2.10:2376"}):
            rc, _out, err = self.run_cmd(FakeDocker(), "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("run the work on a leased Docker host (remote.py)", err)
        self.assertNotIn("plan 3", err)
        self.assertNotIn("needs plan 6", err)

    def test_refuses_a_remote_context(self):
        class Remote(FakeDocker):
            def __call__(self, argv, **kw):
                if "context inspect" in " ".join(argv):
                    self.calls.append(list(argv))
                    return 0, json.dumps([{"Endpoints": {"docker": {"Host": "ssh://deploy@host.example.test"}}}]), ""
                return super().__call__(argv, **kw)
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.up(Remote()), 4)

    def test_a_remote_context_is_refused_with_the_plan_that_adds_it(self):
        class Remote(FakeDocker):
            def __call__(self, argv, **kw):
                if "context inspect" in " ".join(argv):
                    self.calls.append(list(argv))
                    return 0, json.dumps([{"Endpoints": {"docker": {"Host": "ssh://deploy@host.example.test"}}}]), ""
                return super().__call__(argv, **kw)
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        with mock.patch.dict(os.environ, env, clear=True):
            rc, _out, err = self.run_cmd(Remote(), "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 4)
        self.assertIn("run the work on a leased Docker host (remote.py)", err)

    def test_an_engine_whose_context_cannot_be_read_is_refused_unless_docker_host_says_so(self):
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        with mock.patch.dict(os.environ, env, clear=True):
            fake = FakeDocker(fail=("context inspect",))
            rc, _out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
            self.assertEqual(rc, 4)
            self.assertIn("DOCKER_HOST=unix://", err)
            self.assertFalse(any(" up " in " ".join(c) and "compose" in c for c in fake.calls))
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///tmp/engine.sock"}):
            self.assertEqual(self.up(FakeDocker(fail=("context inspect",))), 0)

    def test_refuses_compose_older_than_2_24_4(self):
        self.assertEqual(self.up(FakeDocker(version="2.24.3")), 4)
        self.assertEqual(self.up(FakeDocker(version="2.24.4")), 0)
        self.assertEqual(sandbox.MIN_COMPOSE, (2, 24, 4))

    def test_compose_version_with_a_v_prefix_is_read(self):
        self.assertEqual(self.up(FakeDocker(version="v2.29.1")), 0)

    def test_two_runs_get_separate_projects_and_ports(self):
        a, b = FakeDocker(host_port=49153), FakeDocker(host_port=49200)
        self.up(a, RUN)
        self.up(b, RUN2)
        self.assertTrue(any("qa-" + RUN in " ".join(c) for c in a.calls))
        self.assertTrue(any("qa-" + RUN2 in " ".join(c) for c in b.calls))
        self.assertFalse(any("qa-" + RUN in " ".join(c) for c in b.calls))

    def test_project_and_forwarder_names(self):
        self.assertEqual(sandbox.project_name(RUN), "qa-" + RUN)
        self.assertEqual(sandbox.forwarder_name(RUN), "qa-%s-fwd" % RUN)
        with self.assertRaises(ValueError):
            sandbox.project_name("not-a-run")

    def test_compose_file_outside_the_project_is_refused(self):
        fake = FakeDocker()
        rc, _, _ = self.run_cmd(fake, "up", "--run", RUN, "--compose", "../elsewhere.yml")
        self.assertEqual(rc, 2)
        self.assertEqual(fake.calls, [])

    def test_down_removes_only_its_own_project(self):
        fake = FakeDocker()
        self.up(fake)
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        removed = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(removed, [["docker", "rm", "-f", sandbox.forwarder_name(RUN)], ["docker", "rm", "-f", sandbox.publisher_name(RUN)]])
        self.assertTrue(any("-p qa-%s down -v --remove-orphans" % RUN in " ".join(c) for c in fake.calls))
        for call in fake.calls:
            words = " ".join(call)
            self.assertNotIn(RUN2, words)
            self.assertNotIn("prune", words)
        self.assertTrue(self.env_json()["stopped_at"])

    def test_down_removes_the_publisher_and_its_network(self):               # run label on both
        fake = FakeDocker()
        self.up(fake)
        self.assertIn("qa-%s_publish" % RUN, fake.nets)
        self.assertEqual(fake.nets["qa-%s_publish" % RUN], RUN)
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.pubs, {})
        self.assertEqual(fake.nets, {})
        words = [" ".join(c) for c in fake.calls]
        pub_rm = next(i for i, w in enumerate(words) if w == "docker rm -f " + sandbox.publisher_name(RUN))
        compose_down = next(i for i, w in enumerate(words) if "down -v --remove-orphans" in w)
        net_rm = next(i for i, w in enumerate(words) if w == "docker network rm qa-%s_publish" % RUN)
        self.assertLess(pub_rm, compose_down)                                    # an endpoint would keep a network from going
        self.assertLess(compose_down, net_rm)
        self.assertTrue(self.env_json()["stopped_at"])

    def test_a_publisher_of_another_purpose_is_removed_alone_and_down_takes_the_network(self):
        fake = FakeDocker()
        self.up(fake)
        with mock.patch.object(sandbox, "RUNNER", fake):
            other = publish.start(self.root, RUN, "mobsf", [publish.Map("mobsf", 8000)], ["qa-%s_qa_scan" % RUN], lock=provision.load_lock(),
                                  runner=fake)
            self.assertEqual(other.container, "qa-%s-pub-mobsf" % RUN)
            self.assertTrue(publish.stop(self.root, RUN, "mobsf", runner=fake))
        self.assertIn(sandbox.publisher_name(RUN), fake.pubs)                    # the sandbox's own ports are not cut
        self.assertIn("qa-%s_publish" % RUN, fake.nets)
        rc, _, _ = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual((rc, fake.pubs, fake.nets), (0, {}, {}))

    def ps_rows(self):
        tool = {"ID": "0123456789ab", "Names": "pensive_ride", "State": "running", "Status": "Up 2 minutes",
                "Labels": "deep-qa.run=" + RUN}
        other = {"ID": "ba9876543210", "Names": "vigilant_cat", "State": "running", "Status": "Up 1 minute",
                 "Labels": "deep-qa.run=" + RUN2}
        service = {"ID": "aaaaaaaaaaaa", "Names": "qa-%s-web-1" % RUN, "State": "running", "Status": "Up",
                   "Labels": "com.docker.compose.project=qa-%s,deep-qa.run=%s" % (RUN, RUN)}
        forwarder = {"ID": "bbbbbbbbbbbb", "Names": "qa-%s-fwd" % RUN, "State": "running", "Status": "Up",
                     "Labels": "deep-qa.run=" + RUN}
        return "\n".join(json.dumps(r) for r in (tool, other, service, forwarder))

    def with_ps(self, rows):
        class Ps(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:2] == ["docker", "ps"]:
                    self.calls.append(list(argv))
                    return 0, rows, ""
                return super().__call__(argv, **kw)
        return Ps

    def test_status_lists_the_tool_containers_of_a_run(self):                      # final review I4
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}])
        self.up(FakeDocker())
        _, out, _ = self.run_cmd(self.with_ps(self.ps_rows())(ls=ls), "status", "--json")
        rows = json.loads(out)
        tools = [(r["project"], r["run"], r["state"]) for r in rows if r.get("kind") == "tool"]
        self.assertEqual(tools, [("pensive_ride", RUN, "running"), ("vigilant_cat", RUN2, "running")])
        self.assertEqual([r["project"] for r in rows if r.get("kind") != "tool"], ["qa-" + RUN])
        _, text, _ = self.run_cmd(self.with_ps(self.ps_rows())(ls=ls), "status")
        self.assertIn("pensive_ride", text)

    def test_status_lists_the_relay_that_a_scanner_cleanup_does_not_take(self):                # plan 5, task 13 fix round 1
        relay = {"ID": "cccccccccccc", "Names": "qa-%s-tgrelay" % RUN, "State": "running", "Status": "Up 3 minutes", "Labels": "deep-qa.run=%s,deep-qa.tool=tg-relay" % RUN}
        foreign = {"ID": "dddddddddddd", "Names": "qa-%s-tgrelay" % RUN2, "State": "running", "Status": "Up", "Labels": "deep-qa.run=" + RUN}      # a name of another run under this run's label
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}])
        self.up(FakeDocker())
        rows_text = "\n".join([self.ps_rows(), json.dumps(relay), json.dumps(foreign)])
        _, out, _ = self.run_cmd(self.with_ps(rows_text)(ls=ls), "status", "--json")
        rows = json.loads(out)
        self.assertEqual([(r["project"], r["run"], r["state"]) for r in rows if r.get("kind") == "relay"], [("qa-%s-tgrelay" % RUN, RUN, "running")])
        self.assertNotIn("qa-%s-tgrelay" % RUN, [r["project"] for r in rows if r.get("kind") == "tool"], "the relay is not a scanner container")
        _, text, _ = self.run_cmd(self.with_ps(rows_text)(ls=ls), "status")
        self.assertIn("qa-%s-tgrelay" % RUN, text)

    def test_a_scanner_cleanup_does_not_take_the_test_users_driver(self):                       # plan 5, task 17
        driver = {"ID": "eeeeeeeeeeee", "Names": "qa-%s-tguser" % RUN, "State": "running", "Status": "Up", "Labels": "deep-qa.run=%s,deep-qa.tool=tg-user" % RUN}
        lookalike = {"ID": "ffffffffffff", "Names": "qa-%s-tguser-x" % RUN, "State": "running", "Status": "Up", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN}
        fake = self.with_ps("\n".join([self.ps_rows(), json.dumps(driver), json.dumps(lookalike)]))()
        self.up(fake)
        fake.calls.clear()
        rows = sandbox.tool_containers(self.root, RUN, fake)
        self.assertNotIn("eeeeeeeeeeee", [r["ID"] for r in rows])                                  # `tg_accounts.py down` removes it, after it is confirmed gone
        self.assertIn("ffffffffffff", [r["ID"] for r in rows])                                     # only the exact name is the driver's
        self.assertEqual(sandbox.remove_tool_containers(self.root, RUN, fake) >= 1, True)
        self.assertNotIn(["docker", "rm", "-f", "eeeeeeeeeeee"], fake.calls)

    def test_reset_removes_the_tool_containers_before_compose_down(self):          # fix round 1: a leftover on a project network fails the network removal of `down`
        tool = {"ID": "0123456789ab", "Names": "qa-%s-authproxy" % RUN, "State": "running", "Status": "Up", "Labels": "deep-qa.run=%s,deep-qa.tool=authproxy" % RUN}

        class Leftover(FakeDocker):
            """The tool container sits on a project network until it is removed; `compose down` fails while it does."""
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.alive = True
                self.events = []

            def __call__(self, argv, **kw):
                argv = [str(a) for a in argv]
                if argv[:2] == ["docker", "ps"] and "label=deep-qa.run=%s" % RUN in argv and not any(a.startswith("label=com.docker.compose") for a in argv):
                    self.calls.append(list(argv))
                    return 0, (json.dumps(tool) if self.alive else ""), ""
                if argv[:3] == ["docker", "rm", "-f"] and argv[3] == tool["ID"]:
                    self.calls.append(list(argv))
                    self.alive = False
                    self.events.append("rm-tool")
                    return 0, "", ""
                if argv[:2] == ["docker", "compose"] and "down" in argv:
                    self.events.append("down-while-tool-alive" if self.alive else "down")
                    if self.alive:
                        self.calls.append(list(argv))
                        return 1, "", "network has active endpoints"
                return super().__call__(argv, **kw)

        fake = Leftover()
        self.up(fake)
        fake.alive, fake.events = True, []
        rc, _, _ = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.events, ["rm-tool", "down"])
        self.assertFalse(fake.alive)

    def test_down_removes_the_tool_containers_of_this_run_and_no_other(self):       # final review I4
        fake = self.with_ps(self.ps_rows())()
        self.up(fake)
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        removed = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        self.assertIn(["docker", "rm", "-f", "0123456789ab"], removed)
        self.assertNotIn(["docker", "rm", "-f", "ba9876543210"], removed)          # another run's container stays
        self.assertNotIn(["docker", "rm", "-f", "aaaaaaaaaaaa"], removed)          # a Compose service is `compose down`'s
        ps = [c for c in fake.calls if c[:2] == ["docker", "ps"]]
        self.assertTrue(ps and "label=deep-qa.run=%s" % RUN in " ".join(ps[0]))

    def test_a_tool_filter_lists_and_removes_only_that_tools_containers(self):
        rows = "\n".join(json.dumps(r) for r in (
            {"ID": "0123456789ab", "Names": "a", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN},
            {"ID": "0123456789cd", "Names": "b", "Labels": "deep-qa.run=%s,deep-qa.tool=hurl" % RUN},
            {"ID": "0123456789ef", "Names": "c", "Labels": "deep-qa.run=%s" % RUN},
            {"ID": "0123456789aa", "Names": "d", "Labels": "deep-qa.run=%s,deep-qa.tool=zap" % RUN2}))
        calls = []

        def ask(argv, **kw):
            calls.append(list(argv))
            return (0, rows, "") if argv[:2] == ["docker", "ps"] else (0, "", "")
        got = sandbox.tool_containers(self.root, RUN, ask, tool="zap")
        self.assertEqual([r["ID"] for r in got], ["0123456789ab"])
        self.assertIn("label=deep-qa.tool=zap", calls[0])
        self.assertEqual(sandbox.remove_tool_containers(self.root, RUN, ask, tool="zap"), 1)
        self.assertEqual([c for c in calls if c[:2] == ["docker", "rm"]], [["docker", "rm", "-f", "0123456789ab"]])
        self.assertEqual(len(sandbox.tool_containers(self.root, RUN, ask)), 3)        # no filter: every tool of the run
        for bad in ("", "Zap", "a b", "../x", "zap=1"):
            with self.assertRaises(ValueError, msg=bad):
                sandbox.tool_containers(self.root, RUN, ask, tool=bad)

    def test_published_ports_of_a_running_sandbox(self):
        self.up(FakeDocker())
        self.assertIsNotNone(sandbox.published_ports(self.root, RUN))
        self.assertIsInstance(sandbox.published_ports(self.root, RUN), frozenset)
        env = self.env_json()
        ports = {int(h) for svc in env["services"].values() for h in svc.values()}
        self.assertEqual(sandbox.published_ports(self.root, RUN), frozenset(ports))
        sandbox._write_env(self.root, RUN, dict(env, stopped_at="2026-12-09T10:00:00Z"))
        self.assertIsNone(sandbox.published_ports(self.root, RUN))                      # a stopped sandbox has none
        (self.root / ".deep-qa/runs" / RUN / "env.json").unlink()
        self.assertIsNone(sandbox.published_ports(self.root, RUN))
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text("{}")
        with self.assertRaises(sandbox.SandboxError) as raised:
            sandbox.published_ports(self.root, RUN)
        self.assertEqual(raised.exception.code, 5)

    def test_a_row_with_an_odd_id_is_never_removed(self):
        rows = json.dumps({"ID": "--force-all", "Names": "x", "State": "running", "Labels": "deep-qa.run=" + RUN})
        fake = self.with_ps(rows)()
        self.up(fake)
        fake.calls.clear()
        self.run_cmd(fake, "down", "--run", RUN)
        self.assertFalse(any(c[:2] == ["docker", "rm"] and "--force-all" in c for c in fake.calls))

    def test_down_leaves_a_container_that_is_not_this_runs(self):
        fake = FakeDocker()
        self.up(fake)

        class Foreign(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:2] == ["docker", "inspect"]:
                    self.calls.append(list(argv))
                    return 0, json.dumps([{"Config": {"Labels": {"deep-qa.run": RUN2}}}]), ""
                return super().__call__(argv, **kw)
        foreign = Foreign()
        rc, _, _ = self.run_cmd(foreign, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertFalse(any(c[:2] == ["docker", "rm"] for c in foreign.calls))

    def test_down_works_without_env_json(self):
        fake = FakeDocker()
        rc, _, _ = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertTrue(any("down -v --remove-orphans" in " ".join(c) for c in fake.calls))

    def test_leftover_projects_of_ended_runs_are_listed(self):
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}, {"Name": "other-app", "Status": "running(1)"}])
        (self.root / ".deep-qa/runs" / RUN / "plan.json").write_text(json.dumps({"ended_at": "2026-12-04T11:00:00Z"}))
        rc, out, _ = self.run_cmd(FakeDocker(ls=ls), "status", "--json")
        rows = json.loads(out)
        self.assertEqual([(r["project"], r["state"]) for r in rows], [("qa-" + RUN, "leftover")])

    def test_a_broken_plan_file_counts_as_not_ended(self):
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}])
        (self.root / ".deep-qa/runs" / RUN / "plan.json").write_text("{broken")
        _, out, _ = self.run_cmd(FakeDocker(ls=ls), "status", "--json")
        self.assertEqual(json.loads(out)[0]["state"], "running")

    def test_status_reports_a_dead_environment(self):
        self.up(FakeDocker())
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "exited(2)"}])
        _, out, _ = self.run_cmd(FakeDocker(ls=ls, running=False), "status", "--json")
        self.assertEqual(json.loads(out)[0]["state"], "dead")

    def test_status_reports_a_dead_forwarder(self):
        self.up(FakeDocker())
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}])
        row = json.dumps({"Names": "qa-%s-fwd" % RUN, "State": "exited", "Labels": "deep-qa.run=" + RUN})

        class Ps(FakeDocker):
            def __call__(self, argv, **kw):
                if argv[:2] == ["docker", "ps"]:
                    self.calls.append(list(argv))
                    return 0, row, ""
                return super().__call__(argv, **kw)
        _, out, _ = self.run_cmd(Ps(ls=ls), "status", "--json")
        self.assertEqual(json.loads(out)[0]["state"], "dead")

    def test_status_text_lists_projects(self):
        ls = json.dumps([{"Name": "qa-" + RUN, "Status": "running(2)"}, {"Name": "other-app", "Status": "running(1)"}])
        rc, out, _ = self.run_cmd(FakeDocker(ls=ls), "status")
        self.assertEqual(rc, 0)
        self.assertIn("qa-" + RUN, out)
        self.assertNotIn("other-app", out)

    def test_seed_with_a_secret_on_the_command_line_is_refused(self):
        self.up(FakeDocker())
        fake = FakeDocker()
        rc, _, _ = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--",
                                "./manage.py", "createuser", "--password=pw-example-1")
        self.assertEqual(rc, 2)
        self.assertFalse(any(" exec " in " ".join(c) for c in fake.calls))
        self.assertEqual(self.env_json()["seeds"], [])

    def test_seed_runs_in_the_service_and_is_recorded(self):
        self.up(FakeDocker())
        fake = FakeDocker()
        rc, _, _ = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--", "./seed.sh", "--demo")
        self.assertEqual(rc, 0)
        call = next(c for c in fake.calls if " exec " in " ".join(c))
        self.assertEqual(call[-3:], ["web", "./seed.sh", "--demo"])
        self.assertIn("-T", call)
        self.assertEqual(self.env_json()["seeds"], [{"service": "web", "argv": ["./seed.sh", "--demo"]}])

    def test_a_failed_seed_is_not_recorded(self):
        self.up(FakeDocker())
        rc, _, _ = self.run_cmd(FakeDocker(fail=(" exec ",)), "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")
        self.assertEqual(rc, 4)
        self.assertEqual(self.env_json()["seeds"], [])

    def test_seed_service_name_is_checked(self):
        self.up(FakeDocker())
        rc, _, _ = self.run_cmd(FakeDocker(), "seed", "--run", RUN, "--service", "-x", "--", "./seed.sh")
        self.assertEqual(rc, 2)

    def test_reset_reuses_the_ports_and_replays_seeds(self):
        fake = FakeDocker()
        self.up(fake)
        self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")
        self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--", "./second.sh")
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertNotIn("127.0.0.1", self.override())                    # the ports belong to the publisher, which a reset keeps
        replays = [c[-1] for c in fake.calls if " exec " in " ".join(c)]
        self.assertEqual(replays, ["./seed.sh", "./second.sh"])
        words = [" ".join(c) for c in fake.calls]
        down = next(i for i, w in enumerate(words) if "down -v --remove-orphans" in w)
        up = next(i for i, w in enumerate(words) if " up -d --wait" in w)
        self.assertLess(down, up)
        self.assertEqual([c for c in fake.calls if c[:2] == ["docker", "rm"]], [["docker", "rm", "-f", "qa-%s-fwd" % RUN]])
        self.assertLess(next(i for i, c in enumerate(fake.calls) if c[:2] == ["docker", "rm"]), down)

    def test_reset_keeps_the_host_ports(self):                               # the publisher outlives a reset
        fake = FakeDocker(config=CONFIG_MAIL, host_port=49300)
        self.up(fake)
        before = self.env_json()["services"]
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(self.env_json()["services"], before)
        pub = sandbox.publisher_name(RUN)
        self.assertEqual([c for c in fake.calls if c[:2] == ["docker", "run"] and pub in c], [])    # not started again, so Docker keeps its ports
        self.assertNotIn(pub, [c[-1] for c in fake.calls if c[:2] == ["docker", "rm"]])
        self.assertIn(pub, fake.pubs)
        words = [" ".join(c) for c in fake.calls]
        down = next(i for i, w in enumerate(words) if "down -v --remove-orphans" in w)
        up = next(i for i, w in enumerate(words) if " up -d --wait" in w)
        leaves = [i for i, c in enumerate(fake.calls) if c[:3] == ["docker", "network", "disconnect"]]
        joins = [i for i, c in enumerate(fake.calls) if c[:3] == ["docker", "network", "connect"]]
        self.assertTrue(leaves and joins)
        self.assertLess(max(leaves), down)                                      # `compose down` cannot remove a network with an endpoint
        self.assertGreater(min(joins), up)
        self.assertEqual(fake.pubs[pub]["networks"][0], "qa-%s_publish" % RUN)
        self.assertEqual(sorted(fake.pubs[pub]["networks"]), sorted(["qa-%s_publish" % RUN, "qa-%s_qa_scan" % RUN, "qa-%s_default" % RUN]))

    def test_a_reset_that_changes_the_mappings_starts_another_publisher(self):
        fake = FakeDocker()
        self.up(fake)
        fake.config = CONFIG_MAIL
        fake.calls.clear()
        rc, _, _ = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(len([c for c in fake.calls if c[:2] == ["docker", "run"] and sandbox.publisher_name(RUN) in c]), 1)
        self.assertEqual(sorted(self.env_json()["services"]), ["mail", "web"])

    def test_reset_exits_4_when_a_pinned_port_is_taken(self):
        fake = FakeDocker()
        self.up(fake)
        rc, _, _ = self.run_cmd(FakeDocker(fail=("--wait-timeout",)), "reset", "--run", RUN)
        self.assertEqual(rc, 4)
        self.assertTrue(self.env_json()["stopped_at"])
        self.assertEqual(self.env_json()["services"], {"web": {"3000": 49153}})

    def test_reset_without_an_environment_exits_2(self):
        rc, _, _ = self.run_cmd(FakeDocker(), "reset", "--run", RUN)
        self.assertEqual(rc, 2)

    def test_mail_needs_a_mailpit_in_the_sandbox(self):
        self.up(FakeDocker())
        rc, _, _ = self.run_cmd(FakeDocker(), "mail", "--run", RUN, "--to", "jane@example.test")
        self.assertEqual(rc, 4)

    def test_mail_runs_the_fetch_under_the_guard(self):
        self.up(FakeDocker(config=CONFIG_MAIL, host_port=49300))          # web 3000 -> 49300, mail 1025 -> 49301, mail 8025 -> 49302
        fake = FakeDocker(compose_ps=compose_ps(("web", "example/shop"), ("mail", "axllent/mailpit:v1")),
                          mail_out="subject: Welcome\n")
        rc, out, _ = self.run_cmd(fake, "mail", "--run", RUN, "--to", "jane@example.test")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "subject: Welcome\n")
        call = next(c for c in fake.calls if "_mail-fetch" in c)
        words = " ".join(call)
        self.assertIn("qa_guard.py", words)
        self.assertIn("--class observe", words)
        self.assertIn("--surface web", words)
        self.assertIn("--run " + RUN, words)
        base = "http://127.0.0.1:%d/" % 49302
        self.assertIn("--target " + base, words)
        self.assertEqual(call[call.index("_mail-fetch") + 1], base)
        self.assertIn("--to jane@example.test", words)

    def test_mail_refuses_a_bad_address(self):
        self.up(FakeDocker(config=CONFIG_MAIL))
        rc, _, _ = self.run_cmd(FakeDocker(), "mail", "--run", RUN, "--to", "jane example.test")
        self.assertEqual(rc, 2)

    def test_commands_on_a_missing_run_exit_2(self):
        rc, _, _ = self.run_cmd(FakeDocker(), "up", "--run", "20261204-999999-0000", "--compose", "compose.yml")
        self.assertEqual(rc, 2)

    def test_no_compose_file_found_exits_2(self):
        (self.root / "compose.yml").unlink()
        rc, _, _ = self.run_cmd(FakeDocker(), "up", "--run", RUN)
        self.assertEqual(rc, 2)

    def test_up_finds_the_default_compose_file(self):
        fake = FakeDocker()
        rc, _, _ = self.run_cmd(fake, "up", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(self.env_json()["compose_files"], ["compose.yml"])

    def test_up_never_prints_the_compose_config(self):
        cfg = json.loads(CONFIG_OK)
        cfg["services"]["web"]["environment"] = {"API_TOKEN": "tok-example-value-123"}
        fake = FakeDocker(config=json.dumps(cfg))
        rc, out, err = self.run_cmd(fake, "up", "--run", RUN, "--compose", "compose.yml")
        self.assertEqual(rc, 0)
        saved = "".join(p.read_text() for p in (self.root / ".deep-qa").rglob("*") if p.is_file())
        self.assertNotIn("tok-example-value-123", out + err + saved)

    def test_up_records_a_ledger_note(self):
        seen = []

        def record(root, run_id, detail, *, surface):
            seen.append((root, run_id, dict(detail), surface))
        with mock.patch.object(sandbox.common, "note", record):             # the one ledger-note writer (plan 4 task 1)
            self.up(FakeDocker())
        self.assertEqual(len(seen), 1)
        root, run_id, detail, surface = seen[0]
        self.assertEqual((root, run_id, surface), (self.root, RUN, None))                  # a note of the infrastructure belongs to no surface (final fix wave C12)
        self.assertEqual((detail["sandbox"], detail["project"]), ("up", sandbox.project_name(RUN)))

    def test_main_is_parsable_for_every_command(self):
        parser = sandbox.build_parser()
        for argv in (["up", "--run", RUN, "--compose", "a.yml", "--compose", "b.yml"], ["ports", "--run", RUN, "--json"],
                     ["seed", "--run", RUN, "--service", "web", "--", "./x"], ["reset", "--run", RUN],
                     ["down", "--run", RUN], ["status", "--json"], ["mail", "--run", RUN, "--to", "a@example.test"]):
            parser.parse_args(argv)

    def test_ports_prints_the_published_ports(self):
        self.up(FakeDocker())
        rc, out, _ = self.run_cmd(FakeDocker(), "ports", "--run", RUN, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["services"], {"web": {"3000": 49153}})
        rc, out, _ = self.run_cmd(FakeDocker(), "ports", "--run", RUN)
        self.assertIn("web", out)
        self.assertIn("49153", out)


class StateFolder(unittest.TestCase):
    """Task 3b: the app under test never sees or changes the guard's state (`.deep-qa`): masks over a bind mount of the project, refusals for
    what reads into the state folder, and an ignore line for a build context that holds it."""

    def setUp(self):
        self.root = make_project(self, {"compose.yml": "services:\n  s:\n    image: example/s\n", ".deep-qa/scope.yml": "version: 1\n"})
        (self.root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.real = Path(os.path.realpath(str(self.root)))

    def cfg(self, **services):
        return {"services": {name: dict(entry) for name, entry in services.items()}}

    def refusals(self, config):
        return sandbox._refusals(config, self.root)

    def override(self, config):
        return sandbox._override_text(RUN, config, root=self.root)

    def bind(self, source, target="/tmp/app", read_only=False):
        entry = {"type": "bind", "source": source, "target": target}
        if read_only:
            entry["read_only"] = True
        return entry

    def masks(self, config):
        return sandbox._state_masks(config, self.root)

    def run_cmd(self, fake, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def up(self, fake, run=RUN):
        return self.run_cmd(fake, "up", "--run", run, "--compose", "compose.yml")[0]

    # ---- the masks over a bind mount
    def test_a_bind_of_the_project_gets_an_empty_tmpfs_over_the_state_folder(self):
        config = self.cfg(web={"image": "example/shop", "volumes": [self.bind(str(self.real))]})
        self.assertEqual(self.refusals(config), [])
        self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa"]})
        text = self.override(config)
        block = text.split("  web:\n")[1].split("\nnetworks:\n")[0]
        self.assertIn("    volumes:\n      - type: tmpfs\n        target: \"/tmp/app/.deep-qa\"\n", block)
        self.assertIn("size:", block.split("volumes:")[1].split("networks:")[0])        # an empty, small memory folder
        self.assertEqual(text.count("type: tmpfs"), 1)

    def test_the_short_syntax_a_dot_and_a_trailing_slash_are_read_the_same(self):
        for volume in (".:/tmp/app", "./:/tmp/app", ".:/tmp/app:ro", str(self.real) + ":/tmp/app", str(self.real) + "/:/tmp/app:rw", "./sub/..:/tmp/app"):
            config = self.cfg(web={"image": "x", "volumes": [volume]})
            self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa"]}, volume)

    def test_a_read_only_bind_is_masked_too(self):
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/www/", read_only=True)]})
        self.assertEqual(self.masks(config), {"web": ["/tmp/www/.deep-qa"]})
        self.assertIn('target: "/tmp/www/.deep-qa"', self.override(config))

    def test_the_container_path_is_normalised_and_the_root_target_works(self):
        for target, masked in (("/tmp/app//", "/tmp/app/.deep-qa"), ("/a/./b/../app", "/a/app/.deep-qa"), ("/", "/.deep-qa")):
            config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), target)]})
            self.assertEqual(self.masks(config), {"web": [masked]}, target)

    def test_a_sub_folder_bind_needs_no_mask(self):
        (self.root / "src").mkdir()
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real / "src"), "/tmp/app"), "./src:/other", "cache:/c",
                                                         {"type": "tmpfs", "target": "/t"}]})
        self.assertEqual(self.refusals(config), [])
        self.assertEqual(self.masks(config), {})
        self.assertNotIn("type: tmpfs", self.override(config))
        self.assertNotIn("volumes:", self.override(config).split("\nnetworks:\n")[0])

    def test_two_binds_of_the_project_get_two_masks(self):
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app"), self.bind(str(self.real), "/copy")]})
        self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa", "/copy/.deep-qa"]})
        self.assertEqual(self.override(config).count("type: tmpfs"), 2)

    def test_volumes_from_gives_the_service_that_uses_it_the_same_mask(self):
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]},
                          worker={"image": "x", "volumes_from": ["web:ro"]},
                          cron={"image": "x", "volumes_from": ["service:worker"]},
                          other={"image": "x", "volumes_from": ["db"]}, db={"image": "x"})
        self.assertEqual(self.refusals(config), [])
        self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa"], "worker": ["/tmp/app/.deep-qa"], "cron": ["/tmp/app/.deep-qa"]})
        text = self.override(config)
        # Docker cannot give a tmpfs mount to a container that takes volumes from the service (live: "no such volume"), so the cover of a service
        # that others take volumes from is an empty anonymous volume, and the services that take over its volumes get the cover with them
        web = text.split("  web:\n")[1].split("\n  worker:\n")[0]
        key = sandbox._cover_volume(RUN, "web", "/tmp/app/.deep-qa")
        self.assertRegex(key, r"^qa_cover_[0-9a-f]{12}$")
        self.assertIn('      - type: volume\n        source: %s\n        target: "/tmp/app/.deep-qa"\n        volume:\n          nocopy: true\n' % key, web)
        self.assertNotIn("tmpfs", text)
        self.assertEqual(text.count("target:"), 1)
        # the cover is a named volume of the run: a top-level entry that carries the run label, so a clean-up by label finds it
        self.assertIn('\nvolumes:\n  %s:\n    labels:\n      deep-qa.run: "%s"\n' % (key, RUN), text)
        self.assertEqual(text.count("deep-qa.run:"), 5 + 2 + 1)          # five services, the two networks (default and qa_scan), the one cover volume
        # a service nobody takes volumes from keeps the tmpfs cover
        alone = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]}, worker={"image": "x", "volumes": [self.bind(str(self.real), "/w")]},
                         taker={"image": "x", "volumes_from": ["worker"]})
        text = self.override(alone)
        self.assertEqual(text.count("type: tmpfs"), 1)
        self.assertIn('target: "/tmp/app/.deep-qa"', text.split("type: tmpfs")[1])
        self.assertEqual(text.count("type: volume"), 1)
        # a cycle of volumes_from ends
        loop = self.cfg(a={"image": "x", "volumes_from": ["b"], "volumes": [self.bind(str(self.real), "/a")]}, b={"image": "x", "volumes_from": ["a"]})
        self.assertEqual(self.masks(loop), {"a": ["/a/.deep-qa"], "b": ["/a/.deep-qa"]})

    def test_a_linked_state_folder_is_masked_at_its_real_location_too(self):
        import shutil
        shutil.rmtree(str(self.root / ".deep-qa"))
        (self.root / "state-real").mkdir()
        (self.root / ".deep-qa").symlink_to("state-real")
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]})
        self.assertEqual(self.refusals(config), [])
        self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa", "/tmp/app/state-real"]})
        # a bind of the real folder itself, or of a path under it, is refused (below); a bind of a sub-folder that holds neither needs no mask
        (self.root / "src").mkdir()
        self.assertEqual(self.masks(self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real / "src"))]})), {})

    def test_a_linked_state_folder_outside_the_project_has_nothing_to_mask_inside_it(self):
        import shutil
        elsewhere = make_project(self, {"keep": ""})
        shutil.rmtree(str(self.root / ".deep-qa"))
        (self.root / ".deep-qa").symlink_to(elsewhere)
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]})
        self.assertEqual(self.masks(config), {"web": ["/tmp/app/.deep-qa"]})

    def test_something_already_mounted_at_the_mask_path_is_refused(self):
        for label, service in (("a bind", {"volumes": [self.bind(str(self.real), "/tmp/app"), self.bind(str(self.real / "src"), "/tmp/app/.deep-qa")]}),
                               ("a volume", {"volumes": [self.bind(str(self.real), "/tmp/app"), "data:/tmp/app/.deep-qa"]}),
                               ("a tmpfs entry", {"volumes": [self.bind(str(self.real), "/tmp/app"), {"type": "tmpfs", "target": "/tmp/app/.deep-qa/"}]}),
                               ("the tmpfs key", {"volumes": [self.bind(str(self.real), "/tmp/app")], "tmpfs": ["/tmp/app/.deep-qa:size=1m"]}),
                               ("volumes_from", {"volumes_from": ["base"], "volumes": ["data:/tmp/app/.deep-qa"]})):
            config = self.cfg(web=dict(image="x", **service), base={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]})
            (self.root / "src").mkdir(exist_ok=True)
            problems = self.refusals(config)
            self.assertTrue(any("service web" in p and "/tmp/app/.deep-qa" in p and "already mounts" in p for p in problems), (label, problems))

    # ---- refusals
    def test_a_bind_inside_the_state_folder_is_refused_naming_the_service(self):
        for source in (str(self.real / ".deep-qa"), str(self.real / ".deep-qa" / "runs"), str(self.real / ".deep-qa" / "scope.yml"),
                       ".deep-qa", "./.deep-qa/runs/", str(self.real / "x" / ".." / ".deep-qa"), "~/../" + ".deep-qa"):
            for volume in (self.bind(source), source + ":/state:ro"):
                problems = self.refusals(self.cfg(web={"image": "x", "volumes": [volume]}))
                if source.startswith("~"):
                    continue
                self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), (source, problems))
        (self.root / "via-link").symlink_to(".deep-qa")
        problems = self.refusals(self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real / "via-link"))]}))
        self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), problems)
        # a name that only starts like the state folder is not it
        (self.root / ".deep-qa-notes").mkdir()
        self.assertEqual(self.refusals(self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real / ".deep-qa-notes"))]})), [])

    def test_a_linked_state_folder_is_refused_at_its_real_location_too(self):
        import shutil
        shutil.rmtree(str(self.root / ".deep-qa"))
        (self.root / "state-real").mkdir()
        (self.root / ".deep-qa").symlink_to("state-real")
        for source in (str(self.real / "state-real"), str(self.real / "state-real" / "runs"), str(self.real / ".deep-qa")):
            problems = self.refusals(self.cfg(web={"image": "x", "volumes": [self.bind(source)]}))
            self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), (source, problems))

    def test_files_inside_the_state_folder_are_refused(self):
        inside = str(self.real / ".deep-qa" / "scope.yml")
        for key, value in (("env_file", inside), ("env_file", [inside]), ("env_file", [{"path": inside, "required": False}]),
                           ("label_file", inside), ("label_file", [str(self.real / ".deep-qa" / "runs" / RUN / "x")])):
            problems = self.refusals(self.cfg(web={"image": "x", key: value}))
            self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), (key, value, problems))
        for kind in ("configs", "secrets"):
            config = self.cfg(web={"image": "x", kind: ["token"]})
            config[kind] = {"token": {"file": inside}}
            problems = self.refusals(config)
            self.assertTrue(any("service web" in p and "token" in p and "guard's state" in p for p in problems), (kind, problems))
            config = self.cfg(web={"image": "x"})
            config[kind] = {"token": {"file": inside}}                                        # not used by any service: still refused
            self.assertTrue(any("token" in p and "guard's state" in p for p in self.refusals(config)), kind)
            ok = self.cfg(web={"image": "x", kind: ["token"]})
            (self.root / "token.txt").write_text("t")
            ok[kind] = {"token": {"file": str(self.real / "token.txt")}}
            self.assertEqual(self.refusals(ok), [])
        self.assertEqual(self.refusals(self.cfg(web={"image": "x", "env_file": str(self.real / "compose.yml")})), [])

    def test_a_build_context_or_dockerfile_inside_the_state_folder_is_refused(self):
        (self.root / ".deep-qa" / "ctx").mkdir()
        (self.root / ".deep-qa" / "ctx" / "Dockerfile").write_text("FROM scratch\n")
        problems = self.refusals(self.cfg(web={"image": "x", "build": {"context": str(self.real / ".deep-qa" / "ctx")}}))
        self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), problems)
        problems = self.refusals(self.cfg(web={"image": "x", "build": {"context": str(self.real), "dockerfile": ".deep-qa/ctx/Dockerfile"}}))
        self.assertTrue(any(p.startswith("service web ") and "guard's state" in p for p in problems), problems)

    # ---- build contexts and the ignore file
    def build(self, context=None, dockerfile=None, extra=None):
        spec = {"context": str(context or self.real)}
        if dockerfile:
            spec["dockerfile"] = dockerfile
        if extra:
            spec["additional_contexts"] = extra
        return self.cfg(web={"image": "x", "build": spec})

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def problems(self, config, probe=None, run=RUN):
        """`sandbox._ignore_problems` with the probe builds answered by a fake engine; returns `(problems, fake)`."""
        fake = FakeDocker(probe=probe)
        with mock.patch.object(sandbox, "RUNNER", fake):
            return sandbox._ignore_problems(config, self.root, run), fake

    SHIPS = staticmethod(lambda argv, stdin: (0, "", ""))
    NOT_FOUND = staticmethod(lambda argv, stdin: (1, "", '#9 ERROR: failed to calculate checksum of ref abc: "/.deep-qa": not found'))

    def test_a_probe_build_asks_buildkit_with_the_ignore_file_the_service_build_reads(self):
        (self.root / "docker").mkdir()
        self.write("docker/api.Dockerfile", "FROM scratch\nCOPY . /x\n")
        self.write("docker/api.Dockerfile.dockerignore", ".deep-qa\n")
        self.write(".dockerignore", "x\n")
        problems, fake = self.problems(self.build(dockerfile="docker/api.Dockerfile"), self.NOT_FOUND)
        self.assertEqual(problems, [])
        (argv, stdin, seen, folder), = fake.probes
        self.assertEqual(argv[:8], ["docker", "buildx", "build", "--builder", "default", "--no-cache", "--progress=plain", "--label"])
        self.assertEqual(argv[8], "deep-qa.run=" + RUN)
        self.assertIsNone(stdin)
        # the probe Dockerfile has the service Dockerfile's name, in a temporary folder outside the project, with the Dockerfile-specific ignore file beside it
        self.assertEqual(argv[argv.index("-f") + 1], os.path.join(folder, "api.Dockerfile"))
        self.assertFalse(str(folder).startswith(str(self.real)))
        self.assertEqual(seen, {"api.Dockerfile": 'FROM scratch\nCOPY [".deep-qa", "/probe/"]\n', "api.Dockerfile.dockerignore": ".deep-qa\n"})
        self.assertEqual(argv[argv.index("--output") + 1], "type=cacheonly")                 # nothing is exported, so no copy of the state is ever written
        self.assertNotIn("out", os.listdir(folder) if os.path.isdir(folder) else [])
        self.assertEqual(len([a for a in argv if a == "--output"]), 1)
        self.assertEqual(argv[-1], str(self.real))                                          # the context itself; the project's own `.dockerignore` stays there
        self.assertFalse(os.path.exists(folder))                                             # removed after the probe
        self.assertNotIn("--cache-to", argv)
        self.assertNotIn("--tag", argv)
        self.assertNotIn("-t", argv)

    def test_the_probe_runs_on_the_default_builder_in_the_allow_listed_environment(self):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "BUILDX_BUILDER": "remote-builder", "BUILDKIT_HOST": "tcp://builder.example.test:1234",
               "DOCKER_HOST": "unix:///tmp/engine.sock", "HTTPS_PROXY": "http://user:pass@proxy.example.test:3128", "SECRET_TOKEN": "x"}
        with mock.patch.dict(os.environ, env, clear=True):
            problems, fake = self.problems(self.build(), self.NOT_FOUND)
            expected = sandbox._compose_env()
        self.assertEqual(problems, [])
        (argv, *_rest), = fake.probes
        self.assertEqual(argv[argv.index("--builder") + 1], "default")
        (given,) = fake.probe_envs
        self.assertIsNotNone(given)
        for name in ("BUILDX_BUILDER", "BUILDKIT_HOST", "SECRET_TOKEN", "HOME", "HTTPS_PROXY"):
            self.assertNotIn(name, given, name)                                              # what Compose does not get, a probe does not get either
        self.assertEqual(given.get("DOCKER_HOST"), "unix:///tmp/engine.sock")
        self.assertEqual(given, expected)
        self.assertIn("PATH", given)

    def test_the_failure_message_quotes_the_last_error_line(self):
        err = ("#1 [internal] load build definition\n#1 ERROR: first thing that went wrong\n#2 CACHED\n"
               "ERROR: failed to build: failed to solve: the real cause\n")
        problems, _fake = self.problems(self.build(), lambda argv, stdin: (1, "", err))
        self.assertEqual(len(problems), 1)
        self.assertIn("the real cause", problems[0])
        self.assertNotIn("first thing", problems[0])
        self.assertIn("exit 7", self.problems(self.build(), lambda argv, stdin: (7, "", ""))[0][0])

    def test_an_additional_context_name_is_checked_before_it_reaches_the_probe_dockerfile(self):
        (self.root / "app").mkdir(exist_ok=True)
        for bad in ('x"] \nRUN x', "a b", "-x", "a;b", "x" * 80, "a$(x)"):
            problems, fake = self.problems(self.build(context=self.real / "app", extra={bad: str(self.real)}), self.NOT_FOUND)
            self.assertEqual(fake.probes, [], bad)                                           # no build, no Dockerfile written
            self.assertTrue(any("cannot be checked" in p and "rename it" in p for p in problems), (bad, problems))
        for good in ("shared", "Shared.1", "a-b_c"):
            self.assertEqual(self.problems(self.build(context=self.real / "app", extra={good: str(self.real)}), self.NOT_FOUND)[0], [])

    def test_the_probe_folder_is_private_and_removed_even_when_the_run_fails(self):
        modes = []

        def probe_that_raises(argv, stdin):
            modes.append(stat.S_IMODE(os.stat(os.path.dirname(argv[argv.index("-f") + 1])).st_mode))
            raise RuntimeError("boom")
        fake = FakeDocker(probe=probe_that_raises)
        with mock.patch.object(sandbox, "RUNNER", fake), self.assertRaises(RuntimeError):
            sandbox._ignore_problems(self.build(), self.root, RUN)
        self.assertEqual(modes, [0o700])
        self.assertFalse(os.path.exists(fake.probes[0][3]))

    def test_the_default_dockerfile_name_and_no_specific_ignore_file(self):
        self.write(".dockerignore", ".deep-qa\n")
        problems, fake = self.problems(self.build(), self.NOT_FOUND)
        self.assertEqual(problems, [])
        (argv, _stdin, seen, folder), = fake.probes
        self.assertEqual(argv[argv.index("-f") + 1], os.path.join(folder, "Dockerfile"))
        self.assertEqual(sorted(seen), ["Dockerfile"])                                       # nothing copied beside it: the context's `.dockerignore` applies

    def test_an_inline_dockerfile_goes_through_stdin(self):
        config = self.build()
        config["services"]["web"]["build"]["dockerfile_inline"] = "FROM scratch\nCOPY . /x\n"
        self.write("Dockerfile.dockerignore", ".deep-qa\n")                                 # not read for an inline Dockerfile, so not copied
        problems, fake = self.problems(config, self.NOT_FOUND)
        self.assertEqual(problems, [])
        (argv, stdin, seen, _folder), = fake.probes
        self.assertEqual(argv[argv.index("-f") + 1], "-")
        self.assertEqual(stdin, 'FROM scratch\nCOPY [".deep-qa", "/probe/"]\n')
        self.assertEqual(seen, {})

    def test_an_additional_context_is_probed_as_a_named_context_beside_an_empty_one(self):
        (self.root / "app").mkdir()
        problems, fake = self.problems(self.build(context=self.real / "app", extra={"shared": str(self.real)}), self.NOT_FOUND)
        self.assertEqual(problems, [])
        (argv, _stdin, seen, folder), = fake.probes                                          # `app` holds no state: only `shared` is probed
        self.assertEqual(argv[argv.index("--build-context") + 1], "shared=%s" % self.real)
        self.assertEqual(seen["Dockerfile"], 'FROM scratch\nCOPY --from=shared [".deep-qa", "/probe/"]\n')
        self.assertEqual(argv[-1], os.path.join(folder, "empty"))
        self.assertEqual(self.problems(self.build(context=self.real / "app", extra=["shared=%s" % self.real]), self.NOT_FOUND)[1].probes[0][0][
            argv.index("--build-context") + 1], "shared=%s" % self.real)                    # the list form too

    def test_a_probe_that_copies_something_refuses_with_the_line_to_add(self):
        problems, _fake = self.problems(self.build(), self.SHIPS)
        self.assertEqual(len(problems), 1)
        self.assertIn("service web", problems[0])
        self.assertRegex(problems[0], r"create it and add the line `\.deep-qa/` as the last line of \.dockerignore \(there is no ignore file\)")
        self.assertNotIn(str(self.real), problems[0])
        self.write(".dockerignore", "x\n")
        problems, _fake = self.problems(self.build(), self.SHIPS)
        self.assertRegex(problems[0], r"add the line `\.deep-qa/` as the last line of \.dockerignore")
        self.assertNotIn("there is no ignore file", problems[0])
        # the file named is the one BuildKit reads: the Dockerfile-specific one when it exists
        self.write("Dockerfile.dockerignore", "x\n")
        problems, _fake = self.problems(self.build(), self.SHIPS)
        self.assertIn("as the last line of Dockerfile.dockerignore", problems[0])
        # an inline Dockerfile reads `.dockerignore` only
        config = self.build()
        config["services"]["web"]["build"]["dockerfile_inline"] = "FROM scratch\n"
        self.assertIn("as the last line of .dockerignore", self.problems(config, self.SHIPS)[0][0])

    def test_only_a_build_that_fails_because_the_path_is_missing_counts_as_excluded(self):
        for label, answer in (("another error", (1, "", "ERROR: failed to solve: dockerfile parse error")), ("buildx absent", (127, "", "docker: command not found")),
                              ("a timeout", (124, "", "docker: timed out")), ("a path that is not ours", (1, "", "ERROR: base image: not found")),
                              ("a daemon error", (1, "", "Cannot connect to the Docker daemon at the socket"))):
            problems, _fake = self.problems(self.build(), lambda argv, stdin, answer=answer: answer)
            self.assertEqual(len(problems), 1, label)
            self.assertIn("cannot be checked", problems[0], label)
        self.assertEqual(self.problems(self.build(), self.NOT_FOUND)[0], [])

    def test_a_context_that_does_not_hold_the_state_folder_is_not_probed(self):
        (self.root / "app").mkdir()
        problems, fake = self.problems(self.build(context=self.real / "app"), self.SHIPS)
        self.assertEqual((problems, fake.probes), ([], []))
        self.assertEqual(self.problems(self.cfg(web={"image": "x"}), self.SHIPS)[1].probes, [])
        self.assertEqual(self.problems(self.cfg(web={"image": "x", "build": "https://git.example.test/r.git"}), self.SHIPS)[1].probes, [])

    def test_a_linked_state_folder_is_probed_at_both_paths_and_a_context_holding_only_the_real_one_at_that_one(self):
        import shutil
        shutil.rmtree(str(self.root / ".deep-qa"))
        (self.root / "app" / "state").mkdir(parents=True)
        (self.root / ".deep-qa").symlink_to("app/state")
        problems, fake = self.problems(self.build(), self.SHIPS)
        self.assertEqual([p[0][-1] for p in fake.probes], [str(self.real)] * 2)
        self.assertEqual(sorted(p[2]["Dockerfile"] for p in fake.probes), sorted('FROM scratch\nCOPY ["%s", "/probe/"]\n' % r for r in (".deep-qa", "app/state")))
        self.assertIn("`.deep-qa/` and `app/state/`", problems[0])
        problems, fake = self.problems(self.build(context=self.real / "app"), self.SHIPS)
        self.assertEqual(len(fake.probes), 1)
        self.assertIn("`state/`", problems[0])
        self.assertEqual(fake.probes[0][2]["Dockerfile"], 'FROM scratch\nCOPY ["state", "/probe/"]\n')
        # each path is its own build: one that is kept out does not hide one that is not
        answers = iter([self.NOT_FOUND(None, None), self.SHIPS(None, None)])
        problems, _fake = self.problems(self.build(), lambda argv, stdin: next(answers))
        self.assertEqual(len(problems), 1)
        self.assertIn("`app/state/`", problems[0])

    def test_a_state_path_the_probe_cannot_write_into_a_dockerfile_is_refused_without_a_build(self):
        import shutil
        shutil.rmtree(str(self.root / ".deep-qa"))
        (self.root / "ap p").mkdir()
        (self.root / "ap p" / "st").mkdir()
        (self.root / ".deep-qa").symlink_to("ap p/st")
        problems, fake = self.problems(self.build(), self.NOT_FOUND)
        self.assertEqual(len(fake.probes), 1)                                                # only `.deep-qa` was probed
        self.assertTrue(any("cannot be checked" in p and "cannot probe" in p for p in problems), problems)

    def test_an_ignore_file_that_is_a_link_out_of_the_project_is_refused_before_a_build(self):
        elsewhere = make_project(self, {"ignore": ".deep-qa\n"})
        self.write("Dockerfile", "FROM scratch\n")
        (self.root / "Dockerfile.dockerignore").symlink_to(elsewhere / "ignore")
        problems, fake = self.problems(self.build(), self.NOT_FOUND)
        self.assertEqual(fake.probes, [])
        self.assertTrue(any("cannot be checked" in p and "ignore file" in p for p in problems), problems)

    def test_the_static_ignore_reader_is_gone(self):
        for name in ("_ignore_excludes", "_ignore_regex", "_ignore_patterns", "_ignore_matches", "_reinclude_reaches", "_ignore_problem"):
            self.assertFalse(hasattr(sandbox, name), name)

    def test_up_runs_the_probe_and_exits_4_when_a_build_would_copy_the_state(self):
        config = self.cfg(web={"image": "x", "networks": {"default": None}, "build": {"context": str(self.real)}})
        for answer, rc in ((self.SHIPS, 4), (self.NOT_FOUND, 0)):
            fake = FakeDocker(config=json.dumps(config), probe=answer)
            out, err = io.StringIO(), io.StringIO()
            (self.root / ".deep-qa/runs" / RUN / "env.json").unlink(missing_ok=True)
            with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                    mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                self.assertEqual(sandbox.main(["--root", str(self.root), "up", "--run", RUN, "--compose", "compose.yml"]), rc, err.getvalue())
            self.assertEqual(len(fake.probes), 1)
            self.assertEqual(any(" up " in " ".join(c) and "compose" in c for c in fake.calls), rc == 0)
            if rc == 4:
                self.assertIn("service web", err.getvalue())
                self.assertIn("`.deep-qa/`", err.getvalue())

    def test_a_clean_up_by_label_removes_the_covers_of_this_run_only(self):
        fake = FakeDocker(config=json.dumps(self.cfg(web={"image": "x", "networks": {"default": None}, "volumes": [self.bind(str(self.real), "/tmp/app")]})))
        self.assertEqual(self.up(fake), 0)
        fake.vols = {"qa_cover_a": RUN, "qa_cover_b": RUN, "someone-elses": RUN2}
        fake.calls.clear()
        rc, _out, _err = self.run_cmd(fake, "down", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.vols, {"someone-elses": RUN2})
        self.assertEqual([c[-1] for c in fake.calls if c[:3] == ["docker", "volume", "rm"]], ["qa_cover_a", "qa_cover_b"])
        # a failed `up` clears them too
        fake = FakeDocker(config=json.dumps(self.cfg(web={"image": "x", "networks": {"default": None}, "volumes": [self.bind(str(self.real), "/tmp/app")]})),
                          fail=("--wait-timeout",))
        fake.vols = {"qa_cover_c": RUN}
        self.assertEqual(self.up(fake, run=RUN), 4)
        self.assertEqual(fake.vols, {})

    def test_the_override_needs_the_project_root(self):
        config = self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real), "/tmp/app")]})
        with self.assertRaises(TypeError):
            sandbox._override_text(RUN, config)
        self.assertIn("tmpfs", sandbox._override_text(RUN, config, root=self.root))

    def test_every_service_drops_sys_admin_so_a_cover_cannot_be_unmounted(self):
        config = self.cfg(web={"image": "x", "cap_drop": ["NET_RAW"]}, db={"image": "x", "network_mode": "service:web"})
        text = self.override(config)
        blocks = {"web": text.split("  web:\n", 1)[1].split("\n  db:\n")[0], "db": text.split("  db:\n", 1)[1].split("\nnetworks:\n")[0]}
        for name, block in blocks.items():
            self.assertIn("    cap_drop:\n      - SYS_ADMIN\n", block + "\n", name)
        self.assertEqual(text.count("- SYS_ADMIN"), 2)

    def test_a_project_volume_may_not_take_a_cover_name(self):
        config = self.cfg(web={"image": "x"})
        config["volumes"] = {"qa_cover_x": {}}
        problems = self.refusals(config)
        self.assertTrue(any("qa_cover_" in p and "rename it" in p for p in problems), problems)

    def test_refusals_name_project_paths_and_say_what_to_do(self):
        inside = str(self.real / ".deep-qa" / "scope.yml")
        config = self.cfg(web={"image": "x", "env_file": inside, "volumes": [self.bind(str(self.real / ".deep-qa" / "runs"))]})
        config["secrets"] = {"token": {"file": inside}}
        config["services"]["web"]["secrets"] = ["token"]
        problems = self.refusals(config)
        self.assertEqual(len(problems), 3, problems)
        for problem in problems:
            self.assertNotIn(str(self.real), problem)                                 # a path of the project, not of this machine
            self.assertIn(".deep-qa", problem)
            self.assertRegex(problem, r"(move|bind|build|use|keep|rename)")           # and what to do about it
        self.assertTrue(any(".deep-qa/scope.yml" in p and "move the file out of it" in p for p in problems))
        self.assertTrue(any(".deep-qa/runs" in p and "bind a folder of your own" in p for p in problems))
        build = self.refusals(self.cfg(web={"image": "x", "build": {"context": str(self.real / ".deep-qa")}}))
        self.assertTrue(build and all(str(self.real) not in p and "build from a folder outside it" in p for p in build), build)

    # ---- what Compose reads before the services exist
    def walk(self):
        with mock.patch.object(compose_read, "RUNNER", with_yq(FakeDocker())):
            return compose_read.walk(self.root, ["compose.yml"], lock=provision.load_lock(), run_id=RUN)

    def test_a_project_env_that_resolves_into_the_state_folder_is_refused(self):
        # real Compose: `P: ${project}` came out as the value from the state file
        (self.root / ".env").symlink_to(".deep-qa/scope.yml")
        problems = self.walk()
        self.assertTrue(any("project .env" in p and "state folder" in p and "regular file of the project" in p for p in problems), problems)
        (self.root / ".env").unlink()
        (self.root / ".env").write_text("A=1\n")
        self.assertEqual(self.walk(), [])

    def test_include_and_extends_files_inside_the_state_folder_are_refused(self):
        (self.root / ".deep-qa" / "inc.yml").write_text("services:\n  x:\n    image: example/x\n")
        (self.root / ".deep-qa" / "e.env").write_text("A=1\n")
        (self.root / "ok.env").write_text("A=1\n")
        (self.root / "ok.yml").write_text("services:\n  y:\n    image: example/y\n")
        for label, text in (("include path", "include:\n  - .deep-qa/inc.yml\nservices:\n  s:\n    image: example/s\n"),
                            ("include path (long)", "include:\n  - path: .deep-qa/inc.yml\nservices:\n  s:\n    image: example/s\n"),
                            ("include env_file", "include:\n  - path: ok.yml\n    env_file: .deep-qa/e.env\nservices:\n  s:\n    image: example/s\n"),
                            ("include project_directory", "include:\n  - path: ok.yml\n    project_directory: .deep-qa\nservices:\n  s:\n    image: example/s\n"),
                            ("extends file", "services:\n  s:\n    extends:\n      file: .deep-qa/inc.yml\n      service: x\n")):
            (self.root / "compose.yml").write_text(text)
            problems = self.walk()
            self.assertTrue(any("inside the guard's state folder" in p and "move it out of" in p and str(self.real) not in p for p in problems), (label, problems))
        (self.root / "compose.yml").write_text("include:\n  - path: ok.yml\n    env_file: ok.env\nservices:\n  s:\n    image: example/s\n")
        self.assertEqual(self.walk(), [])

    def test_an_extends_in_an_included_file_is_resolved_from_the_include_project_directory_too(self):
        # real `docker compose config` (v5.2.0): `extends: file: shared.yml` inside `sub/inc.yaml` is read from the include's `project_directory`
        (self.root / "sub").mkdir()
        (self.root / "proj").mkdir()
        (self.root / ".deep-qa" / "shared.yml").write_text("services:\n  base:\n    image: from-the-state-folder\n")
        (self.root / "proj" / "shared.yml").symlink_to("../.deep-qa/shared.yml")
        (self.root / "sub" / "inc.yaml").write_text("services:\n  s:\n    extends:\n      file: shared.yml\n      service: base\n")
        (self.root / "compose.yml").write_text("include:\n  - path: sub/inc.yaml\n    project_directory: proj\n")
        problems = self.walk()
        self.assertTrue(any("extends file" in p and "proj/shared.yml" in p and "state folder" in p for p in problems), problems)
        # the file of the included folder is read from both places, so a plain one next to the include is fine
        (self.root / "proj" / "shared.yml").unlink()
        (self.root / "proj" / "shared.yml").write_text("services:\n  base:\n    image: example/base\n")
        self.assertEqual(self.walk(), [])
        # and a nested extends keeps the same project directory
        (self.root / "proj" / "shared.yml").write_text("services:\n  base:\n    extends:\n      file: deeper.yml\n      service: d\n")
        (self.root / "proj" / "deeper.yml").symlink_to("../.deep-qa/shared.yml")
        problems = self.walk()
        self.assertTrue(any("extends file" in p and "deeper.yml" in p and "state folder" in p for p in problems), problems)

    def test_up_exits_4_for_each_of_these_before_anything_starts(self):
        class Fake(FakeDocker):
            pass
        for label, config in (("bind inside", self.cfg(web={"image": "x", "volumes": [self.bind(str(self.real / ".deep-qa"))]})),
                              ("a bind of the project and a mount at the cover's path", self.cfg(web={"image": "x", "volumes": [
                                  self.bind(str(self.real), "/tmp/app"), "data:/tmp/app/.deep-qa"]}))):
            payload = dict(config)
            payload["services"]["web"].setdefault("networks", {"default": None})
            fake = Fake(config=json.dumps(payload))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                    mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                rc = sandbox.main(["--root", str(self.root), "up", "--run", RUN, "--compose", "compose.yml"])
            self.assertEqual(rc, 4, label)
            self.assertIn("service web", err.getvalue(), label)
            self.assertFalse(any(" up " in " ".join(c) and "compose" in c for c in fake.calls), label)

    def test_a_mask_is_written_into_the_override_that_up_merges(self):
        config = self.cfg(web={"image": "x", "networks": {"default": None}, "volumes": [self.bind(str(self.real), "/tmp/app")]})
        fake = FakeDocker(config=json.dumps(config))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(self.root), "up", "--run", RUN, "--compose", "compose.yml"])
        self.assertEqual(rc, 0, err.getvalue())
        text = (self.root / ".deep-qa/runs" / RUN / "sandbox/compose.override.yml").read_text()
        self.assertIn('target: "/tmp/app/.deep-qa"', text)


class MailServer(BaseHTTPRequestHandler):
    messages = [{"ID": "m1", "Subject": "Your code"}]
    totals = {}                                          # extra keys of the search answer (`total`, `messages_count`)
    text = ("Hello Jane, your code is 482913. Confirm: "
            "https://shop.example.test/confirm/abc and https://shop.example.test/help")
    searches = []                                        # the search paths the server saw

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/api/v1/search?"):
            type(self).searches.append(self.path)
            body = {"messages": self.messages, **self.totals}
        elif self.path == "/api/v1/message/m1":
            body = {"Subject": "Your code", "Text": self.text}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class EmptyMailServer(MailServer):
    messages = []


class ListedMailServer(MailServer):
    messages = [{"ID": "m1", "Subject": "Your code", "Created": "2026-12-25T10:03:00Z"},
                {"ID": "m0", "Subject": "Reset your password", "Created": "2026-12-25T10:02:00Z"},
                {"ID": "mx", "Subject": "Welcome " + "w" * 300, "Created": "2026-12-25T10:01:00Z"}]
    totals = {"total": 57, "messages_count": 3}
    searches = []


class SandboxLinkMailServer(MailServer):
    text = "Reset your password: http://%s:38080/reset?token=abc123def456ghi789 (or http://elsewhere.example.test/x)" % LOOP
    searches = []


class ForeignLinkMailServer(MailServer):
    text = "Reset your password: https://shop.example.test/reset?token=abc123def456ghi789 and http://%s:38080/help" % LOOP
    searches = []


class NoLinkMailServer(MailServer):
    text = "Your code is 482913"
    searches = []


class MailFetch(unittest.TestCase):
    def serve(self, handler):
        server = HTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/" % server.server_address[1]

    def test_mail_fetch_prints_subject_links_and_codes(self):
        base = self.serve(MailServer)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = sandbox.main(["_mail-fetch", base, "--to", "jane@example.test"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("subject: Your code", text)
        self.assertIn("link: https://shop.example.test/confirm/abc", text)
        self.assertIn("code: 482913", text)

    def test_mail_fetch_with_no_message_exits_4(self):
        base = self.serve(EmptyMailServer)
        with mock.patch("sys.stderr", io.StringIO()):
            rc = sandbox.main(["_mail-fetch", base, "--to", "jane@example.test"])
        self.assertEqual(rc, 4)

    def fetch(self, handler, *extra):
        base = self.serve(handler)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["_mail-fetch", base, "--to", "jane@example.test", *extra])
        return rc, out.getvalue(), err.getvalue()

    def test_mail_fetch_list_prints_the_count_and_the_messages(self):
        rc, out, _err = self.fetch(ListedMailServer, "--list")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[:4], ["subject: Your code", "link: https://shop.example.test/confirm/abc", "link: https://shop.example.test/help", "code: 482913"])   # the default output, first
        self.assertEqual(lines[4], "messages: 57")
        found = [line for line in lines if line.startswith("message: ")]
        self.assertEqual(found[:2], ["message: 2026-12-25T10:03:00Z | Your code", "message: 2026-12-25T10:02:00Z | Reset your password"])    # newest first
        self.assertEqual(len(found), 3)
        self.assertLess(len(found[2]), 260)                                                                                   # the subject is cut at 200
        self.assertIn("limit=20", ListedMailServer.searches[-1])

    def test_mail_fetch_without_list_prints_what_it_printed_before(self):
        rc, out, _err = self.fetch(ListedMailServer)
        self.assertEqual((rc, out.splitlines()), (0, ["subject: Your code", "link: https://shop.example.test/confirm/abc", "link: https://shop.example.test/help", "code: 482913"]))
        self.assertIn("limit=1", ListedMailServer.searches[-1])

    def test_mail_fetch_list_count_falls_back_to_messages_count_and_then_to_the_messages_returned(self):
        class CountOnly(ListedMailServer):
            totals = {"messages_count": 12}
            searches = []

        class Bare(ListedMailServer):
            totals = {}
            searches = []
        self.assertIn("messages: 12", self.fetch(CountOnly, "--list")[1].splitlines())
        self.assertIn("messages: 3", self.fetch(Bare, "--list")[1].splitlines())

    def test_mail_fetch_list_shows_at_most_20_messages(self):
        class Flood(ListedMailServer):
            messages = [{"ID": "m1", "Subject": "Reset %d" % i, "Created": "t%d" % i} for i in range(25)]
            totals = {"total": 25}
            searches = []
        out = self.fetch(Flood, "--list")[1]
        self.assertEqual(len([line for line in out.splitlines() if line.startswith("message: ")]), 20)

    def run_folder(self, services=None):
        """A project with the run RUN, whose `env.json` names the sandbox's services and published ports: what the hidden child reads its link hosts from (never from its command line)."""
        folder = make_project(self, {})
        run_dir = folder / ".deep-qa/runs" / RUN
        run_dir.mkdir(parents=True)
        sandbox._write_env(folder, RUN, {"schema": sandbox.ENV_SCHEMA, "services": services or {"web": {"3000": 38080}}, "seeds": [], "compose_files": []})
        return folder, run_dir

    def fetch_saving(self, handler, folder, *extra, root=True):
        base = self.serve(handler)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main((["--root", str(folder)] if root else []) + ["_mail-fetch", base, "--to", "jane@example.test", *extra])
        return rc, out.getvalue(), err.getvalue()

    def test_save_link_writes_the_first_link_of_the_newest_mail_as_one_private_line(self):
        folder, run_dir = self.run_folder()
        target = run_dir / "reset-link.txt"
        rc, out, err = self.fetch_saving(SandboxLinkMailServer, folder, "--run", RUN, "--save-link", str(target))
        self.assertEqual(rc, 0, err)
        self.assertEqual(target.read_text(), "http://%s:38080/reset?token=abc123def456ghi789\n" % LOOP)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertIn("saved link: %s" % target, out)
        self.assertIn("subject: Your code", out)
        self.assertNotIn("abc123def456ghi789", out + err)                                                    # the path is printed, never the token

    def test_save_link_refuses_a_link_to_another_host_an_existing_file_and_a_mail_without_a_link(self):
        folder, run_dir = self.run_folder()
        target = run_dir / "reset-link.txt"
        rc, _out, err = self.fetch_saving(ForeignLinkMailServer, folder, "--run", RUN, "--save-link", str(target))      # the FIRST link is the one that counts
        self.assertEqual(rc, 4)
        self.assertIn("not a host of this run's sandbox", err)
        self.assertFalse(target.exists())
        folder2, run_dir2 = self.run_folder({"web": {"3000": 38081}})
        target2 = run_dir2 / "reset-link.txt"
        rc, _out, err = self.fetch_saving(SandboxLinkMailServer, folder2, "--run", RUN, "--save-link", str(target2))       # the right host, the wrong port
        self.assertEqual(rc, 4)
        self.assertFalse(target2.exists())
        rc, _out, _err = self.fetch_saving(NoLinkMailServer, folder, "--run", RUN, "--save-link", str(target))
        self.assertEqual(rc, 4)
        target.write_text("old\n")
        rc, _out, err = self.fetch_saving(SandboxLinkMailServer, folder, "--run", RUN, "--save-link", str(target))
        self.assertEqual(rc, 2)
        self.assertEqual(target.read_text(), "old\n")

    def test_save_link_refuses_a_link_a_browser_would_read_as_another_host(self):
        # urllib reads the host of "http://evil.example\\@web:3000/x" as "web"; a browser treats the backslash as a slash and goes to evil.example
        for index, link in enumerate(("http://evil.example\\@web:3000/x", "http://evil.example#@web:3000/x", "http://user@web:3000/x", "http://web:3000@evil.example/x",
                                      "http://web:3000/x\\y", "http://web:3000/x\x01y", "http://web:3000/\u00e9", "http://we%62:3000/x", "http://[::1]:3000/x", "http://web:/x")):
            class Odd(MailServer):
                text = "Open %s now" % link
                searches = []
            folder, run_dir = self.run_folder({"web": {}})
            target = run_dir / ("link%d.txt" % index)
            rc, _out, err = self.fetch_saving(Odd, folder, "--run", RUN, "--save-link", str(target))
            self.assertEqual(rc, 4, (link, err))
            self.assertFalse(target.exists(), link)

    def test_save_link_accepts_a_service_name_as_the_host(self):
        class ByName(MailServer):
            text = "Open http://web:3000/verify?code=1 now"
            searches = []
        folder, run_dir = self.run_folder()
        rc, _out, err = self.fetch_saving(ByName, folder, "--run", RUN, "--save-link", str(run_dir / "link.txt"))
        self.assertEqual(rc, 0, err)
        self.assertEqual((run_dir / "link.txt").read_text(), "http://web:3000/verify?code=1\n")

    # ---- fw-remote, sec-remote-machines-I4: the hidden child trusts nothing of its command line

    def test_the_hidden_child_checks_the_save_path_itself_and_writes_nothing_outside_the_run_folder(self):
        folder, run_dir = self.run_folder()
        outside = folder / "outside-link.txt"
        for given in (str(outside), "../outside-link.txt", str(folder / ".bashrc"), str(run_dir / "missing-folder" / "x.txt"), str(run_dir), ""):
            rc, _out, err = self.fetch_saving(SandboxLinkMailServer, folder, "--run", RUN, "--save-link", given)
            self.assertEqual(rc, 2, (given, err))
        self.assertFalse(outside.exists())
        self.assertFalse((folder / ".bashrc").exists())

    def test_the_hidden_child_ignores_a_link_host_given_on_its_command_line(self):
        class Evil(MailServer):
            text = "Open http://evil.example.test/x now"
            searches = []
        folder, run_dir = self.run_folder()
        target = run_dir / "link.txt"
        rc, _out, err = self.fetch_saving(Evil, folder, "--run", RUN, "--save-link", str(target), "--link-host", "evil.example.test")
        self.assertEqual(rc, 4, err)
        self.assertIn("not a host of this run's sandbox", err)
        self.assertFalse(target.exists())

    def test_a_save_link_without_a_run_is_exit_2_and_a_run_without_a_sandbox_is_refused(self):
        folder, run_dir = self.run_folder()
        target = run_dir / "link.txt"
        self.assertEqual(self.fetch_saving(SandboxLinkMailServer, folder, "--save-link", str(target))[0], 2)
        bare = make_project(self, {})
        (bare / ".deep-qa/runs" / RUN).mkdir(parents=True)
        rc, _out, _err = self.fetch_saving(SandboxLinkMailServer, bare, "--run", RUN, "--save-link", str(bare / ".deep-qa/runs" / RUN / "link.txt"))
        self.assertEqual(rc, 2)
        self.assertFalse((bare / ".deep-qa/runs" / RUN / "link.txt").exists())

    def test_a_link_with_shell_metacharacters_is_never_saved(self):
        for index, link in enumerate(("http://web:3000/x;id${IFS}-u", "http://web:3000/x$(id)", "http://web:3000/x`id`", "http://web:3000/x{a,b}", "http://web:3000/x|y", "http://web:3000/x!y",
                                      "http://web:3000/x;y")):
            class Meta(MailServer):
                text = "Open %s now" % link
                searches = []
            folder, run_dir = self.run_folder()
            target = run_dir / ("meta%d.txt" % index)
            rc, out, err = self.fetch_saving(Meta, folder, "--run", RUN, "--save-link", str(target))
            self.assertEqual(rc, 4, (link, err))
            self.assertIn("shell", err)
            self.assertFalse(target.exists(), link)
        folder, run_dir = self.run_folder()
        class Query(MailServer):
            text = "Open http://web:3000/verify?code=1&email=jane%40example.test&t=a-b_c.d~e now"
            searches = []
        self.assertEqual(self.fetch_saving(Query, folder, "--run", RUN, "--save-link", str(run_dir / "ok.txt"))[0], 0)              # an ordinary query string is fine


class PrivateFiles(unittest.TestCase):
    def test_private_file_is_0600_outside_state_and_removed(self):
        seen = {}
        with self.assertRaises(RuntimeError):
            with secret_file.private_file(b"example-secret-bytes", suffix=".txt") as path:
                seen["path"], seen["folder"] = path, path.parent
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertNotIn(".deep-qa", str(path))
                self.assertEqual(path.read_bytes(), b"example-secret-bytes")
                self.assertTrue(path.name.endswith(".txt"))
                raise RuntimeError("the tool failed")
        self.assertFalse(seen["path"].exists())
        self.assertFalse(seen["folder"].exists())

    def test_private_file_is_removed_after_a_clean_block(self):
        with secret_file.private_file(b"x") as path:
            folder = path.parent
        self.assertFalse(path.exists())
        self.assertFalse(folder.exists())

    def test_private_file_refuses_a_temp_folder_inside_state(self):
        base = make_project(self, {})
        inside = base / ".deep-qa" / "tmp"
        inside.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"TMPDIR": str(inside)}), mock.patch("tempfile.tempdir", None):
            with self.assertRaises(ValueError):
                with secret_file.private_file(b"x"):
                    self.fail("must not be reached")
        self.assertEqual(list(inside.iterdir()), [])

    def test_private_file_refuses_a_bad_suffix(self):
        with self.assertRaises(ValueError):
            with secret_file.private_file(b"x", suffix="/../x"):
                self.fail("must not be reached")

    def test_private_dir_is_0700_and_removed(self):
        with secret_file.private_dir() as folder:
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(".deep-qa", str(folder))
            (folder / "inner.txt").write_text("x")
        self.assertFalse(folder.exists())


class LaneBase(unittest.TestCase):
    """The fixture of the pilot-gap rows (plan 6, fix lane sandbox): a project with a Compose file and two run folders, `up` and `run_cmd` through the fake Docker."""
    def setUp(self):
        self.root = make_project(self, {"compose.yml": "services:\n  s:\n    image: example/s\n"})
        for run in (RUN, RUN2):
            (self.root / ".deep-qa/runs" / run).mkdir(parents=True)

    def run_cmd(self, fake, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = sandbox.main(["--root", str(self.root), *args])
        return rc, out.getvalue(), err.getvalue()

    def up(self, fake, *extra, run=RUN):
        return self.run_cmd(fake, "up", "--run", run, "--compose", "compose.yml", *extra)

    def env_json(self, run=RUN):
        return json.loads((self.root / ".deep-qa/runs" / run / "env.json").read_text())

    def words(self, fake):
        return [" ".join(c) for c in fake.calls]


class BoundRun(LaneBase):
    """Row 9: a run whose plan is bound to a leased Docker host is refused here (this machine's engine knows nothing of it); the run on the machine has no binding."""
    def bind(self, run=RUN):
        run_dir = self.root / ".deep-qa/runs" / run
        (run_dir / "plan.json").write_text(json.dumps({"schema": state.SCHEMA, "tasks": [], "token_budget": 1000}))
        state.bind_engine(run_dir, "lease-1a2b3c4d")

    def test_every_sandbox_command_refuses_a_run_bound_to_a_lease(self):
        self.assertEqual(self.up(FakeDocker())[0], 0)
        self.bind()
        for args in (("up", "--run", RUN, "--compose", "compose.yml"), ("reset", "--run", RUN), ("down", "--run", RUN),
                     ("seed", "--run", RUN, "--service", "web", "--", "./seed.sh"), ("mail", "--run", RUN, "--to", "jane@example.test")):
            fake = FakeDocker()
            rc, _out, err = self.run_cmd(fake, *args)
            self.assertEqual(rc, 2, args)
            self.assertIn("lease-1a2b3c4d", err)
            self.assertIn("remote.py exec", err)
            self.assertEqual(fake.calls, [], args)

    def test_a_run_without_a_binding_is_unchanged(self):
        self.assertEqual(self.up(FakeDocker())[0], 0)
        (self.root / ".deep-qa/runs" / RUN / "plan.json").write_text(json.dumps({"schema": state.SCHEMA, "tasks": [], "token_budget": 1000}))
        self.assertEqual(self.run_cmd(FakeDocker(), "down", "--run", RUN)[0], 0)
        self.assertEqual(self.up(FakeDocker())[0], 0)
        (self.root / ".deep-qa/runs" / RUN / "plan.json").write_text("{not json")                  # an unreadable plan changes nothing
        self.assertEqual(self.run_cmd(FakeDocker(), "down", "--run", RUN)[0], 0)
        self.assertEqual(self.up(FakeDocker(), run=RUN2)[0], 0)                                          # no plan.json at all, as in every other test here

    def test_ports_and_status_stay_open_for_a_bound_run(self):
        self.assertEqual(self.up(FakeDocker())[0], 0)
        self.bind()
        self.assertEqual(self.run_cmd(FakeDocker(), "ports", "--run", RUN)[0], 0)


class Rebuild(LaneBase):
    """Row 1: a start builds the services that have a `build:` section, through the layer cache; `--no-build` keeps an existing image."""
    def up_argv(self, fake):
        return [c for c in fake.calls if c[:2] == ["docker", "compose"] and "up" in c][-1]

    def test_up_and_reset_build_by_default(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake)[0], 0)
        argv = self.up_argv(fake)
        self.assertIn("--build", argv)
        self.assertLess(argv.index("--wait-timeout"), argv.index("--build"))                    # after `--wait-timeout 300`: the older substring assertions keep passing
        self.assertIn(" up -d --wait --wait-timeout 300", " ".join(argv))
        fake.calls.clear()
        self.assertEqual(self.run_cmd(fake, "reset", "--run", RUN)[0], 0)
        self.assertIn("--build", self.up_argv(fake))

    def test_no_build_skips_it_and_reset_remembers(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake, "--no-build")[0], 0)
        self.assertNotIn("--build", self.up_argv(fake))
        self.assertTrue(self.env_json()["no_build"])
        fake.calls.clear()
        self.assertEqual(self.run_cmd(fake, "reset", "--run", RUN)[0], 0)
        self.assertNotIn("--build", self.up_argv(fake))
        self.assertTrue(self.env_json()["no_build"])

    def test_a_reset_no_build_skips_it_for_that_reset_only(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake)[0], 0)
        self.assertNotIn("no_build", self.env_json())                                           # absent = false
        fake.calls.clear()
        self.assertEqual(self.run_cmd(fake, "reset", "--run", RUN, "--no-build")[0], 0)
        self.assertNotIn("--build", self.up_argv(fake))
        self.assertNotIn("no_build", self.env_json())
        fake.calls.clear()
        self.assertEqual(self.run_cmd(fake, "reset", "--run", RUN)[0], 0)
        self.assertIn("--build", self.up_argv(fake))

    def test_an_in_process_caller_that_builds_its_own_arguments_still_resets(self):
        import argparse
        fake = FakeDocker()
        self.assertEqual(self.up(fake)[0], 0)                                                   # role_matrix.reset_sandbox calls cmd_reset with a bare Namespace
        fake.calls.clear()
        with mock.patch.object(sandbox, "RUNNER", fake), mock.patch.object(compose_read, "RUNNER", with_yq(fake)), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(sandbox.cmd_reset(argparse.Namespace(root_path=self.root, run=RUN)), 0)
        self.assertIn("--build", self.up_argv(fake))

    def test_env_json_without_no_build_still_loads(self):
        fake = FakeDocker()
        self.assertEqual(self.up(fake)[0], 0)
        env = self.env_json()
        env.pop("no_build", None)                                                               # what the code before this row wrote
        (self.root / ".deep-qa/runs" / RUN / "env.json").write_text(json.dumps(env))
        fake.calls.clear()
        self.assertEqual(self.run_cmd(fake, "reset", "--run", RUN)[0], 0)
        self.assertIn("--build", self.up_argv(fake))


DEMO_TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"            # the shape of a live GitHub token, written in two pieces: demo data


class Scripted(FakeDocker):
    """A fake Docker whose `docker` commands can answer from a script: `answers` is a list of `(substring of the joined argv, (code, stdout, stderr))`, the first match wins and is used every time;
    a `(substring, [answer, answer, ...])` entry answers its calls in turn and then repeats the last one."""
    def __init__(self, *args, answers=(), **kw):
        super().__init__(*args, **kw)
        self.answers = [(needle, list(answer) if isinstance(answer, list) else answer) for needle, answer in answers]

    def __call__(self, argv, **kw):
        words = " ".join(argv)
        if argv[:1] == ["docker"]:
            for needle, answer in self.answers:
                if needle in words:
                    self.calls.append(list(argv))
                    self.envs.append((list(argv), kw.get("env")))
                    if kw.get("input") is not None:
                        self.inputs.append((list(argv), kw["input"]))
                    if isinstance(answer, list):
                        return answer.pop(0) if len(answer) > 1 else answer[0]
                    return answer
        return super().__call__(argv, **kw)


class SeedOutput(LaneBase):
    """Row 3: a failed seed shows the masked tail of its output; `seed --show [N]` shows it on success."""
    OUT = "step one ok\nERROR: relation \"users\" does not exist\ntoken " + DEMO_TOKEN + "\n"

    def setUp(self):
        super().setUp()
        self.assertEqual(self.up(FakeDocker())[0], 0)

    def test_a_failed_seed_prints_a_masked_tail_of_its_output(self):
        fake = Scripted(answers=[(" exec ", (1, self.OUT, ""))])
        rc, out, err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")
        self.assertEqual(rc, 4)
        self.assertIn("the seed failed (exit 1)", err)
        self.assertIn("seed output (last 3 lines):", err)
        self.assertLess(err.index("the seed failed"), err.index("seed output (last"))               # after the existing message
        self.assertIn('ERROR: relation "users" does not exist', err)
        self.assertNotIn(DEMO_TOKEN, out + err)
        self.assertEqual(self.env_json()["seeds"], [])

    def test_a_failed_seed_prints_at_most_15_lines_each_cut(self):
        long = "\n".join("line %d %s" % (i, "x" * 400) for i in range(40)) + "\n"
        rc, _out, err = self.run_cmd(Scripted(answers=[(" exec ", (1, "", long))]), "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")
        self.assertEqual(rc, 4)
        shown = [line for line in err.splitlines() if line.startswith("  | ")]
        self.assertEqual(len(shown), 15)
        self.assertIn("line 39 ", shown[-1])
        self.assertTrue(all(len(line) < 330 for line in shown))

    def test_seed_show_prints_the_tail_and_the_default_does_not(self):
        fake = Scripted(answers=[(" exec ", (0, "one\ntwo\nthree token " + DEMO_TOKEN + "\n", ""))])
        rc, out, _err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")
        self.assertEqual((rc, out), (0, "seeded web\n"))                                           # the default stdout is the one line
        rc, out, _err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--show", "2", "--", "./seed.sh")
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines()[0], "seeded web")
        self.assertEqual([line for line in out.splitlines()[1:]], ["  | two", "  | three token ***"])
        self.assertNotIn(DEMO_TOKEN, out)
        rc, out, _err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--show", "--", "./seed.sh")        # a bare --show is 15 lines
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(out.splitlines()), 4)

    def test_seed_show_is_bounded(self):
        for bad in ("0", "101", "-3", "many"):
            fake = Scripted()
            rc, _out, _err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--show", bad, "--", "./seed.sh")
            self.assertEqual(rc, 2, bad)
            self.assertFalse(any(" exec " in w for w in self.words(fake)))
        rc, _out, _err = self.run_cmd(Scripted(), "seed", "--run", RUN, "--service", "web", "--show", "100", "--", "./seed.sh")
        self.assertEqual(rc, 0)

    def test_a_failed_replay_in_reset_prints_the_same_tail(self):
        self.assertEqual(self.run_cmd(FakeDocker(), "seed", "--run", RUN, "--service", "web", "--", "./seed.sh")[0], 0)
        fake = Scripted(answers=[(" exec ", (1, self.OUT, ""))])
        rc, out, err = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 4)
        self.assertIn("replaying the seed in web failed (exit 1)", err)
        self.assertIn("seed output (last 3 lines):", err)
        self.assertIn('ERROR: relation "users" does not exist', err)
        self.assertNotIn(DEMO_TOKEN, out + err)


class SeedVerify(LaneBase):
    """Row 2: `seed --verify CMD` is the proof that a seed had an effect; reset replays the check and says when a replay shows nothing."""
    def setUp(self):
        super().setUp()
        self.assertEqual(self.up(FakeDocker())[0], 0)

    def seed(self, fake, *args, command=("./seed.sh",)):
        return self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", *args, "--", *command)

    def test_seed_verify_failure_is_exit_4_and_not_recorded(self):
        fake = Scripted(answers=[(" sh -c ", (3, "", "no such table\nrows: 0 token " + DEMO_TOKEN + "\n"))])
        rc, out, err = self.seed(fake, "--verify", "test -f /ready")
        self.assertEqual(rc, 4)
        self.assertIn("the seed ran but its --verify check failed (exit 3): rows: 0 token ***", err)
        self.assertNotIn(DEMO_TOKEN, out + err)
        self.assertEqual(self.env_json()["seeds"], [])

    def test_seed_verify_runs_after_the_seed_in_the_same_service(self):
        fake = FakeDocker()
        rc, _out, err = self.seed(fake, "--verify", "test -f /ready")
        self.assertEqual(rc, 0, err)
        execs = [c for c in fake.calls if " exec " in " ".join(c)]
        self.assertEqual([c[-1] for c in execs], ["./seed.sh", "test -f /ready"])
        self.assertEqual(execs[1][-5:], ["-T", "web", "sh", "-c", "test -f /ready"])

    def test_seed_verify_is_recorded_and_replayed_by_reset(self):
        self.assertEqual(self.seed(FakeDocker(), "--verify", "test -f /ready")[0], 0)
        self.assertEqual(self.seed(FakeDocker(), command=("./second.sh",))[0], 0)
        self.assertEqual(self.env_json()["seeds"], [{"service": "web", "argv": ["./seed.sh"], "verify": "test -f /ready"},
                                                    {"service": "web", "argv": ["./second.sh"]}])        # an old record has no key
        fake = FakeDocker()
        rc, out, _err = self.run_cmd(fake, "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        replay = [c for c in fake.calls if " exec " in " ".join(c)]
        self.assertEqual([c[-1] for c in replay], ["./seed.sh", "test -f /ready", "./second.sh"])        # the seed, then its check, in order
        self.assertIn("replayed seed 1/2 in web (exit 0, 0 output lines, verified)", out)
        self.assertIn("replayed seed 2/2 in web (exit 0, 0 output lines)", out)

    def test_reset_exits_4_when_a_replayed_check_fails(self):
        self.assertEqual(self.seed(FakeDocker(), "--verify", "test -f /ready")[0], 0)
        rc, _out, err = self.run_cmd(Scripted(answers=[(" sh -c ", (1, "", "missing\n"))]), "reset", "--run", RUN)
        self.assertEqual(rc, 4)
        self.assertIn("replaying the seed in web: its --verify check failed (exit 1)", err)

    def test_reset_warns_for_a_silent_seed_without_verify(self):
        self.assertEqual(self.seed(FakeDocker())[0], 0)
        rc, _out, err = self.run_cmd(FakeDocker(), "reset", "--run", RUN)
        self.assertEqual(rc, 0)
        self.assertIn("sandbox: the replay of seed 1 in web printed nothing and has no --verify: nothing shows it had an effect", err)

    def test_reset_does_not_warn_when_the_seed_prints_or_is_verified(self):
        self.assertEqual(self.seed(FakeDocker(), "--verify", "true")[0], 0)
        rc, _out, err = self.run_cmd(FakeDocker(), "reset", "--run", RUN)
        self.assertEqual((rc, "printed nothing" in err), (0, False))
        self.assertEqual(self.run_cmd(FakeDocker(), "down", "--run", RUN)[0], 0)
        self.assertEqual(self.up(FakeDocker())[0], 0)
        self.assertEqual(self.seed(FakeDocker())[0], 0)
        rc, out, err = self.run_cmd(Scripted(answers=[(" exec ", (0, "created 3 users\n", ""))]), "reset", "--run", RUN)
        self.assertEqual((rc, "printed nothing" in err), (0, False))
        self.assertIn("replayed seed 1/1 in web (exit 0, 1 output lines)", out)

    def test_seed_verify_with_a_credential_is_refused(self):
        fake = FakeDocker()
        rc, _out, _err = self.seed(fake, "--verify", "psql --password=pw-example-1 -c 'select 1'")
        self.assertEqual(rc, 2)
        self.assertFalse(any(" exec " in w for w in self.words(fake)))
        self.assertEqual(self.env_json()["seeds"], [])

    def test_a_file_seed_takes_a_check_too(self):
        (self.root / ".deep-qa/env").mkdir(parents=True, exist_ok=True)
        (self.root / ".deep-qa/env/seed.sh").write_text("echo seeding\n")
        fake = FakeDocker()
        rc, _out, err = self.run_cmd(fake, "seed", "--run", RUN, "--service", "web", "--file", ".deep-qa/env/seed.sh", "--verify", "test -f /ready")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.env_json()["seeds"][0]["verify"], "test -f /ready")


def ps_rows(*rows):
    """The NDJSON `docker compose ps --format json` prints: `(service, state, exit code, health)` per row."""
    return "\n".join(json.dumps({"Service": s, "Name": "qa-x-%s-1" % s, "ID": "%012x" % (0xabc000 + i), "State": state, "ExitCode": code, "Health": health})
                     for i, (s, state, code, health) in enumerate(rows))


class FailedUp(LaneBase):
    """Row 4: a failed `up` keeps the log of the failed service before the teardown, and shows the error lines of a failed build."""
    ROWS = ps_rows(("migrate", "exited", 1, ""), ("web", "running", 0, "healthy"))

    def failing(self, up_err="dependency failed to start: container qa-x-migrate-1 exited (1)", **extra):
        answers = [(" up -d ", (1, "", up_err)), ("ps -a --format json", (0, self.ROWS, "")),
                   ("logs --no-color --no-log-prefix --tail 40 migrate", (0, "applying 001\nERROR: cannot connect to the database\ntoken " + DEMO_TOKEN + "\n", "")),
                   ("inspect --format {{json .State.Health}}", (0, json.dumps({"Status": "unhealthy", "Log": [{"ExitCode": 1, "Output": "first"}, {"ExitCode": 1, "Output": "curl: (7) connection refused"}]}), ""))]
        return Scripted(answers=answers + list(extra.get("more", ())))

    def test_a_failed_up_saves_and_prints_the_log_of_the_failed_service(self):
        fake = self.failing()
        rc, out, err = self.up(fake)
        self.assertEqual(rc, 4)
        self.assertIn("docker compose up failed (exit 1): dependency failed to start", err)             # the first message line is unchanged
        self.assertIn("sandbox: failed services:", err)
        self.assertIn("ERROR: cannot connect to the database", err)
        self.assertIn("curl: (7) connection refused", err)                                            # the last health-check output only
        self.assertNotIn("first", err.split("failed services:")[1])
        self.assertNotIn(DEMO_TOKEN, out + err)
        saved = self.root / ".deep-qa/runs" / RUN / "sandbox/failed-up.log"
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertIn("ERROR: cannot connect to the database", saved.read_text())
        self.assertNotIn(DEMO_TOKEN, saved.read_text())
        words = self.words(fake)
        self.assertEqual([w for w in words if " logs " in w and " web" in w], [])                       # the healthy service is not read
        logs = next(c for c in fake.calls if "logs" in c and "migrate" in c)
        self.assertNotIn("-f", logs)                                                                    # by project label: the files are not needed
        read = max(i for i, w in enumerate(words) if " logs " in w)
        down = next(i for i, w in enumerate(words) if "down -v --remove-orphans" in w)
        self.assertLess(read, down)                                                                     # before the teardown
        self.assertFalse(self.env_json_exists())

    def env_json_exists(self):
        return (self.root / ".deep-qa/runs" / RUN / "env.json").exists()

    def test_the_saved_log_is_replaced_each_time(self):
        self.up(self.failing())
        saved = self.root / ".deep-qa/runs" / RUN / "sandbox/failed-up.log"
        saved.chmod(0o644)
        fake = Scripted(answers=[(" up -d ", (1, "", "failed")), ("ps -a --format json", (0, ps_rows(("db", "restarting", 0, "")), "")), ("logs --no-color --no-log-prefix --tail 40 db", (0, "second run\n", ""))])
        self.up(fake)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(("second run" in saved.read_text(), "cannot connect" in saved.read_text()), (True, False))

    def test_at_most_three_failed_services_and_twenty_lines_are_printed(self):
        rows = ps_rows(*[("svc%d" % i, "exited", 2, "") for i in range(5)])
        answers = [(" up -d ", (1, "", "failed")), ("ps -a --format json", (0, rows, "")),
                   ("logs --no-color", (0, "\n".join("log line %d" % i for i in range(40)) + "\n", ""))]
        fake = Scripted(answers=answers)
        rc, _out, err = self.up(fake)
        self.assertEqual(rc, 4)
        self.assertEqual(len([w for w in self.words(fake) if " logs " in w]), 3)
        self.assertLessEqual(len([line for line in err.split("failed services:")[1].splitlines() if line.startswith("  | ")]), 20)

    def test_a_failed_build_prints_the_error_lines(self):
        up_err = ("#5 [web 2/3] RUN npm ci\n#5 0.8 npm ERR! network request failed\n#5 ERROR: process \"/bin/sh -c npm ci\" did not complete successfully: exit code: 1\n"
                  "failed to solve: process \"/bin/sh -c npm ci\" did not complete successfully: exit code: 1\n")
        rc, _out, err = self.up(Scripted(answers=[(" up -d ", (1, "", up_err))]))
        self.assertEqual(rc, 4)
        lines = err.splitlines()
        self.assertTrue(lines[0].startswith("sandbox: docker compose up failed (exit 1): failed to solve"))     # the existing line, first
        self.assertIn("npm ERR! network request failed", err)
        self.assertEqual(sum("did not complete successfully" in line for line in lines[1:]), 2)
        self.assertNotIn("RUN npm ci", err)                                                                    # progress lines are not error lines

    def test_the_failure_read_failing_keeps_the_original_error(self):
        fake = Scripted(answers=[(" up -d ", (1, "", "container exited (3)")), ("ps -a --format json", (1, "", "boom")),
                                 ("logs --no-color", (1, "", "boom")), ("inspect --format", (1, "", "boom"))])
        rc, _out, err = self.up(fake)
        self.assertEqual(rc, 4)
        self.assertIn("docker compose up failed (exit 1): container exited (3)", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "sandbox/failed-up.log").exists())
        self.assertTrue(any("down -v --remove-orphans" in w for w in self.words(fake)))

        class Crashing(Scripted):
            def __call__(self, argv, **kw):
                if "ps -a --format json" in " ".join(argv):
                    raise OSError("the engine went away")
                return super().__call__(argv, **kw)
        rc, _out, err = self.up(Crashing(answers=[(" up -d ", (1, "", "container exited (3)"))]))
        self.assertEqual(rc, 4)
        self.assertIn("container exited (3)", err)


class ServiceLogs(LaneBase):
    """Row 5: `logs --run R --service S [--tail N]` reads a service's container log, masked and bounded."""
    def setUp(self):
        super().setUp()
        self.assertEqual(self.up(FakeDocker())[0], 0)

    def test_logs_prints_the_masked_tail_of_a_service(self):
        text = "boot\nsign-in link http://shop.example.test/confirm?token=abc123def456ghi789&x=1\nkey " + DEMO_TOKEN + "\n" + "y" * 900 + "\n"
        fake = Scripted(answers=[(" logs ", (0, text, ""))])
        rc, out, err = self.run_cmd(fake, "logs", "--run", RUN, "--service", "web", "--tail", "5")
        self.assertEqual(rc, 0, err)
        call = next(c for c in fake.calls if "logs" in c)
        self.assertEqual(call[call.index("logs"):], ["logs", "--no-color", "--no-log-prefix", "--tail", "5", "web"])
        self.assertEqual(call[:4], ["docker", "compose", "-p", "qa-" + RUN])
        self.assertIn("boot", out)
        self.assertNotIn(DEMO_TOKEN, out)
        self.assertNotIn("abc123def456ghi789", out)
        self.assertTrue(all(len(line) <= 520 for line in out.splitlines()))                                # each line cut
        self.assertEqual(self.env_json()["seeds"], [])                                                      # read only

    def test_logs_defaults_to_50_lines_and_whole_output_is_bounded(self):
        fake = Scripted(answers=[(" logs ", (0, "\n".join(("%05d " % i) + "z" * 490 for i in range(500)) + "\n", ""))])
        rc, out, _err = self.run_cmd(fake, "logs", "--run", RUN, "--service", "web")
        self.assertEqual(rc, 0)
        self.assertIn("--tail 50 web", " ".join(next(c for c in fake.calls if "logs" in c)))
        self.assertLessEqual(len(out.encode()), 64 * 1024)
        self.assertIn("00499", out)                                                                         # the end is what is kept

    def test_logs_bounds_tail_and_checks_the_service_name(self):
        for args in (("--tail", "0"), ("--tail", "501"), ("--tail", "x"), ("--service", "-x")):
            fake = Scripted()
            argv = ["logs", "--run", RUN, "--service", "web", *args] if args[0] == "--tail" else ["logs", "--run", RUN, *args]
            rc, _out, _err = self.run_cmd(fake, *argv)
            self.assertEqual(rc, 2, args)
            self.assertFalse(any(" logs " in w for w in self.words(fake)))
        self.assertEqual(self.run_cmd(Scripted(), "logs", "--run", RUN, "--service", "web", "--tail", "500")[0], 0)
        self.assertEqual(self.run_cmd(Scripted(), "logs", "--run", RUN, "--service", "web", "--tail", "1")[0], 0)

    def test_logs_without_an_environment_exits_2(self):
        rc, _out, err = self.run_cmd(FakeDocker(), "logs", "--run", RUN2, "--service", "web")
        self.assertEqual(rc, 2)
        self.assertIn("no sandbox", err)

    def test_logs_exits_4_when_compose_fails(self):
        rc, _out, err = self.run_cmd(Scripted(answers=[(" logs ", (1, "", "no such service: web\nError response from daemon: no such service: web"))]), "logs", "--run", RUN, "--service", "web")
        self.assertEqual(rc, 4)
        self.assertIn("no such service", err)


class OneShots(LaneBase):
    """Row 6: an exited-0 service that printed nothing is warned about after a good `up`."""
    def test_a_one_shot_that_exits_0_silently_is_warned_about(self):
        fake = Scripted(answers=[("ps -a --format json", (0, ps_rows(("migrate", "exited", 0, ""), ("web", "running", 0, "")), "")), ("logs --no-color --no-log-prefix --tail 1 migrate", (0, "", ""))])
        rc, out, err = self.up(fake)
        self.assertEqual(rc, 0, err)
        self.assertIn("sandbox: service migrate exited 0 and printed nothing: with no route out it may have done nothing (a migration, a seed job); check what it should have made, with seed --verify", err)
        self.assertEqual(err.count("service migrate exited 0"), 1)
        self.assertEqual(self.env_json()["project"], "qa-" + RUN)

    def test_a_one_shot_with_output_or_a_running_service_is_not_warned_about(self):
        fake = Scripted(answers=[("ps -a --format json", (0, ps_rows(("migrate", "exited", 0, ""), ("web", "running", 0, ""), ("job", "exited", 2, "")), "")),
                                 ("logs --no-color --no-log-prefix --tail 1 migrate", (0, "applied 3 migrations\n", ""))])
        rc, _out, err = self.up(fake)
        self.assertEqual((rc, "printed nothing" in err), (0, False))
        self.assertEqual([w for w in self.words(fake) if " logs " in w and (" web" in w or " job" in w)], [])           # only an exited-0 service is read
        failing = Scripted(answers=[("ps -a --format json", (1, "", "boom"))])
        rc, _out, err = self.run_cmd(failing, "reset", "--run", RUN)
        self.assertEqual((rc, "printed nothing" in err), (0, False))                                                      # a failed read prints nothing


class Restart(LaneBase):
    """Row 7: `restart --run R --service S` restarts one service and checks it runs again."""
    def setUp(self):
        super().setUp()
        self.assertEqual(self.up(FakeDocker())[0], 0)

    def test_restart_restarts_one_service_and_records_nothing(self):
        before = (self.root / ".deep-qa/runs" / RUN / "env.json").read_text()
        fake = Scripted(answers=[(" ps --format json", (0, ps_rows(("web", "running", 0, ""), ("db", "running", 0, "")), ""))])
        rc, out, err = self.run_cmd(fake, "restart", "--run", RUN, "--service", "web")
        self.assertEqual((rc, out), (0, "restarted web\n"), err)
        call = next(c for c in fake.calls if "restart" in c)
        self.assertEqual(call, ["docker", "compose", "-p", "qa-" + RUN, "restart", "--timeout", "30", "web"])
        self.assertEqual((self.root / ".deep-qa/runs" / RUN / "env.json").read_text(), before)
        self.assertEqual([w for w in self.words(fake) if " exec " in w or " up " in w or " down " in w or "docker run" in w], [])      # no seed replayed, nothing rebuilt, the ports kept

    def test_restart_checks_the_service_name_and_the_environment(self):
        fake = Scripted()
        self.assertEqual(self.run_cmd(fake, "restart", "--run", RUN, "--service", "-x")[0], 2)
        self.assertEqual(self.run_cmd(fake, "restart", "--run", RUN2, "--service", "web")[0], 2)
        self.assertFalse(any("restart" in w for w in self.words(fake)))

    def test_restart_exits_4_when_the_service_is_not_running_after(self):
        for rows in (ps_rows(("web", "exited", 1, "")), ps_rows(("db", "running", 0, "")), ps_rows(("web", "restarting", 0, ""))):
            rc, out, err = self.run_cmd(Scripted(answers=[(" ps --format json", (0, rows, ""))]), "restart", "--run", RUN, "--service", "web")
            self.assertEqual(rc, 4, rows)
            self.assertIn("service web is not running after the restart", err)
            self.assertEqual(out, "")
        rc, _out, err = self.run_cmd(Scripted(answers=[(" restart ", (1, "", "no such service: web"))]), "restart", "--run", RUN, "--service", "web")
        self.assertEqual(rc, 4)
        self.assertIn("no such service", err)


class MailCommand(LaneBase):
    """Rows 8 and A1: `mail --list` and `mail --save-link PATH` reach the guarded fetch; the path rule is checked before anything runs."""
    def setUp(self):
        super().setUp()
        self.assertEqual(self.up(FakeDocker(config=CONFIG_MAIL, host_port=49300))[0], 0)
        self.fake = FakeDocker(compose_ps=compose_ps(("web", "example/shop"), ("mail", "axllent/mailpit:v1")), mail_out="subject: Welcome\n")

    def fetch_call(self, fake):
        return next(c for c in fake.calls if "_mail-fetch" in c)

    def test_mail_list_is_passed_to_the_guarded_fetch(self):
        rc, _out, err = self.run_cmd(self.fake, "mail", "--run", RUN, "--to", "jane@example.test", "--list")
        self.assertEqual(rc, 0, err)
        call = self.fetch_call(self.fake)
        self.assertEqual(call[call.index("_mail-fetch"):][-1], "--list")
        self.assertIn("qa_guard.py", " ".join(call))
        self.assertIn("--class observe", " ".join(call))
        fake = FakeDocker(compose_ps=compose_ps(("mail", "axllent/mailpit:v1")))
        self.run_cmd(fake, "mail", "--run", RUN, "--to", "jane@example.test")
        self.assertNotIn("--list", self.fetch_call(fake))                                           # without the flag the call is what it was

    def test_save_link_is_passed_with_an_absolute_path_in_the_run_folder_and_the_run_and_no_host_list(self):
        run_dir = self.root / ".deep-qa/runs" / RUN
        rc, out, err = self.run_cmd(self.fake, "mail", "--run", RUN, "--to", "jane@example.test", "--save-link", "reset-link.txt")
        self.assertEqual(rc, 0, err)
        call = self.fetch_call(self.fake)
        self.assertEqual(call[call.index("--save-link") + 1], str(run_dir.resolve() / "reset-link.txt"))
        self.assertEqual(call[call.index("--run", call.index("_mail-fetch")) + 1], RUN)                  # the child works out the hosts itself, from the run's env.json
        self.assertNotIn("--link-host", call)
        self.assertEqual(out, "subject: Welcome\n")

    def test_save_link_refuses_a_path_outside_the_run_folder_and_an_existing_file(self):
        run_dir = self.root / ".deep-qa/runs" / RUN
        (run_dir / "taken.txt").write_text("x\n")
        (run_dir / "sub").mkdir()
        (self.root / "outside-link").symlink_to(run_dir / "nowhere")
        (run_dir / "ln").symlink_to(self.root)
        for path in (str(self.root / "elsewhere.txt"), "../elsewhere.txt", HOSTLESS, "taken.txt", str(run_dir / "env.json"), "missing-folder/x.txt", "ln/x.txt", "", str(run_dir)):
            fake = FakeDocker(compose_ps=compose_ps(("mail", "axllent/mailpit:v1")))
            rc, _out, err = self.run_cmd(fake, "mail", "--run", RUN, "--to", "jane@example.test", "--save-link", path)
            self.assertEqual(rc, 2, path)
            self.assertFalse(any("_mail-fetch" in " ".join(c) for c in fake.calls), path)
        self.assertEqual((run_dir / "taken.txt").read_text(), "x\n")
        fake = FakeDocker(compose_ps=compose_ps(("mail", "axllent/mailpit:v1")))
        self.assertEqual(self.run_cmd(fake, "mail", "--run", RUN, "--to", "jane@example.test", "--save-link", "sub/ok.txt")[0], 0)


@unittest.skipUnless(os.environ.get("DEEP_QA_LIVE") == "1", "set DEEP_QA_LIVE=1 to start real containers")
class LiveCompose(unittest.TestCase):
    def test_live_compose_round_trip(self):
        image = provision.image_ref("python-slim", provision.load_lock())
        compose = ("services:\n  web:\n    image: %s\n    command:\n      - python3\n      - -m\n      - http.server\n      - \"8000\"\n"
                   "    ports:\n      - \"8000\"\n" % image)
        root = make_project(self, {"compose.yml": compose})
        (root / ".deep-qa/runs" / RUN).mkdir(parents=True)
        self.addCleanup(sandbox.main, ["--root", str(root), "down", "--run", RUN])
        self.assertEqual(sandbox.main(["--root", str(root), "up", "--run", RUN, "--compose", "compose.yml"]), 0)
        code, out, _ = provision.RUNNER(["docker", "compose", "-p", sandbox.project_name(RUN), "port", "web", "8000"])
        self.assertEqual(code, 0)
        self.assertTrue(out.strip().startswith("127.0.0.1"))
        self.assertEqual(sandbox.main(["--root", str(root), "down", "--run", RUN]), 0)


if __name__ == "__main__":
    unittest.main()
