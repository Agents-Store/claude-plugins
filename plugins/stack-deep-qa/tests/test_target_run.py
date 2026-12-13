"""The target runner (plan 5, task 4): the hardened `docker run` of an MCP server or CLI under test, and the Node tool containers.

No test starts Docker: the `RUNNER` seam and small fakes answer, and the commands are read as argument lists."""
from __future__ import annotations

import copy
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import paths
import provision
import qa_guard
import sandbox
import scope as scope_mod
import targets
import target_run
import tools
from provision import Mount

RUN = "20261204-101500-abcd"
RUN2 = "20261204-101501-beef"
IMAGE_ID = "sha256:" + "ab" * 32
NODE_BIN = "/" "opt/node/bin/node"
FORBIDDEN_FLAGS = ("--privileged", "--cap-add", "--device", "--pid", "--ipc", "--userns", "--volumes-from", "--net=host", "--network=host", "--uts", "--cgroupns")


def flag(argv, name, nth=0):
    """The value after the `nth` occurrence of `name` in `argv`."""
    spots = [i for i, a in enumerate(argv) if a == name]
    return argv[spots[nth] + 1]


def image_index(argv):
    return next(i for i, a in enumerate(argv) if "@sha256:" in a or a.startswith("sha256:"))


def fixture_lock():
    """The real lock plus the three Node tools as Task 5 will pin them (npm folders whose `bins` name `node_modules/.bin/<bin>`)."""
    lock = copy.deepcopy(provision.load_lock())
    for tool in sorted(provision.NODE_TOOLS):
        lock["tools"][tool] = {"version": "1.0.0", "source": "npm", "license": "MIT", "surfaces": ["mcp"], "class": None, "prerelease": False,
                               "upstream": None, "lockfile": "assets/npm/" + tool, "npm_scripts": False, "packages": {tool: "1.0.0"},
                               "bins": {tool: "node_modules/.bin/" + tool}}
    return lock


def install_fake_tools(test, lock, tools_dir=None):
    """Lay out the pinned node and the three npm folders under a temporary tools folder with the markers an install writes."""
    folder = Path(tools_dir) if tools_dir else make_project(test, {})
    env = {"DEEP_QA_TOOLS_DIR": str(folder)}
    entry = lock["tools"]["node"]
    asset = provision._asset("node", entry)
    base = provision.install_dir("node", lock, env)
    (base / asset["path"] / "bin").mkdir(parents=True)
    provision._write_marker(base, "node", entry, sha256=asset["sha256"])
    for tool in sorted(provision.NODE_TOOLS):
        base = provision.install_dir(tool, lock, env)
        (base / "node_modules/.bin").mkdir(parents=True)
        (base / "node_modules/.bin" / tool).write_text("#!/usr/bin/env node\n")
        provision._write_marker(base, tool, lock["tools"][tool])
    return env


def project(test, binary=True):
    files = {"dist/shopctl": "#!/bin/sh\n", "src/app.py": "print('x')\n"}
    root = make_project(test, files)
    if binary:
        os.chmod(root / "dist/shopctl", 0o755)
    (root / ".deep-qa" / "runs" / RUN / "mcp").mkdir(parents=True)
    (root / ".deep-qa" / "runs" / RUN / "cli").mkdir(parents=True)
    (root / ".deep-qa" / "scope.yml").write_text("version: 1\n")
    return root


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.root = project(self)
        self.lock = fixture_lock()
        self.binary = target_run.Launch(name="shopctl", run=("shopctl", "--json", ""), binary="dist/shopctl")
        self.service = target_run.Launch(name="shop-mcp", run=("node", "server.js"), transport="stdio", service="shop")

    def bin_argv(self, **kw):
        kw.setdefault("name", target_run.name(RUN, "cli"))
        return target_run.argv(self.binary, kw.pop("args", ()), root=self.root, run_id=RUN, lock=self.lock, **kw)

    def svc_argv(self, **kw):
        kw.setdefault("name", target_run.name(RUN, "mcp"))
        kw.setdefault("image", IMAGE_ID)
        return target_run.argv(self.service, kw.pop("args", ()), root=self.root, run_id=RUN, lock=self.lock, **kw)


