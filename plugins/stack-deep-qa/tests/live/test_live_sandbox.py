"""LEDGER:145, 160 and the HOME check of plan 3 task 2: the sandbox on the demo Compose file, mail through a real Mailpit."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402


# runs inside a `python-slim` client container on the run's scan network: what a name resolves to there, or why it does not
DNS_CLIENT = (
    "import socket, sys, time\n"
    "for name in sys.argv[1:]:\n"
    "    start = time.monotonic()\n"
    "    try:\n"
    "        found = sorted({a[4][0] for a in socket.getaddrinfo(name, None)})\n"
    "        print(name + ' | resolved | ' + ','.join(found) + ' | %.1f' % (time.monotonic() - start))\n"
    "    except OSError as exc:\n"
    "        print(name + ' | failed | ' + type(exc).__name__ + ' | %.1f' % (time.monotonic() - start))\n")


# runs inside a container: its routes, the interfaces that carry one, and whether a connection to each `host:port` argument can be made
PROBE = (
    "import errno, os, socket, sys\n"
    "rows = open('/proc/net/route').read().splitlines()[1:]\n"
    "print('default-route | ' + ','.join(r.split()[0] + '>' + r.split()[2] for r in rows if r.split()[1] == '00000000'))\n"
    "print('routed | ' + ','.join(sorted({r.split()[0] for r in rows})))\n"           # the interfaces that carry a route (the kernel's tunnel devices carry none)
    "for target in sys.argv[1:]:\n"
    "    host, _, port = target.rpartition(':')\n"
    "    try:\n"
    "        socket.create_connection((host, int(port)), timeout=3).close()\n"
    "        print(target + ' | connected | ')\n"
    "    except OSError as exc:\n"
    "        print(target + ' | failed | ' + (errno.errorcode.get(exc.errno, type(exc).__name__) if exc.errno else type(exc).__name__))\n")


class SandboxLive(unittest.TestCase):
    def resolve_from(self, live, network, names):
        """`{name: (outcome, detail, seconds)}` for the names looked up from a labelled, capped `python-slim` client on `network`."""
        lock = provision.load_lock()
        folder = live.root / "dns"
        folder.mkdir(mode=0o755, exist_ok=True)
        (folder / "dns.py").write_text(DNS_CLIENT, encoding="utf-8")
        os.chmod(str(folder / "dns.py"), 0o644)
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64",
                "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id), "-v", "%s:/c:ro" % folder.resolve(),
                "-e", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", "python3", provision.image_ref("python-slim", lock), "/c/dns.py", *names]
        code, out, err = provision.run_command(argv, timeout=180.0)
        self.assertEqual(code, 0, err[-500:])
        rows = {}
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(" | ")]
            if len(parts) == 4:
                rows[parts[0]] = (parts[1], parts[2], float(parts[3]))
        return rows

    def test_sandbox_live(self):
        # plan 3 task 2: Compose runs without HOME, USER, LOGNAME and the proxy variables, and `up` and `down` still work
        with mock.patch.dict(os.environ, {"HOME": os.environ.get("HOME", "/nonexistent"), "USER": "someone", "LOGNAME": "someone",
                                          "HTTPS_PROXY": "http://proxy.example.test:3128"}):
            composed = sandbox._compose_env()
        for name in ("HOME", "USER", "LOGNAME", "HTTPS_PROXY"):
            self.assertNotIn(name, composed)
        self.assertIn("PATH", composed)
        live = harness.session(self)
        project = sandbox.project_name(live.run_id)
        info = live.env_json()
        self.assertEqual(sorted(info["services"]), ["headers", "mail", "redirect", "shop", "xss"])
        self.assertEqual(info["project"], project)
        # the loopback ports answer, and the app is Juice Shop
        status, body = live.fetch(live.url("shop", 3000) + "/rest/admin/application-version")
        self.assertEqual(status, 200, body[:200])
        # LEDGER:160: `docker compose -p NAME` without -f for ps, port, exec and down
        code, out, err = provision.run_command(["docker", "compose", "-p", project, "ps", "--format", "json"])
        self.assertEqual(code, 0, err)
        # plan 4 task 3: Compose publishes nothing any more; the run's publisher opens the loopback ports, and only on loopback
        code, out, err = provision.run_command(["docker", "compose", "-p", project, "port", "shop", "3000"])
        self.assertNotIn(harness.LOOPBACK + ":", out)                       # Compose has no published port to report
        code, out, err = provision.run_command(["docker", "port", sandbox.publisher_name(live.run_id)])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip() and all("-> %s:" % harness.LOOPBACK in line for line in out.splitlines()), out)
        self.assertIn(info["services"]["shop"]["3000"], [int(line.rsplit(":", 1)[1]) for line in out.splitlines()])
        # seed, reset: the seed replays on the same ports (the release check is off: the service has no route out any more)
        before = info["services"]["shop"]["3000"]
        done = live.sandbox("seed", "--run", live.run_id, "--service", "mail", "--", "/mailpit", "version", "--no-release-check")
        self.assertEqual(done.returncode, 0, done.stderr)
        done = live.sandbox("reset", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        live.wait_http(live.url("shop", 3000))
        self.assertEqual(live.env_json()["services"]["shop"]["3000"], before)
        # LEDGER:145: mail through Mailpit's discovery in `docker compose ps`, sent through Mailpit's own API
        mail = live.url("mail", 8025)
        message = json.dumps({"From": {"Email": "shop@example.test"}, "To": [{"Email": "jane.doe@example.test"}],
                              "Subject": "Confirm your address",
                              "Text": "Open https://shop.example.test/confirm?id=42 and enter 483920"}).encode()
        status, body = live.fetch(mail + "/api/v1/send", data=message, headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200, body[:300])
        done = live.sandbox("mail", "--run", live.run_id, "--to", "jane.doe@example.test")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("subject: Confirm your address", done.stdout)
        self.assertIn("link: https://shop.example.test/confirm?id=42", done.stdout)
        self.assertIn("code: 483920", done.stdout)
        done = live.sandbox("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        mine = [r for r in json.loads(done.stdout) if r["run"] == live.run_id]
        self.assertTrue(mine and all(r["state"] == "running" for r in mine), done.stdout)
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_the_dns_check_still_holds(self):
        """C4 (plan 3), on the demo project made internal: from the scan network an external name does not resolve."""
        live = harness.session(self)
        info = live.env_json()
        # C4 (security lead 3): from the run's internal scan network an external name does not resolve (the embedded resolver does not
        # forward there, so a name cannot leave as a one-way channel past the proxy), and the forwarder and a service resolve by name
        self.assertTrue(info["forwarder"])
        scan = sandbox._scan_network(live.run_id)
        external = "example.com"                    # an IANA name that resolves on an ordinary network (a lookup of it never leaves a bridge here)
        answers = self.resolve_from(live, scan, [external, info["forwarder"], "shop"])
        for name, answer in sorted(answers.items()):
            print("scan network lookup of %-26s %s" % (name, answer))
        self.assertEqual(answers[external][0], "failed", answers)
        self.assertLess(answers[external][2], 10.0, "the lookup hung instead of failing: %s" % (answers[external],))
        self.assertEqual(answers[info["forwarder"]][0], "resolved", answers)
        self.assertEqual(answers["shop"][0], "resolved", answers)


    # ---- plan 4 task 3 (B1): services have no route out, the publisher is the one container that has

    def probe(self, live, service, *targets):
        """What `PROBE` prints inside the service container `service`: `{"routes": [...], target: (outcome, detail)}`."""
        project = sandbox.project_name(live.run_id)
        code, out, err = provision.run_command(["docker", "compose", "-p", project, "exec", "-T", service, "python3", "-c", PROBE, *targets],
                                               timeout=120.0)
        self.assertEqual(code, 0, err[-500:])
        found = {}
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(" | ")]
            if parts[0] == "default-route":
                found["default"] = [p for p in parts[1].split(",") if p]
            elif parts[0] == "routed":
                found["routed"] = [p for p in parts[1].split(",") if p]
            elif len(parts) == 3:
                found[parts[0]] = (parts[1], parts[2])
        return found

    def test_app_service_cannot_reach_the_internet(self):
        live = harness.session(self)
        # the demo `xss` and `redirect` services are python-slim servers: `redirect` also sits on a network of the project's own
        for service in ("xss", "redirect"):
            answers = self.probe(live, service, "192.0.2.1:80", "example.com:80", "192.0.2.1:53")
            for name, answer in sorted(answers.items()):
                print("%-9s %-14s %s" % (service, name, answer))
            self.assertEqual(answers["default"], [], "%s has a default route: %s" % (service, answers))
            self.assertEqual(answers["192.0.2.1:80"][0], "failed", answers)
            self.assertEqual(answers["192.0.2.1:80"][1], "ENETUNREACH", answers)      # no route at all: nothing was sent
            self.assertEqual(answers["example.com:80"][0], "failed", answers)
        # every network a service of the run is on is internal, and has no gateway
        names = set()
        for container in live.labelled()["containers"]:
            if container in (sandbox.forwarder_name(live.run_id), sandbox.publisher_name(live.run_id)):
                continue
            names.update(self.networks_of(container))
        self.assertTrue(names)
        for name in sorted(names):
            described = self.network(name)
            self.assertTrue(described["Internal"], name)
            self.assertTrue(sandbox.network_isolated(json.dumps([described])), name)

    def networks_of(self, container):
        code, out, err = provision.run_command(["docker", "inspect", container])
        self.assertEqual(code, 0, err)
        return list(json.loads(out)[0]["NetworkSettings"]["Networks"])

    def network(self, name):
        code, out, err = provision.run_command(["docker", "network", "inspect", name])
        self.assertEqual(code, 0, err)
        return json.loads(out)[0]

    def test_an_explicit_network_name_is_internal_labelled_and_joined(self):
        """Compose keeps a project's `name:` as given: the network is still this run's (labels), internal, and the publisher joins it."""
        live = harness.session(self)
        name = live.back_network
        self.assertTrue(name.startswith("livedemo-back-"))
        described = self.network(name)
        self.assertEqual(described["Name"], name)
        self.assertTrue(described["Internal"])
        self.assertEqual(described["Labels"].get(provision.RUN_LABEL), live.run_id)                        # the override's label
        self.assertEqual(described["Labels"].get("com.docker.compose.project"), sandbox.project_name(live.run_id))
        print("labels of %s: %s" % (name, json.dumps(described["Labels"], sort_keys=True)))
        self.assertIn(name, self.networks_of(sandbox.publisher_name(live.run_id)))
        self.assertIn(name, self.networks_of(next(c for c in live.labelled()["containers"] if c.endswith("-redirect-1"))))
        self.assertIn(name, live.labelled()["networks"])                                                  # a cleanup by label finds it
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        code, _out, _err = provision.run_command(["docker", "network", "inspect", name])
        self.assertNotEqual(code, 0)

    def test_a_second_run_cannot_adopt_the_network_of_the_first(self):
        """Two runs of a project that names a network: run B does not get run A's network (`up` exits 4) and run A's network stays as it was."""
        name = "livedemo-shared-" + os.urandom(4).hex()
        lock = provision.load_lock()
        compose = ("services:\n  web:\n    image: %s\n    pull_policy: never\n    cpus: 1\n    mem_limit: 256m\n    command: [\"python3\", \"-m\", \"http.server\", \"8080\"]\n"
                   "    ports:\n      - \"8080\"\n    networks: [shared]\nnetworks:\n  shared:\n    name: %s\n" % (provision.image_ref("python-slim", lock), name))
        first = harness.project(self)
        second = harness.project(self)
        for live in (first, second):
            (live.root / "compose.yml").write_text(compose, encoding="utf-8")
        done = first.sandbox("up", "--run", first.run_id, "--compose", "compose.yml")
        self.assertEqual(done.returncode, 0, done.stderr)
        before = self.network(name)
        self.assertEqual(before["Labels"].get(provision.RUN_LABEL), first.run_id)
        done = second.sandbox("up", "--run", second.run_id, "--compose", "compose.yml")
        print("second run: exit %d: %s" % (done.returncode, done.stderr.strip()[-400:]))
        self.assertEqual(done.returncode, 4)
        self.assertIn(name, done.stderr)
        # the override puts the run's label on the network, so the second run's network differs from the first run's: Compose tries to
        # recreate it and the engine refuses while the first run is on it (the label rule behind it is covered by the unit tests)
        self.assertIn("has active endpoints", done.stderr)
        self.assertEqual(second.labelled()["containers"], [])                                           # the second run was torn down: nothing of it is left
        self.assertNotIn(sandbox.publisher_name(second.run_id), self.networks_of(sandbox.publisher_name(first.run_id)))
        after = self.network(name)                                                                       # and the first run's network is untouched and still its own
        self.assertEqual(after["Id"], before["Id"])
        self.assertEqual(after["Labels"], before["Labels"])
        self.assertIn(name, self.networks_of(sandbox.publisher_name(first.run_id)))
        for live in (first, second):
            done = live.sandbox("down", "--run", live.run_id)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        code, _out, _err = provision.run_command(["docker", "network", "inspect", name])
        self.assertNotEqual(code, 0)

    def test_an_app_that_binds_the_project_finds_the_state_folder_empty(self):
        """Task 3b: `.:/tmp/app` shows the project to the app under test, and the sandbox lays an empty memory folder over `.deep-qa` in it."""
        import hashlib
        live = harness.project(self)
        lock = provision.load_lock()
        python = provision.image_ref("python-slim", lock)
        serve = json.dumps("import http.server as h, functools; h.test(HandlerClass=functools.partial(h.SimpleHTTPRequestHandler, directory='/tmp/app'), port=8080)")
        (live.root / "compose.yml").write_text(
            "services:\n"
            "  app:\n    image: %s\n    pull_policy: never\n    cpus: 1\n    mem_limit: 256m\n    command: [\"python3\", \"-c\", %s]\n    ports:\n      - \"8080\"\n"
            "    volumes:\n      - .:/tmp/app\n"
            "  worker:\n    image: %s\n    pull_policy: never\n    cpus: 1\n    mem_limit: 256m\n    command: [\"python3\", \"-c\", \"import time; time.sleep(3600)\"]\n"
            "    volumes_from:\n      - app:ro\n"
            "  reader:\n    image: %s\n    pull_policy: never\n    cpus: 1\n    mem_limit: 256m\n    command: [\"python3\", \"-c\", \"import time; time.sleep(3600)\"]\n"
            "    volumes:\n      - .:/tmp/ro:ro\n" % (python, serve, python, python), encoding="utf-8")
        scope = live.root / ".deep-qa" / "scope.yml"
        before = hashlib.sha256(scope.read_bytes()).hexdigest()
        self.assertGreater(len(before), 0)
        done = live.sandbox("up", "--run", live.run_id, "--compose", "compose.yml")
        self.assertEqual(done.returncode, 0, done.stderr)
        override = (live.runs_dir() / "sandbox" / "compose.override.yml").read_text()
        for target in ("/tmp/app/.deep-qa", "/tmp/ro/.deep-qa"):
            self.assertIn('target: "%s"' % target, override)
        project = sandbox.project_name(live.run_id)

        def inside(service, code):
            done = provision.run_command(["docker", "compose", "-p", project, "exec", "-T", service, "python3", "-c", code], timeout=120.0)
            self.assertEqual(done[0], 0, done[2][-400:])
            return done[1].strip()
        listing = "import os; print(sorted(os.listdir('%s')))"
        write = ("import os\ntry:\n    open('%s/scope.yml', 'w').write('changed')\n    print('wrote ' + str(os.listdir('%s')))\n"
                 "except OSError as exc:\n    print('refused ' + type(exc).__name__)")
        mounts = (("app", "/tmp/app"), ("worker", "/tmp/app"), ("reader", "/tmp/ro"))
        for service, mount in mounts:
            self.assertEqual(inside(service, listing % (mount + "/.deep-qa")), "[]", service)         # the state folder is empty in the container
            self.assertIn("compose.yml", inside(service, listing % mount), service)                   # and the rest of the project is there
        # the app still serves normally, and nothing of the state through its own server
        live.wait_http(live.url("app", 8080) + "/compose.yml")
        status, body = live.fetch(live.url("app", 8080) + "/compose.yml")
        self.assertEqual(status, 200)
        self.assertIn(b"services:", body)
        status, _body = live.fetch(live.url("app", 8080) + "/.deep-qa/scope.yml")
        self.assertEqual(status, 404)
        for service, mount in mounts:                                                                  # writing into the cover goes nowhere near the host
            print("%-6s %s" % (service, inside(service, write % (mount + "/.deep-qa", mount + "/.deep-qa"))))
        self.assertEqual(hashlib.sha256(scope.read_bytes()).hexdigest(), before)                      # the host's scope is as it was
        self.assertFalse(list((live.root / ".deep-qa").glob("**/changed")))
        status, body = live.fetch(live.url("app", 8080) + "/.deep-qa/scope.yml")
        self.assertEqual((status, body), (200, b"changed"))                                            # only what the app itself wrote into the cover
        volumes = [m["Name"] for m in json.loads(provision.run_command(["docker", "inspect", "%s-app-1" % project])[1])[0]["Mounts"] if m["Type"] == "volume"]
        self.assertEqual(len(volumes), 1)                                                              # the cover of a service that others take volumes from
        self.assertRegex(volumes[0], r"^%s_qa_cover_[0-9a-f]{12}$" % project)                         # a named volume of the project, one per path
        self.assertEqual(live.labelled()["volumes"], volumes)                                          # ... that carries the run label: a clean-up by label finds it
        # no container keeps `SYS_ADMIN` (so nothing in it can unmount, move or replace a cover): the override's `cap_drop`, merged by Compose with the
        # project's own, is in the configuration and in each container (the engine's own record). A failed `umount` would say nothing: it fails without the drop too.
        files = []
        for name in live.env_json()["compose_files"] + [str(live.runs_dir() / "sandbox" / "compose.override.yml")]:
            files += ["-f", name if os.path.isabs(name) else str(live.root / name)]
        code, out, err = provision.run_command(["docker", "compose", "-p", project, *files, "config", "--format", "json"], cwd=str(live.root), timeout=120.0)
        self.assertEqual(code, 0, err[-300:])
        merged = json.loads(out)["services"]
        self.assertEqual(sorted(merged), ["app", "reader", "worker"])
        for service, entry in merged.items():
            self.assertIn("SYS_ADMIN", entry.get("cap_drop") or [], service)
        for service, _mount in mounts:
            code, out, err = provision.run_command(["docker", "inspect", "--format", "{{json .HostConfig.CapDrop}}", "%s-%s-1" % (project, service)])
            self.assertEqual(code, 0, err)
            self.assertTrue({"SYS_ADMIN", "CAP_SYS_ADMIN"} & set(json.loads(out)), service)                  # the engine writes the name with its CAP_ prefix
        # a reset keeps it so, and down removes everything
        done = live.sandbox("reset", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(inside("app", listing % "/tmp/app/.deep-qa"), "[]")                              # a fresh cover: the app's write is gone
        old = volumes[0]
        volumes = [m["Name"] for m in json.loads(provision.run_command(["docker", "inspect", "%s-app-1" % project])[1])[0]["Mounts"] if m["Type"] == "volume"]
        self.assertEqual(volumes, [old])                                                              # the same name (one per run, service and path), a new empty volume
        self.assertEqual(live.labelled()["volumes"], volumes)
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})
        self.assertNotEqual(provision.run_command(["docker", "volume", "inspect", volumes[0]])[0], 0)       # `down -v` took the cover with it
        self.assertEqual(hashlib.sha256(scope.read_bytes()).hexdigest(), before)

    # ---- the sandbox asks BuildKit whether the state folder would be in an image; each verdict is held to a full `COPY . /x` build
    IGNORE_CASES = (
        # (label, ignore text, the sandbox accepts it)
        ("the folder", ".deep-qa\n", True), ("with a slash", ".deep-qa/\n", True), ("rooted", "/.deep-qa\n", True), ("any depth", "**/.deep-qa\n", True),
        ("everything", "*\n", True), ("everything, deep", "**\n", True), ("a wildcard name", ".deep-*\n", True), ("a one-character wildcard", ".d?ep-qa\n", True),
        ("dot slash", "./.deep-qa\n", True), ("double slash", ".deep-qa//\n", True), ("a class", "[.]deep-qa\n", True), ("a negated class", "[^x]deep-qa\n", True),
        ("an escaped dot", "\\.deep\\-qa\n", True), ("spaces and a CR", "  .deep-qa  \r\n", True), ("a no-break space", ".deep-qa\u00a0\n", True),
        ("a NEL at the end", ".deep-qa\u0085\n", True), ("a BOM", "\ufeff.deep-qa\n", True), ("a trailing **", ".deep-qa**\n", True),
        ("a comment first", "# c\n.deep-qa\n", True), ("a re-include before", "!x\n.deep-qa\n", True), ("a re-include of something else", ".deep-qa\n!src\n", True),
        ("a deeper one", ".deep-qa\n!src/**/*.md\n", True), ("one name level re-included", ".deep-qa\n!*.md\n", True), ("a one-character re-include", ".deep-qa\n!?x\n", True),
        ("excluded, re-included, excluded again", "*\n!**/*.md\n.deep-qa/\n.deep-qa/**\n", True), ("the content last", "*\n!**/*.md\n.deep-qa/**\n", True),
        ("no file content", "", False), ("another name", "node_modules\n", False), ("a longer name", ".deep-qa-x\n", False),
        ("the allow-list idiom", "*\n!**/*.md\n", False), ("a deep re-include", ".deep-qa\n!**/ledger.jsonl\n", False),
        ("a re-include of a file", ".deep-qa\n!.deep-qa/scope.yml\n", False), ("a LINE SEPARATOR inside", ".deep-qa\u2028x\n", False),
        ("a digit class", ".\\deep-qa\n", False), ("a group", "(.deep-qa)\n", False), ("a plus", ".deep-q+a\n", False), ("a bar", "x|.deep-qa\n", False),
        ("other case", ".DEEP-QA\n", False), ("a double star inside", ".de**qa\n", False), ("a trailing comment", ".deep-qa # x\n", False),
        ("a caret", "^.deep-qa\n", False), ("the content only", ".deep-qa/**\n", False), ("the content, anywhere", "**/.deep-qa/**\n", False),
        # the bypasses of the first reader: a reaching `!` line BEFORE a later excluding line (BuildKit judges a child by its parent's result for
        # each pattern), and a run of three stars (`***` is `**` then `*` for Go)
        ("a reaching re-include, then the folder", "*\n!**/*.md\n.deep-qa/\n", False), ("the same, with the folder named twice", ".deep-qa\n!**/ledger.jsonl\n.deep-qa\n", False),
        ("three stars", "***/.deep-qa\n", False), ("two runs of stars", "**/***/.deep-qa\n", False))

    def build_ships(self, context, work):
        """Whether a real build of `FROM scratch` + `COPY . /x` puts the folder `.deep-qa` (or anything in it) in the image, with the default builder
        and no image (a local export)."""
        out = os.path.join(work, "out")
        shutil.rmtree(out, ignore_errors=True)
        code, _o, err = provision.run_command(["docker", "buildx", "build", "--no-cache", "--output", "type=local,dest=" + out, str(context)], timeout=300.0)
        self.assertEqual(code, 0, err[-400:])
        return os.path.isdir(os.path.join(out, "x", ".deep-qa"))

    def build_config(self, root, dockerfile=None):
        spec = {"context": str(root)}
        if dockerfile:
            spec["dockerfile"] = dockerfile
        return {"services": {"web": {"image": "x", "build": spec}}}

    def test_the_probe_verdict_matches_what_a_full_build_ships(self):
        live = harness.project(self)
        work = tempfile.mkdtemp(prefix="deep-qa-ignore-")
        self.addCleanup(shutil.rmtree, work, True)
        root = live.root
        for name, content in ((".deep-qa/runs/r1/ledger.jsonl", "l\n"), (".deep-qa/runs/r1/report.md", "r\n"), (".deep-qa/approvals/a.json", "{}\n"),
                              ("Dockerfile", "FROM scratch\nCOPY . /x\n"), ("a.md", "a\n")):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(content, encoding="utf-8")
        for label, text, accepted in self.IGNORE_CASES:
            (root / ".dockerignore").write_text(text, encoding="utf-8")
            if not text:
                (root / ".dockerignore").unlink()
            problems = sandbox._ignore_problems(self.build_config(root), root, live.run_id)
            shipped = self.build_ships(root, work)
            print("%-40s sandbox %-8s full build ships the folder: %s" % (label, "accepts" if not problems else "refuses", shipped))
            self.assertTrue(not problems or "would copy the guard's state folder" in problems[0], (label, problems))        # a refusal because of the build, not an error
            self.assertEqual(not problems, accepted, label)
            self.assertEqual(not problems, not shipped, "%s: the verdict is not what a full build ships" % label)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def compose_ships(self, live, tag, compose):
        """Build the service `app` of the project with `docker compose build` and say whether `/x/.deep-qa` is in the image."""
        root = live.root
        (root / "compose.yml").write_text(compose, encoding="utf-8")
        code, _o, err = provision.run_command(["docker", "compose", "--project-directory", str(root), "-p", "qa-%s" % live.run_id, "build", "--no-cache"], timeout=600.0)
        self.assertEqual(code, 0, err[-400:])
        code, out, err = provision.run_command(["docker", "run", "--rm", "--network", "none", "--cpus", "1", "--memory", "256m", "--label",
                                                "%s=%s" % (provision.RUN_LABEL, live.run_id), tag, "python3", "-c",
                                                "import os; print(os.path.isdir('/x/.deep-qa'))"], timeout=120.0)
        self.assertEqual(code, 0, err[-300:])
        return out.strip() == "True"

    def compose_config(self, root):
        code, out, err = provision.run_command(["docker", "compose", "--project-directory", str(root), "config", "--format", "json"], timeout=120.0)
        self.assertEqual(code, 0, err[-300:])
        return json.loads(out)

    def test_every_kind_of_build_is_probed_the_way_compose_builds_it(self):
        """A Dockerfile in a folder with its own ignore file, an inline Dockerfile and an additional context, built by `docker compose build` and probed."""
        live = harness.project(self)
        root = live.root
        python = provision.image_ref("python-slim", provision.load_lock())
        tag = "qa-%s-kinds:test" % live.run_id
        self.addCleanup(provision.run_command, ["docker", "rmi", tag])
        label = '    labels:\n      %s: "%s"\n' % (provision.RUN_LABEL, live.run_id)
        (root / ".deep-qa" / "runs" / "r1").mkdir(parents=True)
        (root / ".deep-qa" / "runs" / "r1" / "report.md").write_text("r\n", encoding="utf-8")            # so that `!**/*.md` has something to bring back
        (root / "docker").mkdir()
        (root / "app").mkdir()
        (root / "docker" / "api.Dockerfile").write_text("FROM %s\nCOPY . /x\n" % python, encoding="utf-8")
        (root / "app" / "Dockerfile").write_text("FROM %s\nCOPY --from=shared . /x/\n" % python, encoding="utf-8")
        head = "services:\n  app:\n    image: %s\n    pull_policy: never\n%s" % (tag, label)
        kinds = {
            "default Dockerfile": head + "    build: .\n",
            "named Dockerfile": head + "    build:\n      context: .\n      dockerfile: docker/api.Dockerfile\n",
            "inline Dockerfile": head + "    build:\n      context: .\n      dockerfile_inline: |\n        FROM %s\n        COPY . /x\n" % python,
            "additional context": head + "    build:\n      context: app\n      additional_contexts:\n        shared: .\n"}
        (root / "Dockerfile").write_text("FROM %s\nCOPY . /x\n" % python, encoding="utf-8")
        for kind, compose in kinds.items():
            for context_ignore, specific in ((".deep-qa\n", None), ("x\n", None), (".deep-qa\n", "x\n"), ("x\n", ".deep-qa\n"), ("*\n!**/*.md\n.deep-qa/\n", None)):
                for path in (root / ".dockerignore", root / "Dockerfile.dockerignore", root / "docker" / "api.Dockerfile.dockerignore", root / "app" / ".dockerignore"):
                    if path.exists():
                        path.unlink()
                (root / ".dockerignore").write_text(context_ignore, encoding="utf-8")
                if specific is not None:
                    name = {"default Dockerfile": "Dockerfile.dockerignore", "named Dockerfile": "docker/api.Dockerfile.dockerignore"}.get(kind)
                    if name is None:
                        continue                                                              # inline and additional contexts have no specific file
                    (root / name).write_text(specific, encoding="utf-8")
                shipped = self.compose_ships(live, tag, compose)
                problems = sandbox._ignore_problems(self.compose_config(root), root, live.run_id)
                print("%-20s ignore %-34r specific %-12r build ships: %-5s sandbox %s" % (kind, context_ignore, specific, shipped, "refuses" if problems else "accepts"))
                self.assertEqual(bool(problems), shipped, (kind, context_ignore, specific, problems))
        self.assertEqual(live.labelled()["containers"], [])

    def test_an_extends_in_an_included_file_that_reaches_the_state_folder_is_refused(self):
        live = harness.project(self)
        root = live.root
        (root / "sub").mkdir()
        (root / "proj").mkdir()
        (root / ".deep-qa" / "shared.yml").write_text("services:\n  base:\n    image: from-the-state-folder\n", encoding="utf-8")
        (root / "proj" / "shared.yml").symlink_to("../.deep-qa/shared.yml")
        (root / "sub" / "inc.yaml").write_text("services:\n  s:\n    extends:\n      file: shared.yml\n      service: base\n", encoding="utf-8")
        (root / "compose.yml").write_text("include:\n  - path: sub/inc.yaml\n    project_directory: proj\n", encoding="utf-8")
        # real Compose reads the extended file from the include's project directory, and so gets the state file's service
        self.assertEqual(self.compose_config(root)["services"]["s"]["image"], "from-the-state-folder")
        done = live.sandbox("up", "--run", live.run_id, "--compose", "compose.yml")
        self.assertEqual(done.returncode, 4, done.stderr)
        self.assertIn("extends file", done.stderr)
        self.assertIn("inside the guard's state folder", done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})

    def test_scanner_namespace_has_no_route_out(self):
        live = harness.session(self)
        forwarder = sandbox.forwarder_name(live.run_id)
        # the forwarder is on the internal scan network and on nothing else
        self.assertEqual(self.networks_of(forwarder), [sandbox._scan_network(live.run_id)])
        # a client in its network namespace (what every scanner is) sees no interface but the internal one and no default route
        lock = provision.load_lock()
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", "container:" + forwarder, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "256m", "--memory-swap", "256m", "--pids-limit", "64",
                "--user", "1000:1000", "--label", "%s=%s" % (provision.RUN_LABEL, live.run_id), "-e", "PYTHONDONTWRITEBYTECODE=1",
                "--entrypoint", "python3", provision.image_ref("python-slim", lock), "-c", PROBE, "192.0.2.1:80", "example.com:80"]
        code, out, err = provision.run_command(argv, timeout=180.0)
        self.assertEqual(code, 0, err[-500:])
        print(out)
        self.assertIn("default-route | ", out)
        self.assertTrue(any(line == "default-route | " for line in out.splitlines()), out)
        routed = next(l for l in out.splitlines() if l.startswith("routed | ")).split(" | ")[1].split(",")
        self.assertEqual(routed, ["eth0"], out)          # one interface carries a route (the internal one), and it carries no default route
        self.assertIn("192.0.2.1:80 | failed | ENETUNREACH", out)
        self.assertIn("example.com:80 | failed | ", out)
        # and the only network it could be on is internal with the gateway options kept
        scan = self.network(sandbox._scan_network(live.run_id))
        self.assertTrue(scan["Internal"])
        self.assertTrue(sandbox.network_isolated(json.dumps([scan])))

    def test_host_reaches_a_published_port_through_the_publisher(self):
        live = harness.session(self)
        publisher = sandbox.publisher_name(live.run_id)
        info = live.env_json()
        self.assertEqual(info["publisher"], publisher)
        status, body = live.fetch(live.url("xss", 8080) + "/raw?q=hello")
        self.assertEqual(status, 200, body[:200])
        self.assertIn(b"You searched for: hello", body)
        status, body = live.fetch(live.url("redirect", 8080) + "/")
        self.assertEqual(status, 200, body[:200])
        # Docker opened every port on loopback only, and the publisher has a route out while no other container of the run has
        code, out, err = provision.run_command(["docker", "inspect", publisher])
        self.assertEqual(code, 0, err)
        bindings = json.loads(out)[0]["NetworkSettings"]["Ports"]
        self.assertTrue(bindings)
        for slot, hosts in bindings.items():
            self.assertTrue(hosts and all(h["HostIp"] == harness.LOOPBACK for h in hosts), (slot, hosts))
        open_ports = {int(h["HostPort"]) for hosts in bindings.values() for h in hosts}
        self.assertEqual(open_ports, {p for by in info["services"].values() for p in by.values()})
        outbound = []
        for container in live.labelled()["containers"]:
            if any(not self.network(n)["Internal"] for n in self.networks_of(container)):
                outbound.append(container)
        self.assertEqual(outbound, [publisher])
        # a reset keeps the publisher, so the host ports do not move, and the services answer again
        before = info["services"]
        done = live.sandbox("reset", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.env_json()["services"], before)
        live.wait_http(live.url("xss", 8080) + "/raw?q=again")
        # down removes the publisher and the publish network
        done = live.sandbox("down", "--run", live.run_id)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(live.labelled(), {"containers": [], "networks": [], "volumes": []})


if __name__ == "__main__":
    unittest.main()
