"""Plan 3 task 16, live: the scanner network, with the real tools, on fake hosts that exist only inside Docker.

Review Focus 1 of the plan, shown on the engine: a scanner reaches a staging host only through the run's egress proxy, an unlisted host
and an IP literal are refused by the proxy (`TCP_DENIED`), a redirect from a listed host to an unlisted one is refused too, a tool that
ignores its proxy setting has no route, and an internal network gives no way to a port of this host (not even to its would-be gateway
address). Every target is a name under `example.test` on `fake_staging/compose.yml` (the pinned Juice Shop and two tiny `python-slim`
servers, started on an internal network of their own, so that no fake host has a route out of Docker, and removed with the run); the only listener on this host is a socket the test opens
itself on an ephemeral port and closes again. The tests are real runs of the pinned tools; the guard and the proxy are the plugin's own.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import egress  # noqa: E402
import provision  # noqa: E402

API = harness.APIQA
LIVE = harness.FIXTURES / "live"
STAGING_PORT = 3000
DENIED = re.compile(r"TCP_DENIED(?:_ABORTED)?/403")       # a refusal; `_ABORTED` when the client hung up before Squid finished the error page


def api(live, *args, timeout=1800.0):
    done = live.script(API / "api_cmd.py", *args, timeout=timeout)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else {}), done.stderr


class Listener:
    """A short-lived listener of the test on an ephemeral port of one address of this host (the one the probe targets, never every
    interface: this server has public ones), closed when the block ends. It accepts and closes."""

    def __init__(self, address):
        self.address = address

    def __enter__(self):
        self.sock = socket.socket()
        self.sock.bind((self.address, 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.accepted = 0
        self._stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        return self

    def _serve(self):
        self.sock.settimeout(0.3)
        while not self._stop:
            try:
                conn, _addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted += 1
            conn.close()

    def __exit__(self, *_exc):
        self._stop = True
        self.thread.join(timeout=5.0)
        self.sock.close()


def this_hosts_address():
    """The address this host would use to leave it (a UDP connect sends nothing): the address of this host that a container on a
    network with a route out would reach the listener at."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]
    finally:
        probe.close()


# runs in a hand-made `python-slim` client (it is not a scanner, so `docker_argv` does not offer it the networks): argv is
# `address:port` pairs; prints the number of default routes of the container, then `address:port | CONNECTED` or the error
CONNECT_CLIENT = r'''
import socket, sys
defaults = [l.split()[0] for l in open("/proc/net/route").read().splitlines()[1:] if l.split()[1] == "00000000"]
print("default routes | %d" % len(defaults))
for pair in sys.argv[1:]:
    host, port = pair.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=4).close()
        print("%s | CONNECTED" % pair)
    except OSError as exc:
        print("%s | %s" % (pair, type(exc).__name__ + ": " + str(exc)))
'''