class Hardening(Fixtures):
    def test_target_container_is_hardened_and_has_no_network(self):                   # Review Focus 3
        argv = self.bin_argv()
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertEqual(flag(argv, "--pull"), "never")
        self.assertEqual(flag(argv, "--network"), "none")
        self.assertIn("--read-only", argv)
        self.assertEqual(flag(argv, "--cap-drop"), "ALL")
        self.assertEqual(flag(argv, "--security-opt"), "no-new-privileges")
        self.assertEqual(flag(argv, "--pids-limit"), "512")
        self.assertLessEqual(float(flag(argv, "--cpus")), 4)
        self.assertEqual(flag(argv, "--memory"), flag(argv, "--memory-swap"))
        self.assertLessEqual(provision._memory_bytes(flag(argv, "--memory")), 8 * 1024 ** 3)
        self.assertIn("deep-qa.run=" + RUN, argv)
        self.assertIn("deep-qa.tool=target", argv)
        self.assertEqual(flag(argv, "--user"), "%d:%d" % (os.getuid(), os.getgid()))
        self.assertIn("DO_NOT_TRACK=1", argv)
        for banned in FORBIDDEN_FLAGS:
            self.assertFalse([a for a in argv if a == banned or a.startswith(banned + "=")], banned)
        self.assertNotIn("-i", argv)
        self.assertNotIn("-t", argv)
        self.assertNotIn("-d", argv)
        self.assertNotIn("host", " ".join(argv).replace("host_", ""))
        self.assertTrue(argv[image_index(argv)].startswith("debian@sha256:"))           # the pinned debian-slim, never a tag

    def test_stdio_gets_dash_i_and_a_pty_only_when_asked(self):
        for interactive, pty in ((False, False), (True, False), (False, True), (True, True)):
            argv = self.svc_argv(interactive=interactive, pty=pty)
            before = argv[:image_index(argv)]
            self.assertEqual("-i" in before, interactive, (interactive, pty))
            self.assertEqual("-t" in before, pty, (interactive, pty))
            self.assertNotIn("-i", argv[image_index(argv):])
        self.assertEqual("-d" in self.svc_argv(detach=True), True)

    def test_the_project_mount_is_read_only_and_home_is_a_private_tmpfs(self):
        argv = self.svc_argv()
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        self.assertEqual(mounts, ["%s:/project:ro" % self.root.resolve()])
        tmpfs = {a.split(":", 1)[0]: a.split(":", 1)[1] for i, a in enumerate(argv) if i and argv[i - 1] == "--tmpfs"}
        self.assertEqual(sorted(tmpfs), ["/project/.deep-qa", "/qa/home", "/tmp"])
        self.assertIn("noexec", tmpfs["/tmp"])
        self.assertIn("uid=%d,gid=%d" % (os.getuid(), os.getgid()), tmpfs["/qa/home"])       # owned by the container user
        self.assertIn("noexec", tmpfs["/qa/home"])
        self.assertIn("HOME=/qa/home", argv)
        self.assertEqual(tmpfs["/project/.deep-qa"], "ro,noexec,nosuid,size=1m")            # the guard's state is never visible to the target
        bare = make_project(self, {"a.txt": "x"})
        covered = target_run.argv(self.service, root=bare, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"), image=IMAGE_ID)
        self.assertNotIn("/project/.deep-qa", " ".join(covered))                           # nothing to cover without a state folder
        outside = make_project(self, {"x/y": "z"})
        os.symlink(str(outside), str(outside / ".deep-qa"))
        with self.assertRaises(ValueError):
            target_run.argv(self.service, root=outside, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"), image=IMAGE_ID)

    def test_cpus_and_memory_above_the_owner_limits_are_refused(self):
        for cpus in ("5", "4.5", "0", "-1", "four", "4 --privileged"):
            with self.assertRaises(ValueError, msg=cpus):
                self.svc_argv(cpus=cpus)
        for memory in ("9g", "8193m", "0", "9000000000", "8g --x", ""):
            with self.assertRaises(ValueError, msg=memory):
                self.svc_argv(memory=memory)
        top = self.svc_argv(cpus="4", memory="8g")
        self.assertEqual((flag(top, "--cpus"), flag(top, "--memory"), flag(top, "--memory-swap")), ("4", "8g", "8g"))
        self.assertEqual((flag(self.svc_argv(), "--cpus"), flag(self.svc_argv(), "--memory")), ("2", "4g"))

    def test_a_binary_target_mounts_into_debian_slim_and_stays_inside_the_project(self):
        argv = self.bin_argv()
        self.assertEqual(argv[image_index(argv)], provision.image_ref("debian-slim", self.lock))
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        self.assertEqual(mounts, ["%s:/project:ro" % self.root.resolve(), "%s:/qa/bin/shopctl:ro" % (self.root.resolve() / "dist/shopctl")])
        self.assertEqual(flag(argv, "--workdir"), "/project")
        self.assertIn("PATH=/qa/bin:/usr" "/local/sbin:/usr/local/bin:/usr" "/sbin:/usr/bin:/sbin:/bin", argv)
        self.assertIn("--entrypoint=shopctl", argv)
        with self.assertRaises(ValueError):                                              # a binary target takes no image of its own
            self.bin_argv(image=IMAGE_ID)
        with self.assertRaises(ValueError):                                              # nor a PATH of its own
            self.bin_argv(env={"PATH": "/x"})
        for bad in ("../outside", "/abs/path", "a/../../b", "a//b", ".", "x y", "-x"):
            with self.assertRaises(target_run.Refused, msg=bad):
                target_run.Launch(name="shopctl", run=("shopctl",), binary=bad)
        # a link anywhere on the way, a folder in place of a file and a file that does not exist are refused when the command is built
        os.symlink(str(self.root / "src"), str(self.root / "linked"))
        os.symlink(str(self.root / "dist/shopctl"), str(self.root / "dist/alias"))
        for binary in ("linked/app.py", "dist/alias", "dist", "dist/missing"):
            with self.assertRaises(ValueError, msg=binary):
                target_run.argv(target_run.Launch(name="shopctl", run=("shopctl",), binary=binary), root=self.root, run_id=RUN, lock=self.lock,
                                name=target_run.name(RUN, "cli"))

    def test_host_network_privileged_devices_and_the_docker_socket_are_refused(self):
        for network in ("host", "bridge", "container:other", "container:qa-%s-fwd" % RUN2, "container:qa-%s-canary" % RUN, "none ", "qa-%s_qa_scan" % RUN,
                        "container:qa-%s-mcp\n--privileged" % RUN, "", None, "--network=host"):
            with self.assertRaises(ValueError, msg=repr(network)):
                self.svc_argv(network=network)
        for network in ("none", "container:qa-%s-fwd" % RUN, "container:qa-%s-mcp" % RUN):
            self.assertEqual(flag(self.svc_argv(network=network, name=target_run.name(RUN, "canary")), "--network"), network)
        socket = Mount(Path("/var/run/docker.sock"), "/" "opt/sock", "ro")
        for bad in (socket, Mount(Path("/" "run/docker.sock"), "/" "opt/sock", "ro"), Mount(Path("/proc"), "/" "opt/p", "ro"), Mount(Path("/"), "/" "opt/r", "ro"),
                    Mount(Path("/etc"), "/" "opt/node", "rw")):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.svc_argv(tool_mounts=[bad])
        with self.assertRaises(ValueError):
            self.svc_argv(scratch=Path("/var/run/docker.sock"))
        # words that look like options are arguments after the image, never options of `docker run`
        argv = self.svc_argv(args=["--privileged", "--network=host", "-v", "/:/x"])
        self.assertEqual(argv[image_index(argv):][2:], ["--privileged", "--network=host", "-v", "/:/x"])
        self.assertFalse(any(a in FORBIDDEN_FLAGS for a in argv[:image_index(argv)]))
        self.assertEqual(flag(argv, "--network"), "none")

    def test_a_mount_source_with_a_colon_or_a_dash_prefix_is_refused(self):           # CARRY5 D2
        for src in ("/tmp/a:b", "/tmp/a,b", "-v", "--rm", "relative/dir", "volume-name", "/tmp/new\nline"):
            with self.assertRaises(ValueError, msg=src):
                self.svc_argv(tool_mounts=[Mount(Path(src), "/" "opt/x", "ro")])
        colon = make_project(self, {"a/b": "x"}).parent / "dir:colon"
        colon.mkdir(exist_ok=True)
        self.addCleanup(colon.rmdir)
        with self.assertRaises(ValueError):                                              # the project root itself
            target_run.argv(self.service, root=colon, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"), image=IMAGE_ID)
        for container in ("-x", "--rm", "qa-%s-fwd" % RUN, "qa-%s-pub" % RUN2):
            for network in ("-x", "--rm", "bridge", "host", "qa-%s_qa_scan" % RUN):
                with self.assertRaises(ValueError, msg=(network, container)):
                    provision.connect_argv(network, container)
        self.assertEqual(provision.connect_argv("qa-%s_default" % RUN, "qa-%s-pub" % RUN)[-2:], ["qa-%s_default" % RUN, "qa-%s-pub" % RUN])

    def test_the_names_of_networks_that_sandbox_inspects_follow_a_double_dash(self):  # CARRY5 D2: `docker network inspect -- NAME`
        calls = []

        def runner(argv, **kw):
            calls.append(list(argv))
            if argv[:2] == ["docker", "ps"]:
                return 0, "aaaaaaaaaaaa\tweb\tFalse\n", ""
            if argv[:2] == ["docker", "inspect"]:
                return 0, json.dumps([{"NetworkSettings": {"Networks": {"shop_default": {}}}}]), ""
            return 1, "", "no such network"
        with mock.patch.object(sandbox, "RUNNER", runner):
            with self.assertRaises(sandbox.Exit) as caught:
                sandbox._check_project_networks(self.root, RUN, {"services": {"web": {}}})
        self.assertEqual(caught.exception.code, 4)
        inspects = [c for c in calls if c[:3] == ["docker", "network", "inspect"]]
        self.assertTrue(inspects)
        for call in inspects:
            self.assertEqual(call[3], "--", call)

    def test_a_one_off_container_does_not_satisfy_a_service_count(self):             # CARRY5 D2
        def runner(lines):
            def run(argv, **kw):
                if argv[:3] == ["docker", "ps", "-a"]:
                    return 0, "\n".join(lines), ""
                if argv[:2] == ["docker", "inspect"]:
                    return 0, json.dumps([{"NetworkSettings": {"Networks": {"shop_default": {}}}}]), ""
                return 0, "", ""
            return run
        config = {"services": {"web": {}}}
        with mock.patch.object(sandbox, "RUNNER", runner(["aaaaaaaaaaaa\tweb\tTrue"])):
            with self.assertRaises(sandbox.Exit) as caught:
                sandbox._project_networks(self.root, RUN, config)
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("0 of 1", caught.exception.message)
        with mock.patch.object(sandbox, "RUNNER", runner(["aaaaaaaaaaaa\tweb\tTrue", "bbbbbbbbbbbb\tweb\tFalse"])):
            self.assertIn("shop_default", sandbox._project_networks(self.root, RUN, config))          # the real container counts; the one-off is checked too
        with mock.patch.object(sandbox, "RUNNER", runner(["bbbbbbbbbbbb\tweb"])):
            self.assertIn("shop_default", sandbox._project_networks(self.root, RUN, config))          # an older listing without the third column still reads


class Command(Fixtures):
    def test_run_words_pass_through_unchanged_with_the_program_as_entrypoint(self):
        argv = self.bin_argv(args=["a b", "", "-x"])
        tail = argv[image_index(argv):]
        self.assertEqual(tail[1:], ["--json", "", "a b", "", "-x"])                         # the empty words stay, in place (run's and the argument's)
        self.assertEqual(flag(argv, "--name") if "--name" in argv else [a for a in argv if a.startswith("--name=")][0], "--name=" + target_run.name(RUN, "cli"))
        self.assertIn("--entrypoint=shopctl", argv)

    def test_command_replaces_run_and_an_explicit_entrypoint_takes_every_word(self):    # PF-9
        argv = self.svc_argv(command=["python3", "serve.py", "--port", "8000"])
        self.assertIn("--entrypoint=python3", argv)
        self.assertEqual(argv[image_index(argv):], [IMAGE_ID, "serve.py", "--port", "8000"])
        self.assertNotIn("server.js", argv)                                              # launch.run is replaced
        argv = self.svc_argv(command=["serve.py"], entrypoint="python3", args=["--x"])
        self.assertIn("--entrypoint=python3", argv)
        self.assertEqual(argv[image_index(argv):], [IMAGE_ID, "serve.py", "--x"])
        with self.assertRaises(ValueError):
            self.svc_argv(command=[])
        http = target_run.Launch(name="shop-mcp-http", transport="http", service="shop", port=8080)
        with self.assertRaises(ValueError):                                              # nothing to run, and no command
            target_run.argv(http, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"), image=IMAGE_ID)
        self.assertIn("--entrypoint=serve", target_run.argv(http, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "mcp"),
                                                            image=IMAGE_ID, command=["serve"]))

    def test_every_command_is_held_to_the_rule_of_run_no_command_string_for_a_shell_or_an_interpreter(self):   # decision 5: same check as `run`
        refused = [["bash", "-c", "id"], ["sh", "-lc", "id"], ["env", "bash", "-c", "x"], ["python3", "-c", "print(1)"], ["python3", "-cprint(1)"],
                   ["node", "-e", "1"], ["node", "--eval=1"], ["perl", "-e", "1"], ["deno", "eval", "1"], ["python3", "-m", "pty"], ["busybox"],
                   ["", "x"], ["-x", "y"], ["tool", "CHANGE-ME"], ["tool", "a\x1bb"], ["tool", "a\u202eb"], ["tool", "a" * 2000]]
        for words in refused:
            with self.assertRaises(ValueError, msg=words):
                self.svc_argv(command=words)
        for words in (["node", "server.js", "-e", "x"], ["server", "-c", "cfg.yml"], ["tool", "", "--x"]):
            self.svc_argv(command=words)
        long_bridge = [NODE_BIN, "/" "opt/mcp-proxy/node_modules/.bin/mcp-proxy", "--port", "7000", "--"] + ["w%d" % n for n in range(40)]
        self.svc_argv(command=long_bridge)                                              # longer than `run` may be: it carries the whole run
        with self.assertRaises(ValueError):
            self.svc_argv(command=long_bridge + ["x"] * 80)
        with self.assertRaises(ValueError):                                              # an argument that completes a code string is read too
            target_run.argv(target_run.Launch(name="x", run=("node",), service="shop"), ["-e", "1"], root=self.root, run_id=RUN, lock=self.lock,
                            name=target_run.name(RUN, "mcp"), image=IMAGE_ID)
        with self.assertRaises(ValueError):
            self.svc_argv(command=["x"], entrypoint="/bin/sh", args=["-c", "id"])
        for bad in ("", "-x", "a\nb"):
            with self.assertRaises(ValueError, msg=bad):
                self.svc_argv(command=["x"], entrypoint=bad)

    def test_scratch_is_one_surface_folder_of_this_run_read_write(self):                # PF-9
        mine = self.root / ".deep-qa/runs" / RUN / "mcp"
        argv = self.svc_argv(scratch=mine)
        self.assertIn("%s:/scratch:rw" % mine, argv)
        (mine / "sub").mkdir()
        self.assertIn("%s:/scratch:rw" % (mine / "sub"), self.svc_argv(scratch=mine / "sub"))
        other = self.root / ".deep-qa/runs" / RUN2 / "mcp"
        other.mkdir(parents=True)
        (self.root / ".deep-qa/runs" / RUN / "reports").mkdir()
        os.symlink(str(self.root / ".deep-qa/runs" / RUN / "cli"), str(self.root / ".deep-qa/runs" / RUN / "mcp" / "alias"))
        for bad in (self.root / ".deep-qa/runs" / RUN, self.root / ".deep-qa", self.root, other, self.root / ".deep-qa/runs" / RUN / "reports",
                    self.root / ".deep-qa/runs" / RUN / "mcp" / "missing", self.root / ".deep-qa/runs" / RUN / "mcp" / "alias",
                    self.root / ".deep-qa/runs" / RUN / "mcp" / ".." / "cli" / "..", Path("/tmp"), Path("relative"), mine / "a:b"):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.svc_argv(scratch=bad)

    def test_fixed_environment_values_are_plain_and_secrets_go_by_name(self):          # PF-8
        argv = self.svc_argv(env={"LOG_LEVEL": "debug", "MCP_TIMEOUT": "30"}, env_names=["API_TOKEN"])
        pairs = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        self.assertIn("LOG_LEVEL=debug", pairs)
        self.assertIn("MCP_TIMEOUT=30", pairs)
        self.assertIn("API_TOKEN", pairs)                                                # by name only
        self.assertFalse([p for p in pairs if p.startswith("API_TOKEN=")])
        bad_envs = [{"lower": "x"}, {"1A": "x"}, {"A-B": "x"}, {"HOME": "/x"}, {"DO_NOT_TRACK": "0"}, {"API_TOKEN": "x"}, {"DB_PASSWORD": "x"}, {"SECRET": "x"},
                    {"X": "a b"}, {"X": "a;b"}, {"X": "$(id)"}, {"X": "`id`"}, {"X": "a\nb"}, {"X": "a|b"}, {"X": "a&b"}, {"X": "'q'"}, {"X": '"q"'},
                    {"X": "a>b"}, {"X": "a\\b"}, {"X": "(a)"}, {"X": "a" * 300}, {"X": 5}, {"X": None}]
        for env in bad_envs:
            with self.assertRaises(ValueError, msg=env):
                self.svc_argv(env=env)
        with self.assertRaises(ValueError):                                              # a name given both ways
            self.svc_argv(env={"LOG_LEVEL": "x"}, env_names=["LOG_LEVEL"])
        for names in (["lower"], ["HOME"], ["DO_NOT_TRACK"], ["A=1"], ["-x"]):
            with self.assertRaises(ValueError, msg=names):
                self.svc_argv(env_names=names)
        self.assertIn("KEYBOARD_LAYOUT=us", [x for x in self.svc_argv(env={"KEYBOARD_LAYOUT": "us"})])    # `KEY` is a word of the name, not a prefix

    def test_names_are_built_by_name_and_refuse_other_containers_roles(self):          # PF-10
        self.assertEqual(target_run.name(RUN, "mcp"), "qa-%s-mcp" % RUN)
        self.assertEqual(target_run.name(RUN, "canary"), "qa-%s-canary" % RUN)
        self.assertEqual(target_run.name(RUN, "cli-2"), "qa-%s-cli-2" % RUN)
        for role in ("", "Mcp", "a b", "-x", "1x", "mcp-", "a" * 40, "fwd", "egress", "mobsf", "tgrelay", "pub", "pub-sandbox", "node-inspector", "mcp\n", None):
            with self.assertRaises(ValueError, msg=repr(role)):
                target_run.name(RUN, role)
        for run in ("", "x", "20261204-101500-ABCD", RUN + "\n", None):
            with self.assertRaises(ValueError, msg=repr(run)):
                target_run.name(run, "mcp")
        for given in ("qa-%s-mcp" % RUN2, "qa-%s-fwd" % RUN, "mcp", "-x", "qa-%s-pub" % RUN, "qa-%s-node-inspector" % RUN, "qa-%s-mcp\n" % RUN, ""):
            with self.assertRaises(ValueError, msg=given):
                self.svc_argv(name=given)
        argv = self.svc_argv(name=target_run.name(RUN, "mcp"))
        self.assertIn("--name=qa-%s-mcp" % RUN, argv)                                    # the `--name=` form: a name never stands where it could read as an option
        self.assertNotIn("--name", argv)

    def test_a_launch_is_checked_wherever_it_is_built(self):
        for kw in (dict(run=("CHANGE-ME",), service="shop"), dict(run=("x",), service="CHANGE-ME"), dict(run=("x",), binary="CHANGE-ME"),
                   dict(run=("x",)), dict(run=("x",), service="a", binary="b"), dict(), dict(service="shop"), dict(run=("bash", "-c", "x"), service="shop"),
                   dict(run=("x",), service="Bad Name"), dict(run=("",), service="shop"), dict(run="x y", service="shop"), dict(run=("x",), service="s", port=80)):
            with self.assertRaises(target_run.Refused, msg=kw):
                target_run.Launch(name="demo", **kw)
        for bad in ("", "-x", ".x", "a b", "a/b", "x" * 80, ".."):
            with self.assertRaises(target_run.Refused, msg=bad):
                target_run.Launch(name=bad, run=("x",), service="shop")
        with self.assertRaises(target_run.Refused):                                      # http needs its service and port
            target_run.Launch(name="demo", transport="http", port=80)
        with self.assertRaises(target_run.Refused):
            target_run.Launch(name="demo", transport="http", service="shop")
        http = target_run.Launch(name="demo", transport="http", service="shop", port=8080)
        self.assertEqual((http.run, http.path, http.http), ((), "/mcp", True))             # PF-11: no run, the default path
        self.assertEqual(target_run.Launch(name="demo", run=["x", ""], service="shop").run, ("x", ""))
        self.assertEqual(target_run.Launch(name="demo", run=("x",), binary="./dist/x").binary, "dist/x")


class ServiceImage(Fixtures):
    def fake(self, ids="aaaaaaaaaaaa\n", images=None, fail=()):
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            if argv[:2] == ["docker", "ps"]:
                return (1, "", "daemon down") if "ps" in fail else (0, ids, "")
            if argv[:2] == ["docker", "inspect"]:
                return (1, "", "boom") if "inspect" in fail else (0, "\n".join(images if images is not None else [IMAGE_ID] * (len(argv) - 4)) + "\n", "")
            return 0, "", ""
        run.calls = calls
        return run

    def test_a_service_image_is_read_from_the_run_labelled_container(self):
        fake = self.fake()
        self.assertEqual(target_run.service_image(self.root, RUN, "shop", runner=fake), IMAGE_ID)
        ps, inspect = fake.calls
        self.assertEqual(ps[:3], ["docker", "ps", "-a"])                                  # running or exited
        filters = [ps[i + 1] for i, a in enumerate(ps) if a == "--filter"]
        self.assertIn("label=com.docker.compose.service=shop", filters)
        self.assertIn("label=deep-qa.run=" + RUN, filters)
        self.assertIn("label=com.docker.compose.project=qa-" + RUN, filters)
        self.assertIn("label=com.docker.compose.oneoff=False", filters)                  # a one-off container is not the service's
        self.assertEqual(inspect, ["docker", "inspect", "--format", "{{.Image}}", "aaaaaaaaaaaa"])
        two = self.fake(ids="aaaaaaaaaaaa\nbbbbbbbbbbbb\n")
        self.assertEqual(target_run.service_image(self.root, RUN, "shop", runner=two), IMAGE_ID)
        self.assertEqual(two.calls[1][-2:], ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        with mock.patch.object(target_run, "RUNNER", self.fake()):                        # the module seam, when no runner is given
            self.assertEqual(target_run.service_image(self.root, RUN, "shop"), IMAGE_ID)

    def test_a_service_image_is_refused_when_it_cannot_be_trusted(self):
        for fake in (self.fake(ids=""), self.fake(ids="not-hex\n"), self.fake(ids="-rm\n"), self.fake(fail=("ps",)), self.fake(fail=("inspect",)),
                     self.fake(images=["latest"]), self.fake(images=["sha256:zz"]), self.fake(ids="aaaaaaaaaaaa\nbbbbbbbbbbbb\n", images=[IMAGE_ID, "sha256:" + "cd" * 32]),
                     self.fake(ids="aaaaaaaaaaaa\nbbbbbbbbbbbb\n", images=[IMAGE_ID])):
            with self.assertRaises(target_run.Refused):
                target_run.service_image(self.root, RUN, "shop", runner=fake)
        for service in ("", "-x", "Shop", "a b", "a" * 80, None):
            with self.assertRaises(target_run.Refused, msg=repr(service)):
                target_run.service_image(self.root, RUN, service, runner=self.fake())
        with self.assertRaises(ValueError):
            target_run.service_image(self.root, "not-a-run", "shop", runner=self.fake())

    def test_start_reads_the_image_then_runs_the_target_detached_under_its_role_name(self):
        fake = self.fake()
        seen = []

        def runner(argv, **kw):
            seen.append(list(argv))
            return (0, "", "") if argv[:2] != ["docker", "run"] else (0, "cid", "")
        runner.calls = fake.calls

        def both(argv, **kw):
            return runner(argv, **kw) if argv[:2] == ["docker", "run"] else fake(argv, **kw)
        name = target_run.start(self.service, root=self.root, run_id=RUN, lock=self.lock, runner=both)
        self.assertEqual(name, "qa-%s-mcp" % RUN)
        run = seen[0]
        self.assertEqual(run[:4], ["docker", "run", "--rm", "-d"])
        self.assertIn("--name=" + name, run)
        self.assertEqual(run[image_index(run)], IMAGE_ID)
        # a binary target needs no service lookup
        fake2 = self.fake()

        def both2(argv, **kw):
            return (0, "cid", "") if argv[:2] == ["docker", "run"] else fake2(argv, **kw)
        target_run.start(self.binary, root=self.root, run_id=RUN, lock=self.lock, runner=both2, role="cli")
        self.assertFalse(fake2.calls)
        with self.assertRaises(target_run.StartFailed):
            target_run.start(self.binary, root=self.root, run_id=RUN, lock=self.lock, runner=lambda argv, **kw: (125, "", "Conflict. The container name is in use"))


class Bridge(Fixtures):
    def setUp(self):
        super().setUp()
        self.tools_env = install_fake_tools(self, self.lock)

    def test_tool_mounts_are_read_only_and_may_execute(self):
        mounts = provision.node_mounts(self.lock, self.tools_env, ["mcp-proxy"])
        self.assertEqual([(m.dst, m.mode) for m in mounts], [("/" "opt/node", "ro"), ("/" "opt/mcp-proxy", "ro")])
        command = [NODE_BIN, "/" "opt/mcp-proxy/node_modules/.bin/mcp-proxy", "--port", "7000", "--", "shopctl"]
        argv = self.svc_argv(tool_mounts=mounts, command=command)
        volumes = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        self.assertEqual(volumes[1:], ["%s:/" "opt/node:ro" % mounts[0].src, "%s:/" "opt/mcp-proxy:ro" % mounts[1].src])
        self.assertTrue(all(not re.search(r"noexec|nosuid", v) for v in volumes))         # a bind mount keeps the file's own exec bit
        self.assertIn("--entrypoint=" + NODE_BIN, argv)
        self.assertEqual(argv[image_index(argv):][1:3], ["/" "opt/mcp-proxy/node_modules/.bin/mcp-proxy", "--port"])
        for bad in (Mount(mounts[0].src, "/" "opt/node", "rw"), Mount(mounts[0].src, "/etc" "/x", "ro"), Mount(mounts[0].src, "/" "opt/node/../x", "ro"),
                    Mount(mounts[0].src, "/" "opt/", "ro"), Mount(mounts[0].src, "/project", "ro"), Mount(mounts[0].src, "/" "opt/Node", "ro")):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.svc_argv(tool_mounts=[bad], command=command)
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[mounts[0], mounts[0]], command=command)

    def test_node_mounts_need_installed_tools_and_names_from_the_set(self):
        for tools_list in (["bats"], ["node"], ["Inspector"], [""], "inspector"):
            with self.assertRaises(ValueError, msg=tools_list):
                provision.node_mounts(self.lock, self.tools_env, tools_list)
        self.assertEqual([m.dst for m in provision.node_mounts(self.lock, self.tools_env, ["inspector", "conformance", "inspector"])],
                         ["/" "opt/node", "/" "opt/inspector", "/" "opt/conformance"])
        self.assertEqual([m.dst for m in provision.node_mounts(self.lock, self.tools_env, [])], ["/" "opt/node"])
        empty = {"DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}
        with self.assertRaises(provision.NotInstalled):
            provision.node_mounts(self.lock, empty, ["inspector"])
        gone = Path(provision.install_dir("conformance", self.lock, self.tools_env)) / "node_modules/.bin/conformance"
        gone.unlink()
        with self.assertRaises(provision.NotInstalled):
            provision.node_mounts(self.lock, self.tools_env, ["conformance"])
        odd = copy.deepcopy(self.lock)
        for bins in ("dist/index.js", "bin/inspector", "/" "opt/tool/.bin/inspector", "node_modules/.bin/../../x", "node_modules/pkg/../../x", "node_modules/x", "../node_modules/.bin/inspector", None):
            odd["tools"]["inspector"]["bins"] = {"inspector": bins} if bins else {}
            with self.assertRaises(ValueError, msg=bins):                                 # a layout the guard cannot read behind an image
                provision.node_mounts(odd, self.tools_env, ["inspector"])
        odd["tools"]["inspector"]["bins"] = {"inspector": "node_modules/@modelcontextprotocol/inspector/dist/index.js"}
        self.assertEqual(provision.node_script("inspector", odd), "node_modules/@modelcontextprotocol/inspector/dist/index.js")

    def test_node_argv_is_the_debian_slim_command_with_the_tool_mounts(self):
        name = provision.node_name(RUN, "inspector")
        argv = provision.node_argv("inspector", ["--cli", "--method", "tools/list"], lock=self.lock, environ=self.tools_env, network="none", name=name)
        self.assertEqual(name, "qa-%s-node-inspector" % RUN)
        self.assertEqual(argv[argv.index("--name") + 1], name)
        self.assertEqual(argv[image_index(argv):], [provision.image_ref("debian-slim", self.lock), NODE_BIN, "/" "opt/inspector/node_modules/.bin/inspector",
                                                       "--cli", "--method", "tools/list"])
        volumes = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        self.assertEqual([v.rsplit(":", 2)[1:] for v in volumes], [["/" "opt/node", "ro"], ["/" "opt/inspector", "ro"]])
        self.assertIn("deep-qa.run=" + RUN, argv)
        self.assertIn("HOME=/qa/home", argv)
        self.assertEqual(flag(argv, "--workdir"), "/qa/home")
        self.assertEqual((flag(argv, "--cpus"), flag(argv, "--memory")), ("2", "2g"))
        for key, value in provision.NODE_TELEMETRY_OFF.items():
            self.assertIn("%s=%s" % (key, value), argv)
        self.assertIn("DO_NOT_TRACK=1", argv)
        tmpfs = [argv[i + 1].split(":", 1)[0] for i, a in enumerate(argv) if a == "--tmpfs"]
        self.assertEqual(sorted(tmpfs), ["/qa/home", "/tmp"])
        self.assertIn("NODE_ENV_X=1", provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=name,
                                                          env={"NODE_ENV_X": "1"}, env_names=["MCP_TOKEN_NAME"]))
        for kw in (dict(env={"NO_UPDATE_NOTIFIER": "0"}), dict(env={"HOME": "/x"}), dict(env={"MY_TOKEN": "x"}), dict(mounts=[Mount(Path("/tmp"), "/" "opt/x", "ro")]),
                   dict(mounts=[Mount(Path("/tmp"), "/qa/home/x", "rw")]), dict(env_names=["HOME"])):
            with self.assertRaises(ValueError, msg=kw):
                provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=name, **kw)
        with_results = provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                           mounts=[Mount(self.root / ".deep-qa/runs" / RUN / "mcp", "/results", "rw")])
        self.assertTrue(any(a.endswith(":/results:rw") for a in with_results))

    def test_node_containers_are_named_for_their_tool_and_run(self):                   # PF-25
        for tool, name in (("inspector", provision.node_name(RUN, "conformance")), ("inspector", "qa-%s-node-bats" % RUN), ("inspector", "qa-%s-fwd" % RUN),
                           ("inspector", "qa-%s-node-inspector-2" % RUN), ("inspector", None), ("bats", "qa-%s-node-bats" % RUN), ("node", "qa-%s-node-node" % RUN)):
            with self.assertRaises(ValueError, msg=(tool, name)):
                provision.node_argv(tool, [], lock=self.lock, environ=self.tools_env, network="none", name=name)
        for run, tool in (("x", "inspector"), (RUN, "bats"), (RUN, ""), (None, "inspector")):
            with self.assertRaises(ValueError):
                provision.node_name(run, tool)
        # a Node tool may join the forwarder's namespace and the target's, of its own run only
        for network in ("none", "container:qa-%s-fwd" % RUN, "container:qa-%s-mcp" % RUN):
            provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network=network, name=provision.node_name(RUN, "inspector"))
        for network in ("container:qa-%s-mcp" % RUN2, "container:qa-%s-canary" % RUN, "bridge", "host", "qa-%s_qa_scan" % RUN):
            with self.assertRaises(ValueError, msg=network):
                provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network=network, name=provision.node_name(RUN, "inspector"))

    def test_only_node_tools_may_join_the_bridge_namespace(self):                       # PF-25: keyed on the container's name, not the image
        mcp = "container:qa-%s-mcp" % RUN
        node_name = provision.node_name(RUN, "inspector")
        provision._check_network("debian-slim", mcp, node_name)
        for tool in sorted((provision.SCAN_NET_TOOLS | {"python-slim", "squid", "mobsf", "trivy", "osv-scanner", "hurl", "zap", "nuclei", "dalfox", "cats"}) - {"debian-slim"}):
            with self.assertRaises(ValueError, msg=tool):
                provision._check_network(tool, mcp, node_name)                            # a scanner under a Node tool's name is not the image
            with self.assertRaises(ValueError, msg=tool):
                provision._check_network(tool, mcp, None)
        for name in (None, "", "qa-%s-fwd" % RUN, "qa-%s-pub" % RUN, provision.node_name(RUN2, "inspector"), "qa-%s-node-bats" % RUN, "cats", "qa-%s-mcp" % RUN):
            with self.assertRaises(ValueError, msg=name):
                provision._check_network("debian-slim", mcp, name)                        # the CATS scanner runs in this same image
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["cats"], lock=self.lock, network=mcp)
        with self.assertRaises(ValueError):
            provision.docker_argv("zap", ["x"], lock=self.lock, network=mcp, name=node_name)
        with self.assertRaises(ValueError):                                               # the name belongs to the Node tools: a plain scanner cannot take it
            provision.docker_argv("zap", ["x"], lock=self.lock, network="none", name=node_name)

    def test_the_real_node_argv_is_read_by_the_guard_as_the_tool(self):                  # decision 1: tools laid out as /opt/<tool>/node_modules/...
        import test_tools
        judge = self.judge()
        call = provision.node_argv("inspector", test_tools.inspector_words(method="tools/call", tool="echo", args_json='{"k":"v"}'), lock=self.lock,
                                   environ=self.tools_env, network="container:qa-%s-mcp" % RUN, name=provision.node_name(RUN, "inspector"))
        listing = provision.node_argv("inspector", test_tools.inspector_words(method="tools/list"), lock=self.lock, environ=self.tools_env,
                                      network="container:qa-%s-mcp" % RUN, name=provision.node_name(RUN, "inspector"))
        no_cli = provision.node_argv("inspector", ["--method", "tools/list", "--transport", "http", "--server-url", "http://demo.example.test/mcp"],
                                     lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "inspector"))
        scan = provision.node_argv("conformance", ["server", "--url", "http://demo.example.test/mcp"], lock=self.lock, environ=self.tools_env, network="none",
                                   name=provision.node_name(RUN, "conformance"))
        proxy = provision.node_argv("mcp-proxy", ["--port", "7000", "--", "node", "s.js"], lock=self.lock, environ=self.tools_env, network="none",
                                    name=provision.node_name(RUN, "mcp-proxy"))
        self.assertEqual(tools.required_class(call), "mutate")
        self.assertEqual(tools.required_class(listing), "observe")
        self.assertEqual(tools.required_class(no_cli), "mutate")                         # no `--cli` first: the web interface
        self.assertEqual(tools.required_class(scan), "active-scan")
        self.assertEqual(tools.required_class(proxy), "mutate")
        refusal = qa_guard._gate(judge, call, "mcp:demo-server", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "mutate"))
        self.assertIsNone(qa_guard._gate(judge, call, "mcp:demo-server", "mutate")[0])
        self.assertIsNone(qa_guard._gate(judge, listing, "mcp:demo-server", "observe")[0])
        self.assertEqual(qa_guard._gate(judge, no_cli, "mcp:demo-server", "observe")[0]["required_class"], "mutate")
        refusal = qa_guard._gate(judge, scan, "mcp:demo-server", "mutate")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))
        self.assertIsNone(qa_guard._gate(judge, scan, "mcp:demo-server", "active-scan")[0])

    def judge(self):
        import scope_yaml
        from scope import _DRAFT_HEADER
        doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [],
               "targets": [{"id": "mcp-demo", "kind": "mcp", "match": "demo-server", "env": "local", "classes": ["observe", "mutate", "active-scan"]},
                           {"id": "mcp-http", "kind": "host", "match": "demo.example.test", "env": "local", "classes": ["observe", "mutate", "active-scan"]}]}
        root = make_project(self, {".deep-qa/scope.yml": _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)})
        return qa_guard.Judge(root, qa_guard.load_state(root), None, None)


