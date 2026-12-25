"""The target runner (plan 5, task 4): the hardened `docker run` of an MCP server or CLI under test, and the Node tool containers.

No test starts Docker: the `RUNNER` seam and small fakes answer, and the commands are read as argument lists."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import shutil
import socket
import stat
import unittest
from pathlib import Path
from unittest import mock

from helpers import *  # noqa: F401,F403
import mcp_cmd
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
_REAL_LSTAT = os.lstat


def _real_is_folder(path) -> bool:
    """Whether `path` is a real folder right now, asked with the unpatched `lstat` (a test that patches `os.lstat` must not ask through it)."""
    try:
        return stat.S_ISDIR(_REAL_LSTAT(str(path)).st_mode)
    except OSError:
        return False


DEMO_MCP_URL = "http://demo.example.test/mcp"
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
    """The real lock, as it is: the three Node tools are pinned by Task 5 with their real `bin` maps (`bins` name `node_modules/.bin/<bin>`)."""
    return copy.deepcopy(provision.load_lock())


def pinned(tool):
    """The version the real lock pins for `tool`."""
    return provision.load_lock()["tools"][tool]["version"]


def install_fake_tools(test, lock, tools_dir=None):
    """Lay out the pinned node and install the three Node tools through `provision.install` with a runner that does what `npm ci` does for the real `bin` maps:
    the markers, the file modes and the paths are the ones a real install makes."""
    folder = Path(tools_dir) if tools_dir else make_project(test, {})
    env = {"DEEP_QA_TOOLS_DIR": str(folder)}
    entry = lock["tools"]["node"]
    asset = provision._asset("node", entry)
    base = provision.install_dir("node", lock, env)
    (base / asset["path"] / "bin").mkdir(parents=True)
    provision._write_marker(base, "node", entry, sha256=asset["sha256"])

    def npm_ci(argv, *, env=None, cwd=None, timeout=600.0):
        assert argv[:2] == ["npm", "ci"] and "--ignore-scripts" in argv, argv
        fake_npm_ci(cwd, lock["tools"][Path(cwd).parent.name])
        return 0, "", ""
    for tool in sorted(provision.NODE_TOOLS):
        with contextlib.redirect_stdout(io.StringIO()):
            code = provision.install(tool, lock, env, npm_ci, True)
        assert code == 0, tool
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
        self.chowned = []                                                                 # the seam: no test changes the owner of a real folder; `(inode, uid, gid)` per `fchown`
        patch = mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: self.chowned.append((os.fstat(fd).st_ino, uid, gid)))
        patch.start()
        self.addCleanup(patch.stop)

    def bin_argv(self, **kw):
        kw.setdefault("name", target_run.name(RUN, "cli"))
        if hasattr(self, "tools_env"):
            kw.setdefault("environ", self.tools_env)
        return target_run.argv(self.binary, kw.pop("args", ()), root=self.root, run_id=RUN, lock=self.lock, **kw)

    def svc_argv(self, **kw):
        kw.setdefault("name", target_run.name(RUN, "mcp"))
        if hasattr(self, "tools_env"):
            kw.setdefault("environ", self.tools_env)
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
        self.assertEqual(flag(argv, "--user"), provision.default_user())
        self.assertNotIn(flag(argv, "--user").split(":")[0], ("0", "root"))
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
        self.assertIn("uid=%s,gid=%s" % tuple(provision.default_user().split(":")), tmpfs["/qa/home"])       # owned by the container user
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
        copy = target_run.binary_copy_path(self.root, RUN, self.binary)
        self.assertEqual(mounts, ["%s:/project:ro" % self.root.resolve(), "%s:/qa/bin/shopctl:ro" % copy])         # the run's copy, never the project path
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
            self.assertEqual(flag(self.svc_argv(network=network, name=target_run.name(RUN, "probe")), "--network"), network)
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

    def test_generated_tests_are_one_folder_inside_a_surface_folder_mounted_read_only_beside_the_project(self):      # plan 5, task 14
        run = self.root / ".deep-qa/runs" / RUN
        surface, tests = run / "mcp", run / "mcp" / "tests"
        tests.mkdir()
        (surface / "scratch").mkdir()
        argv = self.svc_argv(scratch=surface / "scratch", tests=tests)
        self.assertIn("%s:/qa/tests:ro" % tests, argv)                                                   # read-only, at the one fixed path
        self.assertIn("%s:/project:ro" % self.root.resolve(), argv)                                      # beside the project, never over it
        self.assertEqual(len([a for a in argv if a.endswith(":/qa/tests:ro")]), 1)
        self.assertNotIn("%s:/qa/tests:rw" % tests, argv)
        self.assertEqual(argv.count("-v"), 3)                                                            # the project, the scratch folder and the tests: nothing else is mounted
        other = self.root / ".deep-qa/runs" / RUN2 / "mcp" / "tests"
        other.mkdir(parents=True)
        os.symlink(str(tests), str(surface / "alias"))
        (surface / "scratch" / "inner").mkdir()
        for bad in (surface, run, self.root, other, self.root / ".deep-qa/runs" / RUN / "mcp" / "missing", surface / "alias", Path("/tmp"), Path("relative"), tests / ".." / ".." / "cli",
                    surface / "scratch", surface / "scratch" / "inner", surface / "t:x"):                 # the surface itself, the scratch folder and anything inside it: no
            with self.assertRaises(ValueError, msg=str(bad)):
                self.svc_argv(scratch=surface / "scratch", tests=bad)
        with self.assertRaises(ValueError):
            self.svc_argv(scratch=surface / "scratch" / "inner", tests=surface / "scratch")              # nothing that holds the scratch folder either
        self.assertEqual(self.svc_argv(tests=None), self.svc_argv())                                      # without the option the command is the old one

    def test_a_dry_run_accepts_a_tests_folder_that_does_not_exist_yet_and_still_refuses_the_surface_folder(self):
        run = self.root / ".deep-qa/runs" / RUN
        planned = run / "telegram" / "tests"
        argv = self.svc_argv(scratch=run / "telegram" / "scratch", tests=planned, dry_run=True)
        self.assertIn("%s:/qa/tests:ro" % planned, argv)
        self.assertFalse(planned.exists())
        with self.assertRaises(ValueError):
            self.svc_argv(tests=planned)                                                                  # a real call needs the folder
        with self.assertRaises(ValueError):
            self.svc_argv(tests=run / "telegram", dry_run=True)
        with self.assertRaises(ValueError):
            self.svc_argv(scratch=run / "telegram" / "x", tests=run / "telegram" / "x" / "tests", dry_run=True)

    def test_a_plain_space_is_a_fixed_value_and_any_other_white_space_is_not(self):
        pairs = lambda argv: [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        for value in ("app config ", "app ", " a", "a b c", " "):
            self.assertIn("COMP_LINE=" + value, pairs(self.svc_argv(env={"COMP_LINE": value})), value)      # one argument word of `docker run`: no shell sees it
        for value in ("a\tb", "a\nb", "a\rb", "a\u00a0b", "a\x0bb", "a\x0cb", "a b;c", "a $b", "a" * 257):
            with self.assertRaises(ValueError, msg=repr(value)):
                self.svc_argv(env={"COMP_LINE": value})

    def test_fixed_environment_values_are_plain_and_secrets_go_by_name(self):          # PF-8
        argv = self.svc_argv(env={"LOG_LEVEL": "debug", "MCP_TIMEOUT": "30"}, env_names=["API_TOKEN"])
        pairs = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        self.assertIn("LOG_LEVEL=debug", pairs)
        self.assertIn("MCP_TIMEOUT=30", pairs)
        self.assertIn("API_TOKEN", pairs)                                                # by name only
        self.assertFalse([p for p in pairs if p.startswith("API_TOKEN=")])
        bad_envs = [{"lower": "x"}, {"1A": "x"}, {"A-B": "x"}, {"HOME": "/x"}, {"DO_NOT_TRACK": "0"}, {"API_TOKEN": "x"}, {"DB_PASSWORD": "x"}, {"SECRET": "x"},
                    {"X": "a\tb"}, {"X": "a\nb"}, {"X": "a\u00a0b"}, {"X": "a;b"}, {"X": "$(id)"}, {"X": "`id`"}, {"X": "a\nb"}, {"X": "a|b"}, {"X": "a&b"}, {"X": "'q'"}, {"X": '"q"'},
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
        self.assertEqual(target_run.name(RUN, "probe"), "qa-%s-probe" % RUN)
        self.assertEqual(target_run.name(RUN, "cli-2"), "qa-%s-cli-2" % RUN)
        for role in ("", "Mcp", "a b", "-x", "1x", "mcp-", "a" * 40, "fwd", "egress", "mobsf", "tgrelay", "canary", "pub", "pub-sandbox", "node-inspector", "mcp\n", None):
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
                   dict(mounts=[Mount(Path("/tmp"), "/qa/home/x", "rw")], root=self.root), dict(env_names=["HOME"])):
            with self.assertRaises(ValueError, msg=kw):
                provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=name, **kw)
        (self.root / ".deep-qa/runs" / RUN / "mcp" / "out").mkdir()
        with_results = provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                           root=self.root, mounts=[Mount(self.root / ".deep-qa/runs" / RUN / "mcp" / "out", "/results", "rw")])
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

    def test_the_canary_listener_joins_the_target_or_forwarder_namespace_by_its_exact_name_only(self):      # Task 9: `qa-<run>-canary` in python-slim, for the same run
        canary = provision.canary_name(RUN)
        self.assertEqual(canary, "qa-%s-canary" % RUN)
        for run in ("", "x", None, RUN + "\n", "20261204-101500-ABCD"):
            with self.assertRaises(ValueError, msg=repr(run)):
                provision.canary_name(run)
        for network in ("container:qa-%s-mcp" % RUN, "container:qa-%s-fwd" % RUN, "none"):
            argv = provision.docker_argv("python-slim", ["-B", "/canary/canary_listener.py"], lock=self.lock, network=network, name=canary, entrypoint="python3")
            self.assertEqual(flag(argv, "--network"), network)
            self.assertEqual(flag(argv, "--name"), canary)
        scan = provision.docker_argv("python-slim", ["-B", "/canary/canary_listener.py"], lock=self.lock, network="qa-%s_qa_scan" % RUN, name=canary, entrypoint="python3")      # A2-4: its own run's scan network
        self.assertEqual(flag(scan, "--network"), "qa-%s_qa_scan" % RUN)
        for network in ("container:qa-%s-mcp" % RUN2, "container:qa-%s-fwd" % RUN2, "bridge", "host", "container:qa-%s-canary" % RUN, "qa-%s_qa_scan" % RUN2,
                        "qa-%s_publish" % RUN, "container:qa-%s-mcp\n" % RUN):
            with self.assertRaises(ValueError, msg=network):
                provision.docker_argv("python-slim", ["x"], lock=self.lock, network=network, name=canary)
        for name in (None, "", "qa-%s-canary" % RUN2, "qa-%s-canary-2" % RUN, "qa-%s-fwd" % RUN, "qa-%s-mcp" % RUN, "qa-%s-pub" % RUN, "qa-%s-node-inspector" % RUN, "canary", "qa-%s-canary\n" % RUN):
            with self.assertRaises(ValueError, msg=name):
                provision.docker_argv("python-slim", ["x"], lock=self.lock, network="container:qa-%s-mcp" % RUN, name=name)       # any other python-slim container is refused the target's namespace
            with self.assertRaises(ValueError, msg=name):
                provision.docker_argv("python-slim", ["x"], lock=self.lock, network="container:qa-%s-fwd" % RUN, name=name)
        mismatched = "container:qa-%s-mcp" % RUN2
        with self.assertRaises(ValueError):
            provision.docker_argv("python-slim", ["x"], lock=self.lock, network=mismatched, name=canary)                          # the run id of the name and of the namespace agree
        # a scanner never takes the name or the namespace, and the canary's name is not a Node tool's
        for tool in sorted((provision.SCAN_NET_TOOLS | {"squid", "mobsf", "trivy", "osv-scanner", "cats", "debian-slim"})):
            for network in ("container:qa-%s-mcp" % RUN, "container:qa-%s-fwd" % RUN):
                if network.endswith("-fwd") and tool in provision.SCAN_NET_TOOLS:
                    continue                                                           # the existing rule: a scanner may join the forwarder's namespace, under no run name at all
                with self.assertRaises(ValueError, msg=(tool, network)):
                    provision._check_network(tool, network, canary)
        with self.assertRaises(ValueError):
            provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="container:qa-%s-mcp" % RUN, name=canary)
        with self.assertRaises(ValueError):                                                    # and the target runner does not hand the name out
            target_run.name(RUN, "canary")

    def test_the_real_node_argv_is_read_by_the_guard_as_the_tool(self):                  # decision 1: tools laid out as /opt/<tool>/node_modules/...
        judge = self.judge()
        call = provision.node_argv("inspector", mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/call", era="auto", tool="echo", args_json='{"k":"v"}'), lock=self.lock,
                                   environ=self.tools_env, network="container:qa-%s-mcp" % RUN, name=provision.node_name(RUN, "inspector"))
        listing = provision.node_argv("inspector", mcp_cmd.inspector_argv(DEMO_MCP_URL, "tools/list", era="auto"), lock=self.lock, environ=self.tools_env,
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


class RealLock(Fixtures):
    """Task 5: the real lock (no stand-in entries) installed through `provision.install`, read by `node_mounts`, `node_argv`, the mount check and the guard."""

    judge = Bridge.judge

    def setUp(self):
        super().setUp()
        self.tools_env = install_fake_tools(self, self.lock)

    def test_each_node_tool_of_the_real_lock_is_laid_out_the_way_node_argv_reads_it(self):
        for tool in sorted(provision.NODE_TOOLS):
            entry = self.lock["tools"][tool]
            self.assertEqual(entry["source"], "npm")
            mounts = provision.node_mounts(self.lock, self.tools_env, [tool])
            self.assertEqual([(m.dst, m.mode) for m in mounts], [("/" "opt/node", "ro"), ("/" "opt/" + tool, "ro")])
            for mount in mounts:
                provision.check_tool_mount(mount, self.lock, self.tools_env)                       # the marker of a fresh install is accepted, with no link on the way
            script = provision.node_script(tool, self.lock)
            self.assertEqual(script, "node_modules/.bin/" + tool)
            installed = Path(mounts[1].src) / script
            self.assertTrue(installed.is_symlink() and installed.exists(), tool)                  # npm makes the bin a relative link, and it stays inside the mounted folder
            self.assertTrue(os.path.realpath(str(installed)).startswith(os.path.realpath(str(mounts[1].src)) + os.sep), tool)
            argv = provision.node_argv(tool, ["--help"], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, tool))
            self.assertEqual(argv[image_index(argv):][1:3], [NODE_BIN, "/" "opt/%s/%s" % (tool, script)])
            self.assertEqual(argv[image_index(argv):][3:], ["--help"])
            self.assertEqual(tools.required_class(argv), {"inspector": "mutate", "conformance": "active-scan", "mcp-proxy": "mutate"}[tool], tool)     # `--help` after the script: the guard reads the tool from the path

    def test_the_guard_judges_the_real_lock_commands_by_the_tool_and_the_method(self):
        judge = self.judge()
        net = "container:qa-%s-mcp" % RUN

        def run(tool, args, network=net):
            return provision.node_argv(tool, args, lock=self.lock, environ=self.tools_env, network=network, name=provision.node_name(RUN, tool))
        for method, wanted in (("tools/list", "observe"), ("resources/list", "observe"), ("tools/call", "mutate")):
            words = mcp_cmd.inspector_argv(DEMO_MCP_URL, method, era="auto", **({"tool": "echo", "args_json": '{"k":"v"}'} if method == "tools/call" else {}))
            argv = run("inspector", words)
            self.assertEqual(tools.required_class(argv), wanted, method)
            refusal = qa_guard._gate(judge, argv, "mcp:demo-server", "observe")[0]
            if wanted == "observe":
                self.assertIsNone(refusal, method)
            else:
                self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", wanted), method)
                self.assertIsNone(qa_guard._gate(judge, argv, "mcp:demo-server", wanted)[0], method)
        scan = run("conformance", ["server", "--url", "http://demo.example.test/mcp"], "none")
        bridge = run("mcp-proxy", ["--host", "127.0.0.1", "--port", "7000", "--", "node", "s.js"], "none")
        self.assertEqual((tools.required_class(scan), tools.required_class(bridge)), ("active-scan", "mutate"))
        self.assertEqual(qa_guard._gate(judge, scan, "mcp:demo-server", "mutate")[0]["required_class"], "active-scan")
        self.assertIsNone(qa_guard._gate(judge, scan, "mcp:demo-server", "active-scan")[0])
        self.assertEqual(qa_guard._gate(judge, bridge, "mcp:demo-server", "observe")[0]["required_class"], "mutate")

    def test_the_real_install_is_readable_by_the_non_root_container_user_under_any_umask(self):
        held = os.umask(0o077)
        try:
            env = install_fake_tools(self, self.lock)
        finally:
            os.umask(held)
        for tool in sorted(provision.NODE_TOOLS):
            for current, folders, files in os.walk(str(provision.install_dir(tool, self.lock, env))):
                for name in [""] + folders + files:
                    path = os.path.join(current, name) if name else current
                    if os.path.islink(path):
                        continue
                    mode = stat.S_IMODE(os.lstat(path).st_mode)
                    self.assertEqual(mode & (0o005 if os.path.isdir(path) else 0o004), 0o005 if os.path.isdir(path) else 0o004, path)
        mounts = provision.node_mounts(self.lock, env, ["inspector"])
        for mount in mounts:
            provision.check_tool_mount(mount, self.lock, env)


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


class ToolsFixtures(Fixtures):
    def setUp(self):
        super().setUp()
        self.tools_env = install_fake_tools(self, self.lock)

    def faked(self, uid, gid, euid=None):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(os, "getuid", return_value=uid))
        stack.enter_context(mock.patch.object(os, "getgid", return_value=gid))
        stack.enter_context(mock.patch.object(os, "geteuid", return_value=uid if euid is None else euid))
        return stack


class FixRound1(ToolsFixtures):
    """Review of task 4: never uid 0, tool mounts only from the provisioner, and a run-owned copy of a binary target."""

    # -- 1. never uid 0 --------------------------------------------------------------------------------------------------------------------
    def test_an_explicit_root_user_is_refused_in_every_form(self):
        for user in ("0", "0:0", "root", "root:root", "1000:0", "0:1000", "00:1", "1:00", "1000", "1000:", ":1000", "nobody", "nobody:nogroup", "1000:1000:1",
                     "-1:5", "+5:5", " 1:1", "1:1 ", "4294967295:1", "99999999999:1", "1:1\n", "", 5, ["1:1"]):
            with self.assertRaises(ValueError, msg=repr(user)):
                self.svc_argv(user=user)
            with self.assertRaises(ValueError, msg=repr(user)):
                provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "inspector"), user=user)
            with self.assertRaises(ValueError, msg=repr(user)):
                provision.unprivileged_user(user)
        argv = self.svc_argv(user="1000:2000")
        self.assertEqual(flag(argv, "--user"), "1000:2000")
        self.assertTrue([a for a in argv if a.startswith("/qa/home:") and "uid=1000,gid=2000" in a])

    def test_the_default_user_is_the_callers_ids_or_one_fixed_non_root_id(self):
        with self.faked(0, 0):
            self.assertEqual(provision.default_user(), provision.FALLBACK_USER)
            argv = self.svc_argv()
            self.assertEqual(flag(argv, "--user"), "65534:65534")
            home = [argv[i + 1] for i, a in enumerate(argv) if a == "--tmpfs" and argv[i + 1].startswith("/qa/home:")][0]
            self.assertIn("uid=65534,gid=65534", home)
            self.assertEqual(flag(self.bin_argv(), "--user"), "65534:65534")
            node = provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "inspector"))
            self.assertEqual(flag(node, "--user"), "65534:65534")
            self.assertTrue([a for a in node if a.startswith("/qa/home:") and "uid=65534,gid=65534" in a])
        with self.faked(1234, 5678):
            self.assertEqual(provision.default_user(), "1234:5678")
            argv = self.svc_argv()
            self.assertEqual(flag(argv, "--user"), "1234:5678")
            self.assertTrue([a for a in argv if a.startswith("/qa/home:") and "uid=1234,gid=5678" in a])
            node = provision.node_argv("inspector", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "inspector"))
            self.assertEqual(flag(node, "--user"), "1234:5678")
        for uid, gid in ((1234, 0), (0, 5678)):                                            # a non-root user in the root group is still a root group
            with self.faked(uid, gid):
                self.assertEqual(flag(self.svc_argv(), "--user"), provision.FALLBACK_USER)
        self.assertEqual(provision.FALLBACK_USER, "%d:%d" % (provision.FALLBACK_UID, provision.FALLBACK_UID))
        self.assertGreater(provision.FALLBACK_UID, 0)

    def test_the_scratch_folder_is_handed_to_the_container_user_only_when_the_caller_is_root(self):
        mine = self.root / ".deep-qa/runs" / RUN / "mcp"
        with self.faked(0, 0):
            argv = self.svc_argv(scratch=mine)
            self.assertEqual(self.chowned, [(mine.stat().st_ino, 65534, 65534)])                  # that one folder, to the fixed id
            self.assertEqual(flag(argv, "--user"), "65534:65534")
            self.chowned.clear()
            self.svc_argv(scratch=mine, user="1000:2000")
            self.assertEqual(self.chowned, [(mine.stat().st_ino, 1000, 2000)])
            self.chowned.clear()
            with self.assertRaises(ValueError):                                          # nothing is changed when the command is refused
                self.svc_argv(scratch=mine, env={"X": "a;b"})
            with self.assertRaises(ValueError):
                self.svc_argv(scratch=self.root / ".deep-qa")
            self.assertEqual(self.chowned, [])
            self.svc_argv()                                                              # no scratch, nothing to hand over
            self.assertEqual(self.chowned, [])
        with self.faked(1234, 5678):
            self.svc_argv(scratch=mine)
            self.assertEqual(self.chowned, [])                                           # the caller made it and is the user

    # -- 2. mount sources ---------------------------------------------------------------------------------------------------------------------
    def test_a_tool_mount_must_be_an_install_of_the_provisioner(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        command = ["/" "opt/node/bin/node", "x.js"]
        self.svc_argv(tool_mounts=good, command=command)                                 # what node_mounts made is accepted
        sock_dir = make_project(self, {})
        sock = sock_dir / "s.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(sock))
        stray = make_project(self, {"x.js": "1"})
        copied = make_project(self, {})
        shutil.copytree(str(good[1].src), str(copied / "inspector"))                     # a copy of a real install, placed elsewhere, marker and all
        other_tool = provision.node_mounts(self.lock, self.tools_env, ["conformance"])[1].src
        for src in ("/etc", "/root", "/va" "r/lib/docker", "/proc", "/", str(sock), str(stray), str(copied / "inspector"), str(other_tool), str(good[1].src) + "/node_modules",
                    str(good[1].src.parent), str(good[0].src.parent / "x"), "/tmp"):
            for dst in ("/" "opt/node", "/" "opt/inspector"):
                with self.assertRaises(ValueError, msg=(src, dst)):
                    self.svc_argv(tool_mounts=[Mount(Path(src), dst, "ro")], command=command)
        with self.assertRaises(ValueError):                                              # an install laid out for another name
            self.svc_argv(tool_mounts=[Mount(good[1].src, "/" "opt/node", "ro")], command=command)
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[Mount(good[0].src, "/" "opt/inspector", "ro")], command=command)
        for dst in ("/", "/" "opt", "/" "opt/evil", "/" "opt/bats"):
            with self.assertRaises(ValueError, msg=dst):
                self.svc_argv(tool_mounts=[Mount(good[1].src, dst, "ro")], command=command)
        shaped = make_project(self, {})
        (shaped / "inspector").mkdir()
        os.symlink(str(good[1].src), str(shaped / "inspector" / pinned("inspector")))                # laid out like an install, but a link to one
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[Mount(shaped / "inspector" / pinned("inspector"), "/" "opt/inspector", "ro")], command=command)
        wrong_parent = make_project(self, {})
        shutil.copytree(str(good[1].src), str(wrong_parent / "elsewhere" / "1.0.0"))     # a real copy, marker and version folder included, under another name
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[Mount(wrong_parent / "elsewhere" / "1.0.0", "/" "opt/inspector", "ro")], command=command)
        marker = Path(good[1].src) / provision.MARKER
        marker.write_text(json.dumps({"name": "inspector", "version": "0.0.1"}))          # an install of another version
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[good[1]], command=command)
        marker.unlink()
        with self.assertRaises(ValueError):                                              # no marker
            self.svc_argv(tool_mounts=[good[1]], command=command)

    def test_extra_mounts_of_a_node_tool_are_subfolders_of_a_surface_folder_of_this_run(self):
        def argv(mount, **kw):
            return provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                       root=self.root, mounts=[mount], **kw)
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        (surface / "out").mkdir()
        (surface / "out" / "deep").mkdir()
        ok = argv(Mount(surface / "out", "/results", "rw"))
        self.assertTrue(any(a == "%s:/results:rw" % (surface / "out") for a in ok))
        self.assertTrue(any(a == "%s:/results/deep:ro" % (surface / "out" / "deep") for a in argv(Mount(surface / "out" / "deep", "/results/deep", "ro"))))
        os.symlink(str(surface / "out"), str(surface / "alias"))
        other = self.root / ".deep-qa/runs" / RUN2 / "mcp" / "out"
        other.mkdir(parents=True)
        (self.root / ".deep-qa/runs" / RUN / "reports").mkdir()
        (self.root / ".deep-qa/runs" / RUN / "reports" / "sub").mkdir()
        for src in (surface, self.root / ".deep-qa/runs" / RUN, self.root / ".deep-qa", self.root, Path("/etc"), Path("/root"), Path("/va" "r/lib/docker"),
                    Path("/var/run/docker.sock"), surface / "alias", surface / "missing", surface / "out" / ".." / "out", surface / ".." / "mcp" / "out",
                    other, self.root / ".deep-qa/runs" / RUN / "reports" / "sub", Path("relative/out"), surface / "a:b"):
            with self.assertRaises(ValueError, msg=str(src)):
                argv(Mount(src, "/results", "rw"))
        for dst in ("/", "/" "opt/x", "/tmp", "/tmp/qa-sample", "/qa/home", "/qa/home/x", "/results/", "/results/../x", "results", ":/x", "/a:b"):
            with self.assertRaises(ValueError, msg=dst):
                argv(Mount(surface / "out", dst, "rw"))
        with self.assertRaises(ValueError):                                              # without the root nothing can be checked
            provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                mounts=[Mount(surface / "out", "/results", "rw")])
        with self.assertRaises(ValueError):
            argv(Mount(surface / "out", "/results", "rwx"))
        with self.assertRaises(ValueError):                                              # two extra mounts at one path
            provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                root=self.root, mounts=[Mount(surface / "out", "/results", "rw"), Mount(surface / "out" / "deep", "/results", "rw")])

    def test_a_writable_extra_mount_is_handed_to_the_container_user_when_the_caller_is_root(self):
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        (surface / "out").mkdir()
        with self.faked(0, 0):
            provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                root=self.root, mounts=[Mount(surface / "out", "/results", "rw")])
            self.assertEqual(self.chowned, [((surface / "out").stat().st_ino, 65534, 65534)])
            self.chowned.clear()
            provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                root=self.root, mounts=[Mount(surface / "out", "/results", "ro")])
            self.assertEqual(self.chowned, [])

    def test_the_mount_check_never_takes_a_root_or_unnormal_destination(self):
        for dst in ("/", "//", "/a/", "/a/../b", "/a//b", "/./a", "a", ""):
            with self.assertRaises(ValueError, msg=dst):
                provision._check_mount(Mount(Path("/tmp"), dst, "ro"))
        self.assertEqual(provision._check_mount(Mount(Path("/tmp"), "/a/b", "ro")), "/tmp:/a/b:ro")

    # -- 3. the binary swap window -------------------------------------------------------------------------------------------------------
    def mounted(self, argv):
        return [a for a in (argv[i + 1] for i, x in enumerate(argv) if x == "-v") if a.endswith(":/qa/bin/shopctl:ro")][0].split(":")[0]

    def test_the_binary_is_mounted_as_a_run_owned_copy_never_from_the_project(self):
        argv = self.bin_argv()
        source = Path(self.mounted(argv))
        self.assertEqual(source, target_run.binary_copy_path(self.root, RUN, self.binary))
        self.assertEqual(source, self.root / ".deep-qa/runs" / RUN / "targets" / "shopctl" / "shopctl")
        self.assertNotEqual(source, self.root.resolve() / "dist/shopctl")
        self.assertTrue(source.is_file() and not source.is_symlink())
        self.assertEqual(source.read_text(), (self.root / "dist/shopctl").read_text())
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o755)                     # the executable bit is kept
        for folder in (source.parent, source.parent.parent):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in source.parent.iterdir()), [".stamp-shopctl", "shopctl"])         # the stamp of the copy, and no temporary file
        os.chmod(str(source.parent.parent), 0o755)                                       # a folder of the run that is open to others is closed again
        self.bin_argv()
        self.assertEqual(stat.S_IMODE(source.parent.parent.stat().st_mode), 0o700)
        (self.root / "dist/data.bin").write_text("x")
        os.chmod(self.root / "dist/data.bin", 0o600)
        plain = target_run.Launch(name="plainbin", run=("plainbin",), binary="dist/data.bin")
        copy = Path(self.mounted_of(target_run.argv(plain, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"))))
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o644)

    def mounted_of(self, argv):
        return [a for a in (argv[i + 1] for i, x in enumerate(argv) if x == "-v") if ":/qa/bin/" in a][0].split(":")[0]

    def test_swapping_the_project_file_after_the_copy_changes_nothing_that_is_mounted(self):
        argv = self.bin_argv()
        source = Path(self.mounted(argv))
        held = open(str(source), "rb")                                                   # what a running container has mounted
        self.addCleanup(held.close)
        original = held.read()
        held.seek(0)
        (self.root / "dist/shopctl").write_text("#!/bin/sh\necho swapped\n")
        os.unlink(str(self.root / "dist/shopctl"))
        os.symlink("/etc/passwd", str(self.root / "dist/shopctl"))                      # and then a link, as the swap would do
        self.assertEqual(source.read_bytes(), original)                                  # the copy, and the mount's source, are as they were
        self.assertEqual(held.read(), original)
        held.seek(0)
        self.assertEqual(self.mounted(argv), str(source))
        # a later command is refused (the link) and leaves the copy alone
        with self.assertRaises(ValueError):
            self.bin_argv()
        self.assertEqual(source.read_bytes(), original)
        # a later command for a changed regular file replaces the copy atomically: the old one stays readable to whoever has it open
        os.unlink(str(self.root / "dist/shopctl"))
        (self.root / "dist/shopctl").write_text("#!/bin/sh\necho new\n")
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.bin_argv()
        self.assertEqual(source.read_text(), "#!/bin/sh\necho new\n")
        self.assertEqual(held.read(), original)                                          # the old inode is still what the running container has

    def test_a_link_is_refused_when_the_file_is_opened_even_if_the_scope_check_passed(self):
        (self.root / "other").write_text("x")
        os.chmod(self.root / "other", 0o755)
        real = targets.binary_problem

        def swap_after_the_check(root, binary, must_exist=False):
            answer = real(root, binary, must_exist=must_exist)                           # the check sees a regular file ...
            os.unlink(str(self.root / "dist/shopctl"))
            os.symlink(str(self.root / "other"), str(self.root / "dist/shopctl"))        # ... and the swap comes after it
            return answer
        with mock.patch.object(targets, "binary_problem", swap_after_the_check):
            with self.assertRaises(ValueError) as caught:
                self.bin_argv()
        self.assertIn("link", str(caught.exception))
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "targets" / "shopctl" / "shopctl").exists())       # nothing was copied
        # a link anywhere on the way is refused at open too
        os.unlink(str(self.root / "dist/shopctl"))
        (self.root / "real").mkdir()
        (self.root / "real/shopctl").write_text("x")
        os.symlink(str(self.root / "real"), str(self.root / "via"))
        with self.assertRaises(ValueError):
            target_run._open_inside(self.root, "via/shopctl")
        with self.assertRaises(ValueError):
            target_run._open_inside(self.root, "dist/nothing")
        os.mkfifo(str(self.root / "fifo"))
        with self.assertRaises(ValueError):                                              # not a regular file (and opening it does not block)
            target_run._open_inside(self.root, "fifo")
        descriptor = target_run._open_inside(self.root, "real/shopctl")
        os.close(descriptor)

    def test_a_binary_that_is_too_large_or_a_run_without_a_folder_is_refused_and_leaves_no_copy(self):
        with mock.patch.object(target_run, "MAX_BINARY_BYTES", 4):
            with self.assertRaises(ValueError):
                self.bin_argv()
        self.assertEqual(list((self.root / ".deep-qa/runs" / RUN / "targets" / "shopctl").iterdir()), [])
        other = "20261204-101502-cafe"
        with self.assertRaises(ValueError):
            target_run.argv(self.binary, root=self.root, run_id=other, lock=self.lock, name=target_run.name(other, "cli"))
        # a refused command copies nothing
        shutil.rmtree(str(self.root / ".deep-qa/runs" / RUN / "targets"))
        with self.assertRaises(ValueError):
            self.bin_argv(env={"X": "a;b"})
        self.assertFalse((self.root / ".deep-qa/runs" / RUN / "targets").exists())
        # a folder of the copy that is a link is refused
        outside = make_project(self, {})
        os.symlink(str(outside), str(self.root / ".deep-qa/runs" / RUN / "targets"))
        with self.assertRaises(ValueError):
            self.bin_argv()
        self.assertEqual(list(outside.iterdir()), [])


class FixRound2(ToolsFixtures):
    """Second review of task 4: a tool mount is anchored to the tools folder, and the root chown cannot follow a link swapped in after the check."""

    def planted_copy(self, good):
        elsewhere = make_project(self, {})
        shutil.copytree(str(good[1].src), str(elsewhere / "fake" / "inspector" / "1.0.0"))        # a layout and a marker copied from the real install
        return elsewhere / "fake" / "inspector" / "1.0.0"

    def test_a_tool_mount_outside_the_tools_folder_is_refused_whatever_it_looks_like(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        mounted = self.svc_argv(tool_mounts=good, command=["/" "opt/node/bin/node", "x.js"])
        self.assertTrue([a for a in mounted if a.endswith(":/" "opt/inspector:ro")])         # the real install is accepted
        planted = self.planted_copy(good)
        self.assertTrue((planted / provision.MARKER).is_file())
        with self.assertRaises(ValueError):
            self.svc_argv(tool_mounts=[good[0], Mount(planted, "/" "opt/inspector", "ro")], command=["x"])
        with self.assertRaises(ValueError):                                              # not the tools folder named by `environ` either
            provision.check_tool_mount(good[1], self.lock, {"DEEP_QA_TOOLS_DIR": str(planted.parents[2])})
        with self.assertRaises(ValueError):                                              # nor the user's default folder when none is named
            provision.check_tool_mount(good[1], self.lock, {"HOME": str(make_project(self, {}))})

    def test_the_source_is_compared_as_written_a_trailing_dot_or_slash_is_refused(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        src = str(good[1].src)
        provision.check_tool_mount(good[1], self.lock, self.tools_env)
        for written in (src + "/.", src + "/", src + "//", src + "/../" + pinned("inspector"), src.replace("/inspector/", "/inspector/./"), src.replace("/inspector/", "//inspector/"),
                        os.path.dirname(src) + "/../inspector/" + pinned("inspector"), ""):
            with self.assertRaises(ValueError, msg=written):
                provision.check_tool_mount(Mount(written, "/" "opt/inspector", "ro"), self.lock, self.tools_env)       # type: ignore[arg-type]
        node = good[0]
        for written in (str(node.src) + "/.", str(node.src) + "/"):
            with self.assertRaises(ValueError, msg=written):
                provision.check_tool_mount(Mount(written, "/" "opt/node", "ro"), self.lock, self.tools_env)       # type: ignore[arg-type]

    def test_a_marker_of_another_name_or_version_is_refused(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        marker = Path(good[1].src) / provision.MARKER
        saved = marker.read_text()
        for content in ({"name": "inspector", "version": "0.0.1"}, {"name": "conformance", "version": "1.0.0"}, {"version": "1.0.0"}, {"name": "inspector"}, {}):
            marker.write_text(json.dumps(content))
            with self.assertRaises(ValueError, msg=content):
                provision.check_tool_mount(good[1], self.lock, self.tools_env)
        marker.write_text(saved)
        provision.check_tool_mount(good[1], self.lock, self.tools_env)

    def test_a_marker_that_is_a_link_is_no_marker(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        marker = Path(good[1].src) / provision.MARKER
        planted = make_project(self, {})
        shutil.copy(str(marker), str(planted / "marker.json"))                            # the very content of the real marker
        marker.unlink()
        os.symlink(str(planted / "marker.json"), str(marker))
        with self.assertRaises(ValueError):
            provision.check_tool_mount(good[1], self.lock, self.tools_env)
        marker.unlink()
        shutil.copy(str(planted / "marker.json"), str(marker))
        provision.check_tool_mount(good[1], self.lock, self.tools_env)                   # the same content as a regular file is accepted
        node_marker = Path(good[0].src).parent / provision.MARKER                         # Node's marker sits in the install folder above its asset folder
        saved = node_marker.read_bytes()
        node_marker.unlink()
        os.symlink(str(planted / "marker.json"), str(node_marker))
        with self.assertRaises(ValueError):
            provision.check_tool_mount(good[0], self.lock, self.tools_env)
        node_marker.unlink()
        node_marker.write_bytes(saved)
        provision.check_tool_mount(good[0], self.lock, self.tools_env)
        node_marker.write_text("[1]")                                                     # not an object
        with self.assertRaises(ValueError):
            provision.check_tool_mount(good[0], self.lock, self.tools_env)

    def test_a_link_in_any_parent_folder_is_refused(self):
        good = provision.node_mounts(self.lock, self.tools_env, ["inspector"])
        tools_folder = Path(self.tools_env["DEEP_QA_TOOLS_DIR"])
        # the tools folder reached through a link: the mount must carry the real path, which `node_mounts` writes
        via = make_project(self, {}) / "via"
        os.symlink(str(tools_folder), str(via))
        linked = {"DEEP_QA_TOOLS_DIR": str(via)}
        again = provision.node_mounts(self.lock, linked, ["inspector"])
        self.assertEqual([m.src for m in again], [m.src for m in good])
        provision.check_tool_mount(again[1], self.lock, linked)
        written = Mount(via / "inspector" / pinned("inspector"), "/" "opt/inspector", "ro")
        with self.assertRaises(ValueError):
            provision.check_tool_mount(written, self.lock, linked)
        # a folder of the install swapped for a link after the path was built: the string is the expected one, the walk refuses
        decoy = make_project(self, {})
        shutil.copytree(str(Path(good[1].src).parent), str(decoy / "inspector"))
        real = tools_folder / "inspector"
        moved = tools_folder / "inspector.real"
        real.rename(moved)
        os.symlink(str(decoy / "inspector"), str(real))
        with self.assertRaises(ValueError):
            provision.check_tool_mount(good[1], self.lock, self.tools_env)
        real.unlink()
        moved.rename(real)
        provision.check_tool_mount(good[1], self.lock, self.tools_env)
        version = Path(good[1].src)
        version.rename(version.with_name(pinned("inspector") + ".real"))
        os.symlink(str(decoy / "inspector" / pinned("inspector")), str(version))                     # the last part is a link
        with self.assertRaises(ValueError):
            provision.check_tool_mount(good[1], self.lock, self.tools_env)

    # -- hand-over --------------------------------------------------------------------------------------------------------------------
    def swapping(self, folder, how):
        """A `copy_binary` that, while the command is being built, swaps `folder` as the target container could (it has /scratch read-write)."""
        real = target_run.copy_binary

        def swap(*args, **kw):
            result = real(*args, **kw)
            how(folder)
            return result
        return swap

    def test_a_scratch_folder_swapped_for_a_link_after_the_check_is_not_chowned_through(self):
        victim = make_project(self, {"keep": "x"})
        before = os.stat(str(victim))
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        scratch = surface / "out"
        scratch.mkdir()

        def to_link(folder):
            folder.rename(folder.with_name("out.gone"))
            os.symlink(str(victim), str(folder))
        with self.faked(0, 0):
            with mock.patch.object(target_run, "copy_binary", self.swapping(scratch, to_link)):
                with self.assertRaises(ValueError) as caught:
                    self.bin_argv(scratch=scratch)
        self.assertIn("link", str(caught.exception))
        self.assertEqual(self.chowned, [])                                               # nothing was chowned, through the link or otherwise
        after = os.stat(str(victim))
        self.assertEqual((after.st_uid, after.st_gid, after.st_ino), (before.st_uid, before.st_gid, before.st_ino))

    def test_a_scratch_folder_swapped_for_another_folder_is_refused(self):
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        scratch = surface / "out"
        scratch.mkdir()

        def to_other_folder(folder):
            folder.rename(folder.with_name("out.gone"))
            folder.mkdir()
        with self.faked(0, 0):
            with mock.patch.object(target_run, "copy_binary", self.swapping(scratch, to_other_folder)):
                with self.assertRaises(ValueError) as caught:
                    self.bin_argv(scratch=scratch)
        self.assertIn("replaced", str(caught.exception))
        self.assertEqual(self.chowned, [])

    def test_a_writable_extra_mount_swapped_after_the_check_is_not_chowned_through(self):
        victim = make_project(self, {})
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        (surface / "out").mkdir()
        real = provision.docker_argv

        def swap_then_build(*args, **kw):
            built = real(*args, **kw)
            (surface / "out").rename(surface / "out.gone")
            os.symlink(str(victim), str(surface / "out"))
            return built
        with self.faked(0, 0), mock.patch.object(provision, "docker_argv", swap_then_build):
            with self.assertRaises(ValueError):
                provision.node_argv("conformance", [], lock=self.lock, environ=self.tools_env, network="none", name=provision.node_name(RUN, "conformance"),
                                    root=self.root, mounts=[Mount(surface / "out", "/results", "rw")])
        self.assertEqual(self.chowned, [])

    def test_a_run_folder_that_belongs_to_another_user_is_refused_whoever_the_caller_is(self):
        folder = self.root / ".deep-qa/runs" / RUN / "scratch-probe"
        folder.mkdir()
        os.chmod(str(folder), 0o755)
        target_run._private_dir(folder)                                                      # the caller's own folder is accepted and narrowed to 0700
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        with mock.patch.object(target_run, "EUID", lambda: os.geteuid() + 1):                # the same folder seen by a caller that is somebody else: it is not theirs
            with self.assertRaises(ValueError) as caught:
                target_run._private_dir(folder)
        self.assertIn("not a folder of this user", str(caught.exception))
        link = folder.with_name("scratch-link")
        os.symlink(str(folder), str(link))
        with self.assertRaises(ValueError):                                                  # a link is never a folder of the caller
            target_run._private_dir(link)

    def test_private_dir_never_chmods_through_a_swapped_link(self):
        # the folder is swapped for a link to somebody else's folder between the owner check and the chmod: the mode is set on the descriptor that was checked, so the victim is never touched
        runs = self.root / ".deep-qa/runs" / RUN
        victim = self.root / "victim"
        victim.mkdir()
        os.chmod(str(victim), 0o755)
        for label, made in (("a folder that is there", True), ("a folder that is made now", False)):
            folder = runs / ("swap-" + label.split()[-1])
            if made:
                folder.mkdir()
                os.chmod(str(folder), 0o755)
            swapped: list = []

            def swap(real):
                def wrapper(*args, **kwargs):
                    result = real(*args, **kwargs)
                    if not swapped and _real_is_folder(folder):
                        swapped.append(True)
                        os.rename(str(folder), str(folder) + ".moved")
                        os.symlink(str(victim), str(folder))
                    return result
                return wrapper
            with mock.patch.object(os, "lstat", swap(os.lstat)), mock.patch.object(os, "stat", swap(os.stat)), mock.patch.object(os, "fstat", swap(os.fstat)):
                try:
                    target_run._private_dir(folder)
                except ValueError:
                    pass
            self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o755, label)               # the link's target is untouched
            self.assertTrue(swapped, label)                                                    # the swap really happened between the check and the mode change
            if os.path.exists(str(folder) + ".moved"):
                self.assertEqual(stat.S_IMODE(os.stat(str(folder) + ".moved").st_mode), 0o700, label)   # the folder that was checked is the one that was narrowed

    def test_private_dir_refuses_a_link_without_following_it_and_a_file(self):
        runs = self.root / ".deep-qa/runs" / RUN
        victim = self.root / "victim2"
        victim.mkdir()
        os.chmod(str(victim), 0o755)
        link = runs / "to-victim"
        os.symlink(str(victim), str(link))
        with self.assertRaises(ValueError):
            target_run._private_dir(link)
        self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o755)
        plain = runs / "a-file"
        plain.write_text("x")
        with self.assertRaises(ValueError):
            target_run._private_dir(plain)

    def test_the_normal_hand_over_still_works_through_the_descriptor(self):
        surface = self.root / ".deep-qa/runs" / RUN / "mcp"
        scratch = surface / "out"
        scratch.mkdir()
        with self.faked(0, 0):
            self.bin_argv(scratch=scratch)
        self.assertEqual(self.chowned, [(scratch.stat().st_ino, 65534, 65534)])
        checked = provision.run_folder(self.root, RUN, scratch, allow_surface=True)
        self.assertEqual(checked.identity, (scratch.stat().st_dev, scratch.stat().st_ino))
        with self.faked(0, 0):
            with self.assertRaises(ValueError) as caught:                                # a plain string was never checked
                provision.hand_over(str(scratch), "1:1")
            self.assertIn("checked", str(caught.exception))
        with self.faked(1234, 5678):
            provision.hand_over(str(scratch), "1:1")                                     # not root: nothing to do, nothing asked
        self.assertEqual(len(self.chowned), 1)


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
            self.row("999999999999", "qa-%s-canary" % RUN, tool="canary"),                            # the probes' listener goes with the target
            self.row("dddddddddddd", "qa-%s-mcp" % RUN2, run=RUN2),                                   # another run's
            self.row("eeeeeeeeeeee", "qa-%s-zap" % RUN, tool="zap"),                                  # another tool of this run
            self.row("ffffffffffff", "web", extra=",com.docker.compose.project=qa-" + RUN),            # a Compose service
            {"ID": "111111111111", "Names": "unrelated", "Labels": "other=1", "State": "running"},
        ])
        removed = target_run.cleanup(self.root, RUN, runner=engine)
        self.assertEqual(removed, 4)
        rm = [c for c in engine.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(sorted(c[-1] for c in rm), ["999999999999", "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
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


class BinaryCopiedOnce(Fixtures):
    """Fix round 1 of task 10: the run's copy of a binary is made once and kept while the source is the same; a dry run changes nothing on disk."""

    def setUp(self):
        super().setUp()
        self.source = self.root / "dist/shopctl"
        self.copies = []
        real = target_run._stream_copy

        def spy(source, out):
            self.copies.append(1)
            return real(source, out)

        patch = mock.patch.object(target_run, "_stream_copy", spy)
        patch.start()
        self.addCleanup(patch.stop)

    def copy_path(self):
        return target_run.binary_copy_path(self.root, RUN, self.binary)

    def test_a_second_call_does_not_copy_again_and_a_changed_source_is_copied_again(self):
        self.bin_argv()
        self.assertEqual(len(self.copies), 1)
        first = os.lstat(str(self.copy_path()))
        for _ in range(3):
            self.bin_argv()
        self.assertEqual(len(self.copies), 1)                                            # one copy for four calls
        self.assertEqual(os.lstat(str(self.copy_path())).st_ino, first.st_ino)
        stamp = self.copy_path().parent / ".stamp-shopctl"
        self.assertEqual(stat.S_IMODE(stamp.stat().st_mode), 0o600)
        info = os.stat(str(self.source))
        self.source.write_text("#!/bin/sh\n")                                           # the same bytes, a new mtime: the source was touched
        os.utime(str(self.source), ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        os.chmod(str(self.source), 0o755)
        self.bin_argv()
        self.assertEqual(len(self.copies), 2)
        os.utime(str(self.source), ns=(info.st_atime_ns, os.stat(str(self.source)).st_mtime_ns))
        self.bin_argv()
        self.assertEqual(len(self.copies), 2)
        before = os.stat(str(self.source))
        self.source.write_text("#!/bin/sh\n#")                                          # other bytes, the same size is not needed: size differs
        os.utime(str(self.source), ns=(before.st_atime_ns, before.st_mtime_ns))
        self.bin_argv()
        self.assertEqual(len(self.copies), 3)
        self.assertEqual(self.copy_path().read_text(), "#!/bin/sh\n#")

    def test_other_bytes_with_the_same_size_and_mtime_are_seen_by_the_hash(self):
        self.source.write_text("#!/bin/sh\naaaa\n")
        self.bin_argv()
        stamp_info = os.stat(str(self.source))
        inode_before = stamp_info.st_ino
        with open(str(self.source), "r+b") as handle:                                   # written in place: same inode, same size
            handle.seek(10)
            handle.write(b"bbbb")
        os.utime(str(self.source), ns=(stamp_info.st_atime_ns, stamp_info.st_mtime_ns))
        self.assertEqual((os.stat(str(self.source)).st_ino, os.stat(str(self.source)).st_size, os.stat(str(self.source)).st_mtime_ns), (inode_before, stamp_info.st_size, stamp_info.st_mtime_ns))
        self.bin_argv()
        self.assertEqual(len(self.copies), 2)
        self.assertIn("bbbb", self.copy_path().read_text())
        with mock.patch.object(target_run, "BIN_HASH_LIMIT", 2):                          # above the limit only the stat is judged: no hash, so the same stat is the same file
            self.bin_argv()
            before = len(self.copies)
            self.bin_argv()
            self.assertEqual(len(self.copies), before)

    def test_a_replaced_copy_a_damaged_stamp_or_a_linked_stamp_is_copied_again(self):
        self.bin_argv()
        copy = self.copy_path()
        stamp = copy.parent / ".stamp-shopctl"
        os.unlink(str(copy))                                                              # what a run's folder never holds: the copy gone
        self.bin_argv()
        self.assertEqual(len(self.copies), 2)
        replacement = copy.parent / "other"
        replacement.write_text("#!/bin/sh\n")
        os.replace(str(replacement), str(copy))                                           # another file in its place: the inode is not the stamped one
        self.bin_argv()
        self.assertEqual(len(self.copies), 3)
        stamp.write_text("not json")
        self.bin_argv()
        self.assertEqual(len(self.copies), 4)
        os.unlink(str(stamp))
        os.symlink(str(self.root / "src/app.py"), str(stamp))                             # a link is never read as the stamp
        self.bin_argv()
        self.assertEqual(len(self.copies), 5)
        self.assertFalse(stamp.is_symlink())

    def test_a_dry_run_changes_nothing_on_disk_and_builds_the_same_command(self):
        runs = self.root / ".deep-qa/runs" / RUN
        scratch = runs / "cli" / "scratch"
        dry = target_run.argv(self.binary, ["--help"], root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=scratch, dry_run=True)
        self.assertFalse((runs / "targets").exists())
        self.assertFalse(scratch.exists())
        self.assertEqual((self.copies, self.chowned), ([], []))
        with mock.patch.object(provision.os, "geteuid", lambda: 0):
            target_run.argv(self.binary, ["--help"], root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=runs / "cli", dry_run=True)
        self.assertEqual(self.chowned, [])                                                # no hand-over, even as root
        scratch.mkdir()
        real = target_run.argv(self.binary, ["--help"], root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=scratch)
        self.assertEqual(dry, real)
        for bad in (runs / "cli" / ".." / "x", runs / "mcp" / "a b", self.root / "elsewhere", runs / "nosuchsurface" / "x"):
            with self.assertRaises(ValueError, msg=str(bad)):
                target_run.argv(self.binary, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=bad, dry_run=True)
        os.symlink(str(self.root / "src"), str(runs / "cli" / "link"))
        with self.assertRaises(ValueError):                                               # a link is not a folder that does not exist yet
            target_run.argv(self.binary, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=runs / "cli" / "link", dry_run=True)


if __name__ == "__main__":
    unittest.main()