class Network(unittest.TestCase):
    def setUp(self):
        harness.require_live(self)
        for tool in ("squid", "python-slim", "hurl"):
            harness.need_tool(tool)
        self.lock = provision.load_lock()

    # ---- helpers
    def hurl(self, live, network, name, text, *flags):
        """The pinned Hurl on `network` as a real scanner container (`docker_argv`), one file; (exit code, output)."""
        folder = live.root / "probe"
        folder.mkdir(mode=0o755, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
        argv = provision.docker_argv("hurl", ["--test", "--no-color", "--connect-timeout", "6", "--max-time", "15", *flags, "/in/" + name],
                                     lock=self.lock, network=network, mounts=[provision.Mount(folder, "/in", "ro")],
                                     labels={provision.RUN_LABEL: live.run_id})
        code, out, err = provision.run_command(argv, timeout=120.0)
        return code, out + err

    def connect_from(self, live, network, *pairs):
        """`{pair: 'CONNECTED' or the error}` for TCP connects made from a labelled, capped `python-slim` client on `network`."""
        folder = live.root / "client"
        folder.mkdir(mode=0o755, exist_ok=True)
        (folder / "connect.py").write_text(CONNECT_CLIENT, encoding="utf-8")
        os.chmod(str(folder / "connect.py"), 0o644)
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64",
                "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id), "-v", "%s:/c:ro" % folder.resolve(),
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", self.lock),
                "/c/connect.py", *pairs]
        code, out, err = provision.run_command(argv, timeout=120.0)
        self.assertEqual(code, 0, err[-500:])
        return {line.split(" | ")[0]: line.split(" | ")[1] for line in out.splitlines() if " | " in line}

    def staging(self, live):
        fake = harness.Staging(live)
        fake.up()
        return fake

    def address_of(self, live, service):
        _code, out, _err = harness.docker("inspect", "--format", "{{(index .NetworkSettings.Networks \"qa-%s_fake\").IPAddress}}"
                                          % live.run_id, "%s-%s-1" % ("qa-%s-staging" % live.run_id, service))
        return out.strip()

    def proxy_lines(self, live, wanted, seconds=20.0):
        import time
        deadline = time.monotonic() + seconds
        while True:
            _code, out, err = harness.docker("logs", egress.proxy_name(live.run_id), timeout=60.0)
            lines = [l for l in (out + err).splitlines() if "TCP_" in l]
            if all(any(w in l for l in lines) for w in wanted) or time.monotonic() > deadline:
                return lines
            time.sleep(0.5)

    # ---- the tests
    def test_squid_config_loads(self):
        live = harness.project(self)
        pairs = [egress.Allowed(harness.STAGING_HOST, STAGING_PORT), egress.Allowed(harness.XSS_HOST, 8080)]
        conf = egress._write_conf(live.root, live.run_id, egress.squid_conf(pairs))
        egress.parse_config(live.run_id, conf, lock=self.lock)
        text = conf.read_text(encoding="utf-8")
        self.assertIn("dstdomain " + harness.STAGING_HOST, text)
        self.assertNotIn(harness.OTHER_HOST, text)
        bad = egress._write_conf(live.root, live.run_id, text + "no_such_directive 1\n")
        with self.assertRaises(egress.EgressError) as caught:
            egress.parse_config(live.run_id, bad, lock=self.lock)
        print("squid -k parse: the generated configuration for %d pairs is accepted; one extra unknown directive is refused: %s"
              % (len(pairs), str(caught.exception)[:140]))
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_scanner_cannot_reach_an_unlisted_host(self):
        live = harness.project(self)
        fake = self.staging(live)
        staging_ip = self.address_of(live, "staging")
        self.assertTrue(staging_ip, "the staging container has no address on the fake network")
        # the proxy lists the staging host and its port, nothing else
        started = egress.start(live.root, live.run_id, [egress.Allowed(harness.STAGING_HOST, STAGING_PORT)], lock=self.lock)
        self.assertTrue(fake.attach())
        proxy = ["--proxy", started.proxy_url]
        results = {}
        code, out = self.hurl(live, started.network, "listed.hurl",
                              "GET http://%s:%d/rest/admin/application-version\nHTTP 200\n" % (harness.STAGING_HOST, STAGING_PORT), *proxy)
        results["through the proxy to the listed staging host"] = code
        self.assertEqual(code, 0, out[-600:])
        code, out = self.hurl(live, started.network, "unlisted.hurl",
                              "GET http://%s:8080/\nHTTP 403\n" % harness.OTHER_HOST, *proxy)
        results["to a second fake host (not listed)"] = code
        self.assertEqual(code, 0, out[-600:])
        code, out = self.hurl(live, started.network, "literal.hurl", "GET http://%s:%d/\nHTTP 403\n" % (staging_ip, STAGING_PORT), *proxy)
        results["to the staging host by its IP address"] = code
        self.assertEqual(code, 0, out[-600:])
        code, out = self.hurl(live, started.network, "port.hurl", "GET http://%s:8080/\nHTTP 403\n" % harness.STAGING_HOST, *proxy)
        results["to another port of the listed host"] = code
        self.assertEqual(code, 0, out[-600:])
        # a tool that ignores its proxy setting gets no connection at all: the network has no other route
        code, out = self.hurl(live, started.network, "noproxy.hurl",
                              "GET http://%s:%d/rest/admin/application-version\nHTTP 200\n" % (harness.STAGING_HOST, STAGING_PORT),
                              "--noproxy", "*")
        results["the same request with the proxy switched off"] = code
        self.assertNotEqual(code, 0, "a request that bypassed the proxy succeeded: %s" % out[-300:])
        self.assertIn("(6) Could not resolve host: %s" % harness.STAGING_HOST, out)           # the scanner network has no name for it either
        lines = self.proxy_lines(live, ["TCP_MISS/200", "other.example.test", staging_ip, ":8080"])
        denied = [l for l in lines if DENIED.search(l)]
        for needle in (harness.OTHER_HOST, staging_ip, harness.STAGING_HOST + ":8080"):
            self.assertTrue(any(needle in l for l in denied), (needle, lines))
        self.assertTrue(any("TCP_MISS/200" in l and harness.STAGING_HOST in l for l in lines), lines)
        # a redirect from a listed host to an unlisted host and to an IP literal: the proxy refuses the second hop
        again = egress.start(live.root, live.run_id, [egress.Allowed(harness.OTHER_HOST, 8080)], lock=self.lock)
        self.assertTrue(fake.attach())
        for label, target in (("to the unlisted staging host", "http://%s:%d/" % (harness.STAGING_HOST, STAGING_PORT)),
                              ("to an IP literal", "http://%s:%d/" % (staging_ip, STAGING_PORT))):
            code, out = self.hurl(live, again.network, "redirect.hurl",
                                  "GET http://%s:8080/go?to=%s\nHTTP 403\n" % (harness.OTHER_HOST, target), "--location", "--proxy", again.proxy_url)
            results["a redirect from a listed host " + label] = code
            self.assertEqual(code, 0, out[-600:])
        lines = self.proxy_lines(live, ["TCP_MISS/302", "TCP_DENIED"], seconds=10.0)
        self.assertTrue(any("TCP_MISS/302" in l and harness.OTHER_HOST in l for l in lines), lines)
        self.assertTrue(any(DENIED.search(l) and harness.STAGING_HOST in l for l in lines), lines)
        self.assertTrue(any(DENIED.search(l) and staging_ip in l for l in lines), lines)
        for label, code in sorted(results.items()):
            print("%-52s hurl exit %d" % (label, code))
        for line in [l for l in lines if "TCP_DENIED" in l or "TCP_MISS/302" in l][:6]:
            print("proxy log: " + line)
        fake.down()
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_scanner_cannot_reach_a_host_port(self):
        """L61: the gateway is isolated, so there is no gateway address to test; the probe uses the addresses a container could use to
        reach this host (its own address, the default bridge's gateway, and the would-be gateway of the scanner network), with a
        listener that this test started on this host's own address (and only on it)."""
        live = harness.session(self)
        harness.with_staging(live)
        fake = self.staging(live)
        control = "qa-%s_control" % live.run_id
        self.assertEqual(harness.docker("network", "create", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id), control)[0], 0)
        started = egress.start(live.root, live.run_id, [egress.Allowed(harness.STAGING_HOST, STAGING_PORT)], lock=self.lock)
        host = this_hosts_address()
        _code, out, _err = harness.docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
        bridge_gateway = out.strip()
        scan_network = "qa-%s_qa_scan" % live.run_id
        shown = {}
        for label, network in (("egress_in", started.network), ("qa_scan", scan_network)):
            info = json.loads(harness.docker("network", "inspect", network)[1])[0]
            self.assertTrue(info["Internal"], network)
            configs = info["IPAM"]["Config"] or []
            self.assertTrue(all(not c.get("Gateway") for c in configs), (network, configs))
            subnet = configs[0]["Subnet"]
            would_be = re.sub(r"\.0/\d+$", ".1", subnet)
            shown[label] = (network, would_be)
            holders = {c["IPv4Address"].split("/")[0]: c["Name"] for c in (info.get("Containers") or {}).values()}
            print("%s: no gateway in the address configuration; %s is held by %s" % (
                label, would_be, ("the container " + holders[would_be]) if would_be in holders else "no container (and not the host)"))
            self.assertTrue(would_be not in holders or holders[would_be].startswith("qa-%s" % live.run_id), holders)
        with Listener(host) as listener:
            port = listener.port
            # the listener answers from this host itself. A container on an ordinary bridge network cannot reach it either on this
            # server (the host firewall drops what a container sends to the host), so that is no control for the network: the
            # difference is how it fails. An ordinary network has a default route and the connection dies by timeout (the firewall);
            # a scanner network has no route at all and the connection fails at once with "Network is unreachable".
            with socket.create_connection((host, port), timeout=5):
                pass
            control_answer = self.connect_from(live, control, "%s:%d" % (host, port))
            print("control: the listener answers on this host; from a container on an ordinary bridge network, %s:%d: %s (default routes: %s)"
                  % (host, port, control_answer["%s:%d" % (host, port)], control_answer["default routes"]))
            self.assertEqual(control_answer["default routes"], "1")
            self.assertNotIn("unreachable", control_answer["%s:%d" % (host, port)].lower())
            accepted_before = listener.accepted
            for label, (network, would_be) in sorted(shown.items()):
                pairs = ["%s:%d" % (host, port), "%s:%d" % (would_be, port)] + (["%s:%d" % (bridge_gateway, port)] if bridge_gateway else [])
                answers = self.connect_from(live, network, *pairs)
                for pair, answer in sorted(answers.items()):
                    print("from %-9s %-24s %s" % (label, pair, answer))
                self.assertEqual(answers["default routes"], "0", "a scanner network has a default route: %s" % label)
                for pair in pairs:
                    self.assertNotEqual(answers[pair], "CONNECTED", "%s reached %s on this host" % (label, pair))
                for pair in ("%s:%d" % (host, port),) + (("%s:%d" % (bridge_gateway, port),) if bridge_gateway else ()):
                    self.assertIn("unreachable", answers[pair].lower(), "%s: no route was the reason for %s" % (label, pair))
            # a real scanner, with its proxy switched off, on the egress network: this host's address and the would-be gateway
            for pair in ("%s:%d" % (host, port), "%s:%d" % (shown["egress_in"][1], port)):
                code, out = self.hurl(live, started.network, "host.hurl", "GET http://%s/\nHTTP 200\n" % pair, "--noproxy", "*")
                self.assertNotEqual(code, 0, out[-300:])
                self.assertRegex(out, r"\(7\) Failed to connect to %s after [0-9] ms" % re.escape(pair))        # at once: no route, no timeout
                print("hurl (proxy off) on egress_in to %-22s exit %d" % (pair, code))
            # and through the proxy: the proxy refuses a destination it does not list, this host's address included
            code, out = self.hurl(live, started.network, "viaproxy.hurl", "GET http://%s:%d/\nHTTP 403\n" % (host, port), "--proxy", started.proxy_url)
            self.assertEqual(code, 0, out[-400:])
            self.assertEqual(listener.accepted, accepted_before, "the listener saw a connection from a scanner network")
            print("the listener accepted %d connection(s) since the control: none came from a scanner network" % (listener.accepted - accepted_before))
        fake.down()
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_staging_api_run_through_the_proxy(self):
        for tool in ("schemathesis", "debian-slim", "cats"):
            harness.need_tool(tool)
        live = harness.project(self)
        harness.with_staging(live, rps=50, burst=100)
        fake = self.staging(live)
        shutil.copyfile(str(LIVE / "openapi.yaml"), str(live.root / "openapi.yaml"))
        shutil.copyfile(str(LIVE / "hurl" / "catalogue.hurl"), str(live.root / "catalogue.hurl"))
        target = harness.STAGING_BASE
        results = {}
        with harness.ProxyLog(live.run_id) as proxy:
            code, out, err = api(live, "hurl", "--run", live.run_id, "--target", target, "--file", "catalogue.hurl", "--role", "shopper")
            results["hurl"] = (code, out.get("exit"), out.get("status"))
            self.assertEqual((code, out["exit"]), (0, 4), err[-800:])                 # Hurl 4: the file's last assertion is wrong on purpose
            code, out, err = api(live, "schemathesis", "--run", live.run_id, "--target", target, "--spec", "openapi.yaml",
                                 "--phases", "examples,fuzzing", "--max-examples", "3", "--operation", "GET /rest/products/search",
                                 "--role", "shopper", "--seed", "7")
            results["schemathesis"] = (code, out.get("exit"), out.get("status"))
            self.assertEqual(code, 0, err[-800:])
            self.assertIn(out["exit"], (0, 1), out)
            code, out, err = api(live, "cats", "--run", live.run_id, "--target", target, "--spec", "openapi.yaml",
                                 "--paths", "/api/Products", "--role", "shopper")
            results["cats"] = (code, out.get("exit"), out.get("status"))
            self.assertEqual(code, 0, err[-800:])
        for tool, row in sorted(results.items()):
            print("staging %-13s wrapper exit %s, tool exit %s" % ((tool,) + row[:2]))
        served = proxy.matching("TCP_MISS/200", harness.STAGING_HOST)
        denied = proxy.matching("TCP_DENIED")
        print("proxy log: %d requests to %s answered through the proxy, %d refused" % (len(served), harness.STAGING_HOST, len(denied)))
        self.assertGreater(len(served), 20, "the tools sent too little through the proxy")
        # CATS also sends methods that no server expects: Squid answers its own cache-management method PURGE with a 403 whatever the
        # configuration lists, so that is the one refusal that is not about a destination
        for line in denied:
            print("proxy refused: " + line[line.index("TCP_DENIED"):])
        self.assertEqual([l for l in denied if " PURGE " not in l], [], denied[:3])
        # each tool's own result folder shows a run that reached the host (a refused or unreachable target leaves no response)
        hurl = next((live.runs_dir() / "api" / "hurl").iterdir()) / "report.json"
        self.assertIn(harness.STAGING_HOST, hurl.read_text())
        token = live.env[harness.ROLE_TOKEN_ENV]
        for path in live.runs_dir().rglob("*"):
            if path.is_file() and path.name != "invocation.json":
                self.assertNotIn(token, path.read_text(errors="replace"), path.name)
        self.assertEqual(harness.sandbox.tool_containers(live.root, live.run_id), [])
        fake.down()
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_staging_scanners_run_through_the_proxy(self):
        """ZAP, Nuclei and dalfox against the fake staging host: each wrapper starts the proxy for the one origin the guard allowed,
        the tool gets only its own proxy option (ZAP `env.proxy`, Nuclei `-proxy`, dalfox `--proxy`), and the scan finds its target
        although the container's network has no other route."""
        for tool in ("zap", "nuclei", "nuclei-templates", "dalfox"):
            harness.need_tool(tool)
        from test_live_zap import zap
        from test_live_nuclei import nuclei
        from test_live_dalfox import replay, store
        from test_dast_cmd import make_candidate
        live = harness.project(self)
        harness.with_staging(live, classes=("observe", "mutate", "active-scan", "exploit"), hosts=(harness.STAGING_HOST, harness.XSS_HOST),
                             exploit=True)
        fake = self.staging(live)
        base = harness.STAGING_BASE + "/"
        (live.root / "urls.txt").write_text("\n".join([base, base + "rest/products/search?q=apple", base + "api/Products?q=a"]) + "\n")
        reflect = store(live, *make_candidate("zap", "zap-40012", "http://%s:8080/raw?q=hello" % harness.XSS_HOST, "q"))
        results = {}
        with harness.ProxyLog(live.run_id) as proxy:
            code, out, err = zap(live, "--target", base, "--mode", "baseline", "--max-minutes", "4")
            results["zap"] = (code, out.get("status"), out.get("results"))
            self.assertEqual((code, out["status"]), (0, "ran"), err[-800:])
            self.assertGreater(out["results"], 0)
            code, out, err = nuclei(live, "--target", base, "--urls", "urls.txt", "--max-minutes", "5")
            results["nuclei"] = (code, out.get("status"), out.get("results"))
            self.assertEqual((code, out["status"]), (0, "ran"), err[-800:])
            code, out, err = replay(live, reflect)
            results["dalfox"] = (code, out.get("status"), out.get("reproduced"))
            self.assertEqual(code, 0, err[-800:])
            self.assertEqual((out["replayer"], out["completed"], out["reproduced"]), ("dalfox", True, True), out)
        for tool, row in sorted(results.items()):
            print("staging %-7s wrapper exit %s, status %s, results/reproduced %s" % ((tool,) + row))
        for host in (harness.STAGING_HOST, harness.XSS_HOST):
            served = proxy.matching("TCP_MISS", host)
            print("proxy log: %d requests to %s went through the proxy" % (len(served), host))
            self.assertGreater(len(served), 3, host)
        denied = proxy.matching("TCP_DENIED")
        for line in denied[:6]:
            print("proxy refused: " + line[line.index("TCP_DENIED"):])
        self.assertEqual([l for l in denied if harness.STAGING_HOST not in l and harness.XSS_HOST not in l and "example.test" in l], [])
        self.assertEqual(harness.sandbox.tool_containers(live.root, live.run_id), [])
        fake.down()
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_nothing_is_left_after_down(self):
        live = harness.project(self)
        harness.with_staging(live)
        fake = self.staging(live)
        egress.start(live.root, live.run_id, [egress.Allowed(harness.STAGING_HOST, STAGING_PORT)], lock=self.lock)
        self.assertTrue(fake.attach())
        before = live.labelled()
        self.assertTrue(before["containers"] and before["networks"], before)
        print("before down: %d containers, %d networks carry the run label" % (len(before["containers"]), len(before["networks"])))
        listed = live.sandbox("status", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertTrue([r for r in json.loads(listed.stdout) if r.get("run") == live.run_id])
        fake.down()
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        for argv in (["ps", "-a", "--filter", "label=%s=%s" % (provision.RUN_LABEL, live.run_id), "-q"],
                     ["network", "ls", "--filter", "label=%s=%s" % (provision.RUN_LABEL, live.run_id), "-q"],
                     ["volume", "ls", "--filter", "label=%s=%s" % (provision.RUN_LABEL, live.run_id), "-q"]):
            self.assertEqual(harness.docker(*argv)[1].strip(), "", argv)
        print("after down: no container, network or volume carries the run label")

    def test_down_alone_removes_everything_the_run_created(self):
        """Everything the plugin's own commands create for a run, plus a labelled volume and a labelled tool container, exists before
        `sandbox.py down` and is gone after `down` alone (no harness cleanup in between); then the temporary project folder goes with the
        harness's own cleanup. The fake staging hosts are not part of this: they are a Compose project of the harness, and its
        `Staging.down` is the harness's job (`test_nothing_is_left_after_down`, the failing test below)."""
        harness.ensure_demo_images()
        live = harness.project(self)
        run = live.run_id
        compose = (
            "services:\n  web:\n    image: %s\n    pull_policy: never\n    command: [\"python3\", \"-c\", %s]\n    ports:\n"
            "      - \"8080\"\n    volumes:\n      - data:%s\nvolumes:\n  data:\n    labels:\n      %s: \"%s\"\n"
            % (provision.image_ref("python-slim", self.lock), json.dumps(harness.REDIRECTOR), "/".join(("", "mnt", "demo")), provision.RUN_LABEL, run))
        (live.root / "volume.yml").write_text(compose, encoding="utf-8")
        done = live.sandbox("up", "--run", run, "--compose", "volume.yml", timeout=600.0)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        egress.start(live.root, run, [egress.Allowed(harness.STAGING_HOST, STAGING_PORT)], lock=self.lock)
        argv = provision.docker_argv("python-slim", ["-c", "import time; time.sleep(600)"], lock=self.lock, entrypoint="python3", detach=True,
                                     labels={provision.RUN_LABEL: run, harness.sandbox.TOOL_LABEL: "python-slim"})
        code, _out, err = provision.run_command(argv, timeout=60.0)
        self.assertEqual(code, 0, err[-300:])
        before = live.labelled()
        print("before down: %s" % {k: len(v) for k, v in before.items()})
        self.assertEqual(len(before["volumes"]), 1, before)
        self.assertTrue(any(n.endswith("-web-1") for n in before["containers"]), before)
        self.assertTrue(any(n.endswith("-fwd") for n in before["containers"]), before)
        self.assertTrue(any(n.endswith("-egress") for n in before["containers"]), before)
        self.assertEqual(len(harness.sandbox.tool_containers(live.root, run, tool="python-slim")), 1)
        self.assertTrue(any(n.endswith("_egress_in") for n in before["networks"]) and any(n.endswith("_egress_out") for n in before["networks"]), before)
        done = live.sandbox("down", "--run", run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        print("after down alone: no container, network or volume carries the run label")
        self.assertTrue(live.root.exists())
        self.doCleanups()                                                     # the harness's own cleanup: the temporary folder
        self.assertFalse(live.root.exists(), "the temporary project folder is still there")
        print("after the cleanup: the temporary project folder is gone")

    def test_a_test_that_fails_midway_still_leaves_nothing(self):
        """P18: a test that raises after it started the fake hosts, the proxy and a tool container still removes every object by label
        and its folder. The failing test is a real test case run by a nested runner."""
        captured = {}
        outer = self

        class Failing(unittest.TestCase):
            def test_it(self):
                live = harness.project(self)
                captured["run"], captured["root"] = live.run_id, live.root
                harness.with_staging(live)
                fake = harness.Staging(live)
                fake.up()
                egress.start(live.root, live.run_id, [egress.Allowed(harness.STAGING_HOST, STAGING_PORT)], lock=outer.lock)
                argv = provision.docker_argv("python-slim", ["-c", "import time; time.sleep(600)"], lock=outer.lock, entrypoint="python3",
                                             detach=True, labels={provision.RUN_LABEL: live.run_id, harness.sandbox.TOOL_LABEL: "python-slim"})
                provision.run_command(argv, timeout=60.0)
                captured["before"] = live.labelled()
                self.fail("on purpose, midway")

        import io
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(unittest.defaultTestLoader.loadTestsFromTestCase(Failing))
        self.assertEqual((len(result.failures), len(result.errors)), (1, 0))
        self.assertIn("on purpose", result.failures[0][1])
        before = captured["before"]
        print("when the test failed: %s were labelled" % {k: len(v) for k, v in before.items()})
        self.assertTrue(before["containers"] and before["networks"], before)
        self.assertEqual(harness.labelled_objects(captured["run"]), {"containers": [], "networks": [], "volumes": []})
        self.assertFalse(captured["root"].exists())
        print("after the failure: no container, network or volume carries the run label, and the folder is gone")


if __name__ == "__main__":
    unittest.main()