class LaunchOf(Fixtures):
    def scope_with(self, *entries):
        return scope_mod.Scope(version=1, project="acme-shop", capability_level="L0", lease_budget_eur=0.0, targets=tuple(entries), third_party=(), roles=(),
                               sha256="0" * 64, errors=())

    def entry(self, kind="mcp", match="shop-mcp", **kw):
        return targets.Target(id="t-" + match, kind=kind, match=match, env="local", classes=("observe",), rate=targets.DEFAULT_RATE, ownership=None, **kw)

    def test_launch_of_refuses_a_sentinel_and_a_missing_service(self):
        for kw in (dict(run=("CHANGE-ME",), transport="stdio", service="shop"), dict(run=("x",), transport="stdio", service="CHANGE-ME"),
                   dict(run=("x",), transport="stdio", binary="CHANGE-ME"), dict(run=("x",), transport="stdio"), dict(transport="stdio", service="shop"),
                   dict(transport="http", port=80), dict(), dict(run=("x",), transport="stdio", service="a", binary="dist/shopctl"),
                   dict(run=("x",), transport="http", service="shop", port=0)):
            with self.assertRaises(target_run.Refused, msg=kw):
                target_run.launch_of(self.scope_with(self.entry(**kw)), "shop-mcp", root=self.root)

    def test_launch_of_finds_the_target_by_name_or_kind_and_name(self):
        scope = self.scope_with(self.entry(run=("node", "s.js"), transport="stdio", service="shop"),
                                self.entry(kind="cli", match="shopctl", run=("shopctl",), binary="dist/shopctl"),
                                self.entry(kind="cli", match="shop-mcp", run=("tool",), service="shop"))
        launch = target_run.launch_of(scope, "shopctl", root=self.root)
        self.assertEqual((launch.name, launch.run, launch.transport, launch.service, launch.binary), ("shopctl", ("shopctl",), None, None, "dist/shopctl"))
        with self.assertRaises(target_run.Refused):                                       # two kinds share a name
            target_run.launch_of(scope, "shop-mcp", root=self.root)
        self.assertEqual(target_run.launch_of(scope, "mcp:shop-mcp", root=self.root).transport, "stdio")
        self.assertIsNone(target_run.launch_of(scope, "cli:shop-mcp", root=self.root).transport)
        for missing in ("nope", "", "host:shopctl", None):
            with self.assertRaises(target_run.Refused, msg=missing):
                target_run.launch_of(scope, missing, root=self.root)
        host = self.scope_with(targets.Target(id="h", kind="host", match="demo.example.test", env="local", classes=("observe",), rate=targets.DEFAULT_RATE, ownership=None))
        with self.assertRaises(target_run.Refused):
            target_run.launch_of(host, "demo.example.test", root=self.root)

    def test_launch_of_checks_the_binary_itself_before_any_start(self):                # decision 2
        def of(binary):
            return target_run.launch_of(self.scope_with(self.entry(kind="cli", match="shopctl", run=("shopctl",), binary=binary)), "shopctl", root=self.root)
        self.assertEqual(of("dist/shopctl").binary, "dist/shopctl")
        os.symlink(str(self.root / "src"), str(self.root / "linked"))
        os.symlink(str(self.root / "dist/shopctl"), str(self.root / "dist/alias"))
        for binary in ("dist/missing", "dist", "linked/app.py", "dist/alias"):
            with self.assertRaises(target_run.Refused, msg=binary):
                of(binary)
        with self.assertRaises(target_run.Refused):                                       # without the root nothing can be checked, so nothing starts
            target_run.launch_of(self.scope_with(self.entry(kind="cli", match="shopctl", run=("shopctl",), binary="dist/shopctl")), "shopctl")
        service = self.scope_with(self.entry(run=("node", "s.js"), transport="stdio", service="shop"))
        self.assertEqual(target_run.launch_of(service, "shop-mcp").service, "shop")      # a service target needs no root

    def test_launch_of_reads_the_launch_keys_of_a_real_scope_and_an_http_server_has_no_run(self):     # PF-11
        import scope_yaml
        from scope import _DRAFT_HEADER
        doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [],
               "targets": [{"id": "a", "kind": "mcp", "match": "shop-mcp-http", "env": "local", "classes": ["observe"], "transport": "http", "service": "shop-api",
                            "port": 8080, "path": "/rpc"},
                           {"id": "b", "kind": "cli", "match": "shopctl", "env": "local", "classes": ["observe", "mutate"], "run": ["shopctl", "", "--x"],
                            "binary": "./dist/shopctl"}]}
        parsed = scope_mod.parse_scope(_DRAFT_HEADER + "\n" + scope_yaml.dumps(doc), {}, self.root)
        self.assertEqual(parsed.errors, ())
        http = target_run.launch_of(parsed, "shop-mcp-http", root=self.root)
        self.assertEqual((http.run, http.transport, http.service, http.port, http.path), ((), "http", "shop-api", 8080, "/rpc"))
        cli = target_run.launch_of(parsed, "shopctl", root=self.root)
        self.assertEqual((cli.run, cli.binary), (("shopctl", "", "--x"), "dist/shopctl"))
        argv = target_run.argv(cli, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"))
        self.assertEqual(argv[image_index(argv):][1:], ["", "--x"])


class Cleanup(Fixtures):
    class Engine:
        """Answers `docker ps -a --filter label=...` from a table of containers and records every command."""
        def __init__(self, rows):
            self.rows, self.calls = rows, []

        def __call__(self, argv, **kw):
            self.calls.append(list(argv))
            if argv[:3] == ["docker", "ps", "-a"]:
                wanted = [argv[i + 1][len("label="):] for i, a in enumerate(argv) if a == "--filter"]
                shown = [r for r in self.rows if all(w in r["Labels"].split(",") for w in wanted)]
                return 0, "\n".join(json.dumps(r) for r in shown), ""
            return 0, "", ""

    def row(self, ident, name, run=RUN, tool="target", extra=""):
        labels = "deep-qa.run=%s,deep-qa.tool=%s" % (run, tool) + extra
        return {"ID": ident, "Names": name, "Labels": labels, "State": "running"}

    def test_cleanup_removes_target_containers_by_label_only(self):                   # never prune
        engine = self.Engine([
            self.row("aaaaaaaaaaaa", "qa-%s-mcp" % RUN),
            self.row("bbbbbbbbbbbb", "qa-%s-cli-2" % RUN),
            self.row("cccccccccccc", "qa-%s-node-inspector" % RUN, tool="node-inspector"),
            self.row("dddddddddddd", "qa-%s-mcp" % RUN2, run=RUN2),                                   # another run's
            self.row("eeeeeeeeeeee", "qa-%s-zap" % RUN, tool="zap"),                                  # another tool of this run
            self.row("ffffffffffff", "web", extra=",com.docker.compose.project=qa-" + RUN),            # a Compose service
            {"ID": "111111111111", "Names": "unrelated", "Labels": "other=1", "State": "running"},
        ])
        removed = target_run.cleanup(self.root, RUN, runner=engine)
        self.assertEqual(removed, 3)
        rm = [c for c in engine.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(sorted(c[-1] for c in rm), ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
        self.assertTrue(all(c == ["docker", "rm", "-f", c[-1]] for c in rm))
        for call in engine.calls:
            self.assertNotIn("prune", call)
            self.assertNotIn("system", call)
            self.assertNotIn("--all", call)
            self.assertTrue(call[:2] in (["docker", "rm"], ["docker", "ps"]), call)
            if call[:2] == ["docker", "ps"]:
                self.assertIn("label=deep-qa.run=" + RUN, call)                                      # every listing is by this run's label
        self.assertEqual(target_run.cleanup(self.root, RUN, runner=self.Engine([])), 0)

    def test_a_target_container_is_found_by_the_sandbox_label_walk_but_no_other_run_is_touched(self):
        engine = self.Engine([self.row("aaaaaaaaaaaa", "qa-%s-mcp" % RUN)])
        self.assertEqual([r["ID"] for r in sandbox.tool_containers(self.root, RUN, engine, tool="target")], ["aaaaaaaaaaaa"])
        self.assertEqual(sandbox.tool_containers(self.root, RUN2, engine), [])
        # the labels the runner puts on its own commands are the ones the cleanup reads
        argv = self.svc_argv()
        labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
        self.assertEqual(labels, ["deep-qa.run=" + RUN, "%s=%s" % (sandbox.TOOL_LABEL, target_run.TARGET_TOOL), "deep-qa.target=shop-mcp"])
        node = provision.node_argv("inspector", [], lock=install_lock(self), environ={"DEEP_QA_TOOLS_DIR": install_dir(self)},
                                   network="none", name=provision.node_name(RUN, "inspector"))
        self.assertIn("deep-qa.tool=node-inspector", node)

    def test_labelled_objects_reads_through_a_seam_by_the_run_label(self):             # PF-34: tests/live/harness.py
        sys_path = str(Path(__file__).resolve().parent / "live")
        import sys
        sys.path.insert(0, sys_path)
        try:
            import harness
        finally:
            sys.path.remove(sys_path)
        asked = []

        def ask(*args, timeout=120.0):
            asked.append(list(args))
            kind = args[0]
            return 0, {"ps": "qa-%s-mcp\nqa-%s-node-inspector\n" % (RUN, RUN), "network": "", "volume": "vol1\n"}[kind], ""
        found = harness.labelled_objects(RUN, ask=ask)
        self.assertEqual(found, {"containers": ["qa-%s-mcp" % RUN, "qa-%s-node-inspector" % RUN], "networks": [], "volumes": ["vol1"]})
        self.assertEqual(len(asked), 3)
        for call in asked:
            self.assertIn("label=deep-qa.run=" + RUN, call)


def install_dir(test):
    if not hasattr(test, "_tools_folder"):
        test._tools_folder = str(make_project(test, {}))
    return test._tools_folder


def install_lock(test):
    lock = fixture_lock()
    install_fake_tools(test, lock, install_dir(test))
    return lock


class Connect(unittest.TestCase):
    def test_connect_argv_carries_an_alias_in_the_equals_form(self):                   # PF-15 groundwork
        net, container = "qa-%s_default" % RUN, "qa-%s-pub" % RUN
        self.assertEqual(provision.connect_argv(net, container), ["docker", "network", "connect", net, container])
        self.assertEqual(provision.connect_argv(net, container, alias="tgrelay"), ["docker", "network", "connect", "--alias=tgrelay", net, container])
        for alias in ("", "-x", "--rm", "a b", "a;b", "a" * 80, "a\n", ".x", 5):
            with self.assertRaises(ValueError, msg=repr(alias)):
                provision.connect_argv(net, container, alias=alias)
        with self.assertRaises(ValueError):
            provision.connect_argv("--rm", container, alias="ok")


class DockerArgvSeams(unittest.TestCase):
    def test_docker_argv_takes_a_home_and_fixed_values_without_changing_its_old_output(self):
        lock = provision.load_lock()
        plain = provision.docker_argv("debian-slim", ["x"], lock=lock)
        again = provision.docker_argv("debian-slim", ["x"], lock=lock, env=None, home=None)
        self.assertEqual(plain, again)
        self.assertNotIn("HOME", " ".join(plain))
        homed = provision.docker_argv("debian-slim", ["x"], lock=lock, home="/qa/home", env={"A_B": "c"})
        self.assertIn("HOME=/qa/home", homed)
        self.assertIn("A_B=c", homed)
        self.assertTrue([a for a in homed if a.startswith("/qa/home:") and "uid=" in a])
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["x"], lock=lock, home="relative")
        with self.assertRaises(ValueError):
            provision.docker_argv("debian-slim", ["x"], lock=lock, home="/")


if __name__ == "__main__":
    unittest.main()
