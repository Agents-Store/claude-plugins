"""Plan 3 task 4, live: the per-run Squid proxy, hardened, with two demo servers behind it. Everything stays inside Docker.

The proxy is the pinned `squid` image started by `egress.start` (read-only root, no capabilities, no new privileges, no
published port). Two tiny servers from the pinned `python-slim` image sit on the outbound network under the names
`allowed.example.test` and `other.example.test`. A `python-slim` client on the internal network asks through the proxy:
the listed host answers, an unlisted host and IP literals are refused with `TCP_DENIED`, a CONNECT to a port that is not
listed is refused, and a direct connection without the proxy has no route. `python-slim` is not in `SCAN_NET_TOOLS`, so
the client and the servers are created here without `docker_argv`, labelled and capped by hand. A second `start` replaces the first. The cleanup removes everything the run created.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import egress  # noqa: E402
import provision  # noqa: E402

DEMO_SERVER = (
    "import http.server as h\n"
    "class R(h.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(200); self.end_headers(); self.wfile.write(b'hello from NAME')\n"
    "    def log_message(self, *a): pass\n"
    "h.HTTPServer(('', 80), R).serve_forever()\n")

# runs inside the client container (python-slim: standard library only). argv: proxy host, the demo server's address on
# the outbound network (reachable only through the proxy)
CLIENT = r'''
import socket, sys
proxy, ip = sys.argv[1], sys.argv[2]


def ask(payload, whole):
    sock = socket.create_connection((proxy, 3128), timeout=10)
    sock.sendall(payload.encode())
    data = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
            if not whole:
                break
    except socket.timeout:
        pass
    sock.close()
    text = data.decode("latin-1").replace("\r", "")
    return text.split("\n", 1)[0], " ".join(text.split("\n"))[-100:]


def get(label, target, host):
    status, body = ask("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % (target, host), True)
    print("%s | %s | %s" % (label, status, body))


def connect(label, hostport):
    status, _ = ask("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (hostport, hostport), False)
    print("%s | %s" % (label, status))


def direct(label, host):
    try:
        socket.create_connection((host, 80), timeout=5).close()
        print("%s | CONNECTED" % label)
    except OSError as exc:
        print("%s | %s" % (label, exc))


get("GET allowed host", "http://allowed.example.test/", "allowed.example.test")
get("GET unlisted host", "http://other.example.test/", "other.example.test")
get("GET IPv4 literal", "http://%s/" % ip, ip)
get("GET IPv6 literal", "http://[fd00::1]/", "[fd00::1]")
connect("CONNECT listed port", "allowed.example.test:80")
connect("CONNECT unlisted port", "allowed.example.test:443")
connect("CONNECT unlisted host", "other.example.test:80")
direct("DIRECT to the server's address", ip)
direct("DIRECT by name", "allowed.example.test")
'''


class EgressLive(unittest.TestCase):
    def sh(self, *args, timeout=120.0):
        code, out, err = harness.docker(*args, timeout=timeout)
        self.assertEqual(code, 0, "docker %s: %s" % (" ".join(args[:3]), err.strip()[-400:]))
        return out

    def demo_server(self, live, name, network, lock):
        argv = ["run", "-d", "--pull", "never", "--network", network, "--network-alias", name + ".example.test",
                "--name", "qa-%s-demo-%s" % (live.run_id, name), "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id),
                "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--cpus", "1",
                "--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64", "--user", "1000:1000",
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", lock),
                "-c", DEMO_SERVER.replace("NAME", name)]
        self.sh(*argv)

    def address(self, live, container, network):
        out = self.sh("inspect", container, "--format", "{{(index .NetworkSettings.Networks \"%s\").IPAddress}}" % network)
        return out.strip()

    def client(self, live, lock, started, ip):
        """A client on the internal network, labelled and capped by hand: `python-slim` may not join `egress_in`."""
        folder = live.root / "client"
        folder.mkdir(mode=0o755, exist_ok=True)
        script = folder / "client.py"
        script.write_text(CLIENT, encoding="utf-8")
        os.chmod(str(script), 0o644)
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", started.network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m",
                "--pids-limit", "64", "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id),
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m", "-v", "%s:/c:ro" % folder.resolve(),
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", lock),
                "/c/client.py", started.container, ip]
        code, out, err = provision.run_command(argv, timeout=180.0)
        self.assertEqual(code, 0, err[-600:])
        return {line.split(" | ")[0]: line.split(" | ")[1:] for line in out.splitlines() if " | " in line}

    # A refusal is `TCP_DENIED/403`, or `TCP_DENIED_ABORTED/403` when the client closed the connection before Squid had written its whole error
    # page (a CONNECT that was answered 403 and dropped at once, which is what the test's client does under load). Both are a denial.
    DENIED = re.compile(r"TCP_DENIED(?:_ABORTED)?/403")

    def proxy_log(self, live, denied, served, seconds=20.0):
        """The proxy's access-log lines, read until every needle of `denied` stands in a denial line and every needle of `served` in some line
        (Squid writes a line when its transaction ends, which can be after the client has its answer), or until `seconds` have passed."""
        deadline = time.monotonic() + seconds
        while True:
            _code, out, err = harness.docker("logs", egress.proxy_name(live.run_id), timeout=60.0)
            lines = [l for l in (out + err).splitlines() if "TCP_" in l]
            complete = (all(any(w in l and self.DENIED.search(l) for l in lines) for w in denied)
                        and all(any(w in l for l in lines) for w in served))
            if complete or time.monotonic() > deadline:
                return lines
            time.sleep(0.5)

    def test_egress_live(self):
        harness.require_live(self)
        for tool in ("squid", "python-slim"):
            harness.need_tool(tool)
        live = harness.project(self)
        lock = provision.load_lock()
        run = live.run_id
        pairs = [egress.Allowed("allowed.example.test", 80)]

        # 1. `squid -k parse` on the generated configuration, and on one that Squid must refuse
        conf = egress._write_conf(live.root, run, egress.squid_conf(pairs))
        egress.parse_config(run, conf, lock=lock)
        bad = egress._write_conf(live.root, run, egress.squid_conf(pairs) + "no_such_directive 1\n")
        with self.assertRaises(egress.EgressError) as caught:
            egress.parse_config(run, bad, lock=lock)
        print("squid -k parse, good configuration: accepted; bad one: %s" % str(caught.exception)[:160])

        # 2. the proxy with its two networks, then the demo servers on the outbound network
        started = egress.start(live.root, run, pairs, lock=lock)
        self.assertEqual(started.proxy_url, "http://qa-%s-egress:3128" % run)
        self.demo_server(live, "allowed", egress.network_out(run), lock)
        self.demo_server(live, "other", egress.network_out(run), lock)
        ip = self.address(live, "qa-%s-demo-allowed" % run, egress.network_out(run))
        self.assertTrue(ip)

        # the proxy is hardened and publishes nothing; the internal network has no gateway
        inspected = json.loads(self.sh("inspect", started.container))[0]
        host = inspected["HostConfig"]
        self.assertTrue(host["ReadonlyRootfs"])
        self.assertEqual(host["CapDrop"], ["ALL"])
        self.assertIn("no-new-privileges", " ".join(host["SecurityOpt"] or []))
        self.assertFalse(host.get("PortBindings"))
        self.assertFalse(inspected["NetworkSettings"].get("Ports") and any(inspected["NetworkSettings"]["Ports"].values()))
        self.assertEqual(inspected["Config"]["User"], "584792:584792")
        net = json.loads(self.sh("network", "inspect", started.network))[0]
        self.assertTrue(net["Internal"])
        self.assertTrue(all(not c.get("Gateway") for c in (net["IPAM"]["Config"] or [])), net["IPAM"])
        print("proxy: read-only root, caps dropped, no-new-privileges, user %s, no published port; %s is internal with no gateway"
              % (inspected["Config"]["User"], started.network))

        # 3. the client on the internal network
        got = self.client(live, lock, started, ip)
        for label, answer in sorted(got.items()):
            print("%-34s %s" % (label, " | ".join(answer)))
        self.assertIn("200", got["GET allowed host"][0])
        self.assertIn("hello from allowed", got["GET allowed host"][1])
        for label in ("GET unlisted host", "GET IPv4 literal", "GET IPv6 literal", "CONNECT unlisted port",
                      "CONNECT unlisted host"):
            self.assertIn("403", got[label][0], label)
        self.assertIn("200", got["CONNECT listed port"][0])
        for label in [l for l in got if l.startswith("DIRECT")]:
            self.assertNotEqual(got[label][0], "CONNECTED", label)
        self.assertEqual(len([l for l in got if l.startswith("DIRECT")]), 2)

        # the proxy's own log shows the refusals and the one answer
        refused = ["http://other.example.test/", "http://%s/" % ip, "http://[fd00::1]/", "allowed.example.test:443", "other.example.test:80"]
        lines = self.proxy_log(live, refused, ["TCP_MISS/200"])
        denied = [l for l in lines if self.DENIED.search(l)]
        for needle in refused:
            self.assertTrue(any(needle in l for l in denied), (needle, denied, lines))
        self.assertTrue(any("TCP_MISS/200" in l and "http://allowed.example.test/" in l for l in lines), lines)
        for line in denied:
            print("proxy log: " + line)
        print("proxy log: " + [l for l in lines if "TCP_MISS/200" in l][0])

        # 4. status lists the egress objects
        done = live.sandbox("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        listed = {(r["project"], r.get("kind")) for r in json.loads(done.stdout) if r.get("run") == run}
        self.assertIn((egress.proxy_name(run), "tool"), listed)
        self.assertIn((egress.network_in(run), "network"), listed)
        self.assertIn((egress.network_out(run), "network"), listed)

        # 5. a second start replaces the first: exactly the new pairs, never a union
        again = egress.start(live.root, run, [egress.Allowed("other.example.test", 80)], lock=lock)
        self.assertEqual(again.container, started.container)
        got = self.client(live, lock, again, ip)
        print("after the second start (other.example.test only): GET allowed host -> %s; GET other host -> %s"
              % (got["GET allowed host"][0], got["GET unlisted host"][0]))
        self.assertIn("403", got["GET allowed host"][0])         # the first pair is gone: never a union
        self.assertIn("200", got["GET unlisted host"][0])       # `GET unlisted host` asks for other.example.test
        self.assertNotIn("allowed.example.test", conf.parent.joinpath("squid.conf").read_text(encoding="utf-8"))

        # 6. down removes the proxy, both networks and the demo servers
        done = live.sandbox("down", "--run", run)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        print("after down: nothing carries the label %s=%s" % (provision.RUN_LABEL, run))


class TmpfsLive(unittest.TestCase):
    """Controller ruling D1: a tmpfs that `docker_argv` mounts over an image folder belongs to the container user, so a user
    that is not root can write it (on Docker 29 it stays root:0755 without `uid` and `gid`)."""

    PROBE = (
        'for my $d (@ARGV) { my @s = stat($d); printf "%s %04o uid=%d gid=%d ", $d, $s[2] & 07777, $s[4], $s[5]; '
        'if (open(my $f, ">", "$d/probe")) { print "write-ok\n" } else { print "write-FAILED: $!\n" } }')

    def probe(self, live, lock, user, folders):
        # the image's own run, log and spool folders are root-owned 0755 inside the pinned Squid image
        argv = provision.docker_argv("squid", ["-e", self.PROBE] + folders, lock=lock, network="none", entrypoint="perl",
                                     user=user, tmpfs=folders, labels={provision.RUN_LABEL: live.run_id})
        code, out, err = provision.run_command(argv, timeout=120.0)
        self.assertEqual(code, 0, err[-400:])
        return out.strip().splitlines(), argv

    def test_a_tmpfs_is_writable_by_a_user_that_is_not_root(self):
        harness.require_live(self)
        harness.need_tool("squid")
        live = harness.project(self)
        lock = provision.load_lock()
        folders = ["/" + "/".join(parts) for parts in (("run",), ("var", "log", "squid"), ("var", "spool", "squid"))]
        for user in ("584792:584792", "1000:1000", "1000"):
            lines, argv = self.probe(live, lock, user, folders)
            uid = user.split(":")[0]
            tmpfs = [argv[i + 1] for i, w in enumerate(argv) if w == "--tmpfs" and not argv[i + 1].startswith("/tmp:")]
            for line in lines:
                print("user %-12s %s" % (user, line))
            self.assertEqual(len(lines), 3)
            for line in lines:
                self.assertIn("write-ok", line)
                self.assertIn("uid=" + uid, line)
            self.assertTrue(all(("uid=" + uid) in t for t in tmpfs), tmpfs)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})


if __name__ == "__main__":
    unittest.main()
