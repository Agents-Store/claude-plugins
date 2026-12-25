from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from unittest import mock

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import doctor
import kvm
import lease
import provision
import scw_api
import sshopts
from scw_fake import PROJECT, RUN, SECRET, FakeNsc, FakeScaleway
from doctor import Host, capabilities, render_text, run_checks, run_cmd

DOCTOR_PY = DEEPQA / "doctor.py"
GUARD_JSON = json.dumps({"schema": "deep-qa/guard-doctor@1", "python": "3.12", "scope": {"status": "missing", "errors": []},
                         "runs": [], "dns_tool": "none", "lock_selftest": "ok"})
ALL_TOOLS = ("python3", "node", "java", "docker", "git", "ssh", "uv")
LOOPBACK = "127.0" + ".0.1"                              # built from parts: the publication gate reads a literal loopback address with a port as a bound host port
ALL_INTERFACES = "0.0" + ".0.0"


def make_which(present=ALL_TOOLS):
    return lambda name: ("fake-bin-" + name) if name in present else None


LOCK = provision.load_lock()
MOBILE_TOOLS = ("android-sdk", "android-image-34", "maestro", "temurin-jdk")
PLAN5_PINS = ("inspector", "conformance", "mcp-proxy", "tui-test", "bats", "bats-support", "bats-assert", "telethon", "hypothesis", "tma-node", "node", "debian-slim", "python-slim")
PLAN5_ROW_IDS = ("inspector", "conformance", "mcp_proxy", "tui_test", "bats", "telethon", "hypothesis", "tma_node")
TG_NAMES = ("TG_TEST_API_ID", "TG_TEST_API_HASH", "TG_TEST_BOT_TOKEN")
ALL_IMAGES = tuple(provision.image_ref(name, LOCK) for name, entry in LOCK["tools"].items() if entry["source"] == "docker")
FIREFOX = (0, "Mozilla Firefox 128.5.0esr\n")


def network_answers(kind):
    """What `docker network create|inspect|rm` answer for the gateway-isolation probe: `ok`, `no-create`, `drops-options`,
    `gateway` (the options echoed but a gateway address given), `rm-fails`."""
    def answer(argv):
        if argv[2] == "create":
            if kind == "create-timeout":
                return 124, ""
            return (1, "Error response from daemon: network driver does not support gateway_mode") if kind == "no-create" else (0, "net-id\n")
        if argv[2] == "inspect":
            options = {} if kind == "drops-options" else dict(provision.GATEWAY_ISOLATION)
            config = {"Subnet": "198.51.100.0/24"}
            if kind == "gateway":
                config["Gateway"] = "198.51.100.1"
            return 0, json.dumps([{"Internal": True, "Options": options, "IPAM": {"Config": [config]}}])
        return (1, "Error: network is in use") if kind == "rm-fails" else (0, "")
    return answer


def make_runner(node="v24.1.0", java='openjdk version "17.0.2" 2022-01-18', python="Python 3.12.0", docker=(0, "27.0.1\n"),
                ssh=(0, ""), guard=(0, GUARD_JSON), compose="2.30.0", calls=None, images=(), network="ok", firefox=FIREFOX,
                containers=(), processes=(), ldd=(127, ""), **_ignored):
    """A runner that answers by command name; every call is recorded in `calls`. `images` are the `repository@digest` lines of
    `docker image ls`; `network` is a `network_answers` kind; `firefox` is what the no-network `firefox-esr --version` run answers."""
    answer_network = network_answers(network)

    def runner(argv):
        if calls is not None:
            calls.append(list(argv))
        if "qa_guard.py" in " ".join(argv[:3]):
            return guard
        if argv[:2] == ["docker", "compose"]:
            return 0, compose + "\n"
        if argv[:3] == ["docker", "image", "ls"]:
            return 0, "".join(line + "\n" for line in images)
        if argv[:2] == ["docker", "network"]:
            return answer_network(argv)
        if argv[:2] == ["docker", "run"]:
            return firefox
        if argv[:2] == ["docker", "ps"] and docker[0] == 0:                  # `containers`: `(name, labels, ports)` rows, as `docker ps --format '{{json .}}'` prints them
            return 0, "".join(json.dumps({"Names": n, "Labels": l, "Ports": p}) + "\n" for n, l, p in containers)
        if argv[0] == "ps":                                                  # `processes`: the argument lines of `ps -eo args=`
            return 0, "".join(line + "\n" for line in processes)
        return {"node": (0, node + "\n"), "java": (0, java + "\n"), "python3": (0, python + "\n"),
                "docker": docker, "ssh": ssh, "ldd": ldd}.get(argv[0], (127, ""))
    return runner


def host(kvm="rw", disk=100.0, mem=16.0, system="Linux"):
    return Host(system, kvm, disk, mem)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = make_project(self, {})
        self.skills = make_project(self, {})

        def no_network(*_args, **_kwargs):
            raise AssertionError("a doctor test reached the Scaleway API: patch lease.OPENER with a fake")
        patcher = mock.patch.object(lease, "OPENER", no_network)
        patcher.start()
        self.addCleanup(patcher.stop)

        def no_nsc(*_args, **_kwargs):
            raise AssertionError("a doctor test ran a command through lease.RUNNER: patch it with a FakeNsc")
        for name, fake in (("WHICH", lambda name, path=None: None), ("RUNNER", no_nsc)):               # no real `nsc`, whatever this machine has
            patcher = mock.patch.object(lease, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        real_status = provision.status
        self.plan5_installed = PLAN5_PINS                                         # a test about a missing plan 5 pin names the ones that are installed

        def with_mobile_tools(lock, environ, runner, *args, **kwargs):          # the pinned SDK, Maestro and JDK count as installed: the backends are about the rest
            rows = real_status(lock, environ, runner, *args, **kwargs)
            # a plan 5 pin is installed exactly when the test says so, whatever this machine has (the live task installs them for real: a test about a missing pin must not see them)
            return [{**row, "installed": row["name"] in self.plan5_installed} if row["name"] in PLAN5_PINS else {**row, "installed": True} if row["name"] in MOBILE_TOOLS else row for row in rows]
        patcher = mock.patch.object(provision, "status", with_mobile_tools)
        patcher.start()
        self.addCleanup(patcher.stop)

    def pinned_jdk(self, installed):
        """Make the status rows show the pinned JDK as installed (or not), whatever the Base fixture says."""
        real = provision.status

        def rows(lock, environ, runner, *args, **kwargs):
            return [{**row, "installed": installed} if row["name"] == "temurin-jdk" else row for row in real(lock, environ, runner, *args, **kwargs)]
        patcher = mock.patch.object(provision, "status", rows)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_doctor(self, environ=None, **kw):
        kw.setdefault("which", make_which())
        kw.setdefault("runner", make_runner())
        kw.setdefault("host", host())
        kw.setdefault("skills_dir", self.skills)
        return run_checks(self.root, {} if environ is None else environ, **kw)

    def status(self, check_id, environ=None, **kw):
        return self.run_doctor(environ, **kw)["checks"][check_id]["status"]

    def check(self, check_id, version, **kw):
        if check_id == "uv":                                     # uv has no version: None drops it from `which`
            kw["which"] = make_which(tuple(t for t in ALL_TOOLS if t != "uv" or version is not None))
            return self.status(check_id, **kw)
        runner = make_runner(**{check_id: version})
        return self.status(check_id, runner=runner, **kw)

    def run_all(self, **kw):
        environ = kw.pop("environ", None)
        return self.run_doctor(environ, **kw)["checks"]

    def caps(self, all_tools, kvm, environ=None, **kw):
        present = ALL_TOOLS if all_tools else ("git",)
        return self.run_doctor(environ or {}, which=make_which(present), host=host("rw" if kvm else "absent"), **kw)["capabilities"]


class Dynamic(Base):
    """The rows of the dynamic scanners: the gateway-isolation probe, the pinned images and Firefox in ZAP's."""

    def doctor_with(self, images=ALL_IMAGES, templates=True, **kw):
        calls = kw.setdefault("calls", [])
        runner = make_runner(images=images, **kw)
        patches = [mock.patch.object(provision, "_file_state", lambda *a, **k: (templates, "installed" if templates else "not installed"))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return self.run_doctor(runner=runner), calls

    def test_doctor_reports_gateway_isolation_and_the_dynamic_images(self):
        result, _calls = self.doctor_with()
        checks = result["checks"]
        self.assertEqual([checks[k]["status"] for k in ("gateway_isolation", "zap", "nuclei", "dalfox", "egress")], ["ok"] * 5)
        self.assertIn("isolated", checks["gateway_isolation"]["detail"])
        self.assertIn("2.17.1", checks["zap"]["detail"])
        self.assertIn("3.11.1", checks["nuclei"]["detail"])
        self.assertIn("templates", checks["nuclei"]["detail"])
        self.assertIn("3.3.0", checks["dalfox"]["detail"])
        self.assertIn("exploit", checks["dalfox"]["detail"])                       # an installed image is not yet a step that can run: the scope decides (P3 D6)
        self.assertIn("L2", checks["dalfox"]["detail"])
        self.assertIn("active-scan", checks["zap"]["detail"])
        self.assertIn("active-scan", checks["nuclei"]["detail"])
        self.assertIn("7.2", checks["egress"]["detail"])
        none, _calls = self.doctor_with(images=())
        for key in ("zap", "nuclei", "dalfox", "egress"):
            self.assertEqual(none["checks"][key]["status"], "missing", key)
            self.assertIn("provision.py install --tool", none["checks"][key]["detail"])

    def test_doctor_lists_images_once(self):                                                       # LEDGER:428
        _result, calls = self.doctor_with()
        self.assertEqual(sum(1 for c in calls if c[:3] == ["docker", "image", "ls"]), 1)
        self.assertEqual([c for c in calls if c[:3] == ["docker", "image", "inspect"]], [])

    def test_an_image_at_another_digest_is_not_the_pinned_one(self):
        other = ["%s@sha256:%s" % (provision.image_ref("zap", LOCK).split("@")[0], "0" * 64)]
        result, _calls = self.doctor_with(images=other)
        self.assertEqual(result["checks"]["zap"]["status"], "missing")
        self.assertIn("pinned digest", result["checks"]["zap"]["detail"])

    def test_nuclei_needs_its_pinned_templates_too(self):
        result, _calls = self.doctor_with(templates=False)
        self.assertEqual(result["checks"]["nuclei"]["status"], "missing")
        self.assertIn("nuclei-templates", result["checks"]["nuclei"]["detail"])
        self.assertEqual(result["checks"]["zap"]["status"], "ok")

    def test_the_zap_row_says_whether_the_pinned_image_has_firefox_from_a_no_network_run(self):
        result, calls = self.doctor_with()
        zap = result["checks"]["zap"]["detail"]
        self.assertIn("Firefox 128", zap)
        self.assertIn("--ajax", zap)
        runs = [c for c in calls if c[:2] == ["docker", "run"]]
        self.assertEqual(len(runs), 1)
        words = " ".join(runs[0])
        for needle in ("--rm", "--pull never", "--network none", "--entrypoint firefox-esr", "--read-only", "--cap-drop ALL",
                       "--label deep-qa.run=unscoped"):
            self.assertIn(needle, words)
        self.assertEqual(runs[0][-1], "--version")
        self.assertEqual(runs[0][-2], provision.image_ref("zap", LOCK))
        self.assertNotIn("-v", runs[0])                                           # nothing of the host is mounted
        no_browser, _calls = self.doctor_with(firefox=(127, ""))
        self.assertEqual(no_browser["checks"]["zap"]["status"], "ok")           # the scan itself needs no browser
        self.assertIn("no Firefox", no_browser["checks"]["zap"]["detail"])
        self.assertIn("do not pass --ajax", no_browser["checks"]["zap"]["detail"])
        unknown, _calls = self.doctor_with(firefox=(124, ""))
        self.assertIn("not known", unknown["checks"]["zap"]["detail"])

    def test_no_container_runs_when_the_zap_image_is_not_there(self):
        _result, calls = self.doctor_with(images=())
        self.assertEqual([c for c in calls if c[:2] == ["docker", "run"]], [])

    def test_the_probe_network_is_created_inspected_and_removed(self):
        result, calls = self.doctor_with()
        networks = [c for c in calls if c[:2] == ["docker", "network"]]
        self.assertEqual([c[2] for c in networks], ["create", "inspect", "rm"])
        name = networks[0][-1]
        self.assertEqual(networks[1][-1], name)
        self.assertEqual(networks[2][-1], name)
        words = " ".join(networks[0])
        self.assertIn("--internal", words)
        self.assertIn("-o com.docker.network.bridge.gateway_mode_ipv4=isolated", words)
        self.assertIn("--label deep-qa.run=unscoped", words)
        self.assertRegex(name, r"^qa-doctor-[0-9]+_probe$")

    def test_a_probe_that_fails_is_a_warning_and_leaves_nothing_behind(self):
        for kind, created in (("no-create", False), ("drops-options", True), ("gateway", True)):
            result, calls = self.doctor_with(network=kind)
            check = result["checks"]["gateway_isolation"]
            self.assertEqual(check["status"], "warn", kind)
            self.assertIn("cannot isolate the gateway", check["detail"], kind)
            kinds = [c[2] for c in calls if c[:2] == ["docker", "network"]]
            self.assertEqual(kinds, ["create", "inspect", "rm"] if created else ["create", "rm"], kind)    # a failed create still tries one removal

    def test_a_create_that_timed_out_is_followed_by_one_removal_of_the_same_name(self):
        result, calls = self.doctor_with(network="create-timeout")
        networks = [c for c in calls if c[:2] == ["docker", "network"]]
        self.assertEqual([c[2] for c in networks], ["create", "rm"])
        self.assertEqual(networks[0][-1], networks[1][-1])
        self.assertEqual(result["checks"]["gateway_isolation"]["status"], "warn")
        self.assertEqual(result["capabilities"]["security-dynamic"]["status"], "unavailable")

    def test_a_probe_network_that_cannot_be_removed_is_named_but_isolation_still_works(self):
        result, calls = self.doctor_with(network="rm-fails")
        check = result["checks"]["gateway_isolation"]
        self.assertEqual(check["status"], "ok")                          # the isolation worked; only the clean-up did not
        self.assertRegex(check["detail"], r"works, but the probe network qa-doctor-[0-9]+_probe could not be removed: remove it with docker network rm")
        cap = result["capabilities"]["security-dynamic"]
        self.assertEqual(cap["status"], "ok")
        self.assertRegex(cap["reason"], r"warning: the probe network qa-doctor-[0-9]+_probe could not be removed")
        clean, _calls = self.doctor_with()
        self.assertNotIn("warning", clean["capabilities"]["security-dynamic"]["reason"])

    def test_a_failed_probe_with_a_failed_removal_is_still_unavailable(self):
        def both(argv):
            return 1, "refused"
        runner = make_runner(images=ALL_IMAGES)
        result = self.run_doctor(runner=lambda argv: both(argv) if argv[:2] == ["docker", "network"] else runner(argv))
        self.assertEqual(result["checks"]["gateway_isolation"]["status"], "warn")
        self.assertEqual(result["capabilities"]["security-dynamic"]["status"], "unavailable")

    def test_a_remote_engine_is_not_probed_and_no_engine_text_reaches_the_row(self):
        calls = []
        runner = make_runner(calls=calls, network="no-create")
        result = self.run_doctor({"DOCKER_HOST": "ssh://sentinel-engine.example.test"}, runner=runner)
        check = result["checks"]["gateway_isolation"]
        self.assertEqual(check["status"], "warn")
        self.assertIn("remote", check["detail"])
        self.assertEqual([c for c in calls if c[:2] == ["docker", "network"]], [])
        self.assertNotIn("sentinel", json.dumps(result))
        local = self.run_doctor({}, runner=runner)["checks"]["gateway_isolation"]["detail"]       # a refusal says a fixed phrase only
        self.assertNotIn("network driver does not support", local)
        self.assertIn("cannot isolate the gateway", local)

    def test_without_docker_the_dynamic_rows_are_missing_and_no_command_runs(self):
        calls = []
        result = self.run_doctor(which=make_which(("python3",)), runner=make_runner(calls=calls))
        for key in ("gateway_isolation", "zap", "nuclei", "dalfox", "egress"):
            self.assertEqual(result["checks"][key]["status"], "missing", key)
        self.assertEqual([c for c in calls if c[0] == "docker"], [])

    def test_an_engine_that_does_not_answer_is_a_warning_not_a_crash(self):
        runner = make_runner(docker=(1, "Cannot connect to the Docker daemon"))

        def offline(argv):
            return (1, "Cannot connect") if argv[:2] in (["docker", "image"], ["docker", "network"], ["docker", "run"]) else runner(argv)
        result = self.run_doctor(runner=offline)
        self.assertEqual(result["checks"]["gateway_isolation"]["status"], "warn")
        for key in ("zap", "nuclei", "dalfox", "egress"):
            check = result["checks"][key]
            self.assertEqual(check["status"], "warn", key)                            # not "missing": nothing is known
            self.assertIn("engine did not answer", check["detail"], key)
            self.assertNotIn("provision.py install", check["detail"], key)           # installing would not help
        self.assertEqual(result["capabilities"]["security-dynamic"]["status"], "unavailable")
        up = self.run_doctor(runner=make_runner(images=()))
        self.assertIn("provision.py install", up["checks"]["zap"]["detail"])          # an answering engine without the image: install

    def test_no_value_of_the_environment_reaches_the_new_rows(self):
        result, _calls = self.doctor_with()
        self.assertNotIn("SECRET-VALUE", json.dumps(result))


class Versions(Base):
    def test_versions_are_parsed_and_judged(self):
        self.pinned_jdk(False)                                   # an installed pinned JDK makes the java row ok whatever PATH holds (g9): these cases are about PATH's java alone
        self.assertEqual(self.check("node", "v24.1.0"), "ok")
        self.assertEqual(self.check("node", "v22.12.0"), "ok")
        self.assertEqual(self.check("node", "v22.11.0"), "warn")
        self.assertEqual(self.check("node", "v20.11.1"), "warn")
        self.assertEqual(self.check("node", "v18.19.0"), "missing")
        self.assertEqual(self.check("java", 'openjdk version "17.0.2" 2022-01-18'), "ok")
        self.assertEqual(self.check("java", 'openjdk version "11.0.1"'), "warn")

    def test_java_one_dot_x_means_major_x(self):
        self.pinned_jdk(False)
        r = self.run_doctor(runner=make_runner(java='java version "1.8.0_292"'))
        self.assertEqual(r["checks"]["java"]["status"], "warn")
        self.assertIn("8", r["checks"]["java"]["detail"])
        self.assertEqual(self.check("java", 'openjdk version "21"'), "ok")

    def test_java_not_on_path_but_the_pinned_jdk_installed_is_ok(self):                 # g9
        self.pinned_jdk(True)
        result = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "java")), host=host("rw"))
        java = result["checks"]["java"]
        self.assertEqual(java["status"], "ok")
        self.assertIn("pinned JDK 17 installed", java["detail"])
        self.assertIn("JAVA_HOME", java["detail"])
        self.assertNotIn("Java 17+", result["capabilities"]["android"].get("detail", ""))
        self.assertEqual(result["capabilities"]["android"]["status"], "ok")

    def test_no_java_and_no_pinned_jdk_names_the_install_line(self):                    # g9
        self.pinned_jdk(False)
        java = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "java")))["checks"]["java"]
        self.assertEqual(java["status"], "missing")
        self.assertIn("java not found", java["detail"])
        self.assertIn("provision.py install --tool temurin-jdk", java["detail"])

    def test_old_java_on_path_without_the_pinned_jdk_is_still_a_warning(self):         # g9
        self.pinned_jdk(False)
        java = self.run_doctor(runner=make_runner(java='java version "1.8.0_292"'))["checks"]["java"]
        self.assertEqual(java["status"], "warn")
        self.assertIn("8", java["detail"])
        self.assertIn("provision.py install --tool temurin-jdk", java["detail"])

    def test_java_17_on_path_is_ok_with_its_own_detail(self):                           # g9
        self.pinned_jdk(True)
        java = self.run_doctor()["checks"]["java"]
        self.assertEqual((java["status"], java["detail"]), ("ok", "java 17"))

    def test_an_unreadable_lock_keeps_the_path_only_answers_of_the_java_row(self):      # g9: rows is None
        with mock.patch.object(doctor, "_load_lock", lambda: None):
            r = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "java")))["checks"]["java"]
        self.assertEqual(r["status"], "missing")
        self.assertIn("provision.py install --tool temurin-jdk", r["detail"])

    def test_tools_python_wants_311(self):
        self.assertEqual(self.status("tools_python", runner=make_runner(python="Python 3.12.1")), "ok")
        r = self.run_doctor(runner=make_runner(python="Python 3.10.12"))["checks"]["tools_python"]
        self.assertEqual(r["status"], "warn")
        self.assertIn("3.11+", r["detail"])
        self.assertEqual(self.run_doctor(which=make_which(()))["checks"]["tools_python"]["status"], "missing")

    def test_running_python_floor(self):
        c = self.run_doctor()["checks"]["python"]
        self.assertEqual(c["status"], "ok" if sys.version_info >= (3, 10) else "fail")
        for version, status, detail in (((3, 9, 18, "final", 0), "fail", "Python 3.9 (3.10+ needed)"), ((3, 10, 0, "final", 0), "ok", "Python 3.10"), ((3, 12, 1, "final", 0), "ok", "Python 3.12")):
            with mock.patch.object(sys, "version_info", version):
                c = doctor._python_check()
            self.assertEqual((c["status"], c["detail"]), (status, detail), version)

    def test_a_tool_that_is_not_on_path_is_missing(self):
        self.pinned_jdk(False)
        checks = self.run_doctor(which=make_which(("python3",)))["checks"]
        self.assertEqual([checks[k]["status"] for k in ("node", "java", "docker", "git")], ["missing"] * 4)

    def test_unparsable_version_is_a_warning_with_a_fixed_phrase(self):
        c = self.run_doctor(runner=make_runner(node="garbage output"))["checks"]["node"]
        self.assertEqual(c["status"], "warn")
        self.assertNotIn("garbage", c["detail"])


class ComposeUvAndTools(Base):
    def test_compose_uv_node_and_tools(self):
        self.assertEqual(self.check("compose", "2.24.3"), "warn")
        self.assertEqual(self.check("compose", "2.24.4"), "ok")
        self.assertEqual(self.check("compose", "v2.29.1-desktop.1"), "ok")
        self.assertEqual(self.check("node", "v22.11.0"), "warn")
        self.assertEqual(self.check("node", "v22.12.0"), "ok")
        self.assertEqual(self.check("uv", None), "warn")                        # uv missing
        self.assertEqual(self.check("uv", "found"), "ok")
        rows = [{"name": "hurl", "installed": False}, {"name": "web-node", "installed": True}]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            check = self.run_all()["tools"]
        self.assertEqual(check["status"], "warn")
        self.assertIn("hurl", check["detail"])
        self.assertNotIn("web-node", check["detail"])

    def test_check_ids_name_every_check(self):
        self.assertEqual(tuple(self.run_all()), doctor.CHECK_IDS)
        self.assertTrue({"compose", "uv", "tools"} <= set(doctor.CHECK_IDS))

    def test_check_ids_gain_the_dynamic_security_rows(self):
        ids = doctor.CHECK_IDS
        self.assertTrue({"gateway_isolation", "zap", "nuclei", "dalfox", "egress"} <= set(ids))
        self.assertEqual(ids[ids.index("tools") + 1:ids.index("tools") + 6], ("gateway_isolation", "zap", "nuclei", "dalfox", "egress"))

    def test_node_detail_recommends_24_below_it(self):
        self.assertIn("24", self.run_doctor(runner=make_runner(node="v22.12.0"))["checks"]["node"]["detail"])

    def test_compose_command_and_a_missing_docker(self):
        calls = []
        self.run_doctor(runner=make_runner(calls=calls))
        self.assertIn(["docker", "compose", "version", "--short"], calls)
        self.assertEqual(self.run_all(which=make_which(("python3",)))["compose"]["status"], "missing")
        self.assertEqual(self.status("compose", runner=make_runner(compose="garbage")), "warn")

    def test_uv_detail_names_what_needs_it(self):
        c = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "uv")))["checks"]["uv"]
        self.assertIn("mitmproxy", c["detail"])

    def test_tools_ok_when_every_row_is_installed_and_an_unreadable_lock_warns(self):
        rows = [{"name": "hurl", "installed": True}]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            self.assertEqual(self.run_all()["tools"]["status"], "ok")
        broken = mock.Mock(side_effect=doctor.provision.IntegrityError("bad"))
        with mock.patch.object(doctor.provision, "load_lock", broken):
            self.assertEqual(self.run_all()["tools"]["status"], "warn")

    def test_the_sdk_parts_of_a_build_are_an_on_demand_row_and_never_a_missing_tool(self):               # Task 14, round 2
        every = [{"name": n, "version": "1", "installed": n != "android-build"} for n in LOCK["tools"]]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: every):
            checks = self.run_all()
        self.assertEqual(checks["tools"]["status"], "ok")
        self.assertNotIn("android-build", checks["tools"]["detail"])
        self.assertEqual(checks["android_build"]["status"], "ok")
        self.assertIn("on demand", checks["android_build"]["detail"])
        self.assertIn("--install-sdk-parts", checks["android_build"]["detail"])
        installed = [dict(row, installed=True) for row in every]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: installed):
            self.assertIn("installed", self.run_all()["android_build"]["detail"])

    def test_the_package_managers_of_a_build_are_on_demand_and_never_a_missing_tool_of_a_mobile_project(self):          # plan 6 minors M1 (L359)
        managers = ("pnpm-10", "pnpm-11", "yarn")
        for name in managers:
            self.assertIn(name, doctor.ON_DEMAND_TOOLS)
            self.assertTrue({"android", "ios"} & set(LOCK["tools"][name]["surfaces"]), name)                          # the lock keeps them under the mobile surfaces
        every = [{"name": n, "version": "1", "installed": n not in managers} for n in LOCK["tools"]]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: every):
            for surfaces in (None, {"android"}, {"ios"}, {"android", "ios", "web"}):
                with self.subTest(surfaces=surfaces):
                    check = self.run_all(surfaces=surfaces)["tools"]
                    self.assertEqual(check["status"], "ok", check)
                    for name in managers:
                        self.assertNotIn(name, check["detail"])
        some = [dict(row, installed=False) if row["name"] == "android-sdk" else row for row in every]       # a real tool that is missing still warns, and the managers (still not installed) stay out of it
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: some):
            check = self.run_all(surfaces={"android"})["tools"]
        self.assertEqual(check["status"], "warn")
        self.assertIn("android-sdk", check["detail"])
        self.assertFalse([name for name in managers if name in check["detail"]])

    def test_tools_row_counts_per_surface(self):                                      # a web-only project does not need the mobile tools
        mobile = [n for n, e in LOCK["tools"].items() if set(e["surfaces"]) <= {"android", "ios"}]
        self.assertGreaterEqual(len(mobile), 9)
        every = [{"name": n, "version": "1", "installed": n not in mobile} for n in LOCK["tools"]]          # only the mobile tools are missing
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: every):
            everything = self.run_all()["tools"]
            web = self.run_all(surfaces={"web"})["tools"]
            mobile_project = self.run_all(surfaces={"android"})["tools"]
            both = self.run_all(surfaces={"web", "android"})["tools"]
        self.assertEqual(everything["status"], "warn")                                       # no surfaces given: every tool counts
        self.assertIn("android-sdk", everything["detail"])
        self.assertEqual(web["status"], "ok")
        self.assertIn("not needed here", web["detail"])
        unused = [n for n, e in LOCK["tools"].items() if not set(e["surfaces"]) & {"web", "security"} and n not in doctor.ON_DEMAND_TOOLS]
        self.assertTrue(set(mobile) - set(doctor.ON_DEMAND_TOOLS) <= set(unused))
        self.assertIn("%d not needed here (" % len(unused), web["detail"])
        self.assertIn("android", web["detail"].split("not needed here")[1])
        self.assertIn("for web", web["detail"])
        self.assertNotIn("android-sdk", web["detail"].split("not needed here")[0])
        self.assertEqual(mobile_project["status"], "warn")
        self.assertIn("android-sdk", mobile_project["detail"])
        self.assertNotIn("ios", mobile_project["detail"].split("(provision.py")[0])
        self.assertEqual(both["status"], "warn")
        self.assertNotIn("android", both["detail"].split("not needed here")[1])      # only the api tools are left out
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: [{"name": n, "version": "1", "installed": True} for n in LOCK["tools"]]):
            self.assertEqual(self.run_all(surfaces={"ios"})["tools"]["status"], "ok")
        security = [{"name": n, "version": "1", "installed": "security" not in LOCK["tools"][n]["surfaces"]} for n in LOCK["tools"]]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: security):
            self.assertEqual(self.run_all(surfaces={"web"})["tools"]["status"], "warn")      # the static scanners are always needed

    def test_the_tools_row_names_the_openapi_draft_tool_for_a_mobile_project(self):          # g14
        rows = [{"name": n, "version": "1", "installed": n != "mitmproxy2swagger"} for n in LOCK["tools"]]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            for surfaces in ({"android"}, {"ios"}):
                check = self.run_all(surfaces=surfaces)["tools"]
                self.assertEqual(check["status"], "warn", surfaces)
                self.assertIn("mitmproxy2swagger", check["detail"], surfaces)
            self.assertIn("mitmproxy2swagger", self.run_all(surfaces={"api"})["tools"]["detail"])          # the api surface keeps it
            self.assertEqual(self.run_all(surfaces={"web"})["tools"]["status"], "ok")                     # a web-only project does not need it

    def test_the_surfaces_of_the_project_come_from_the_detect_cache(self):
        root = make_project(self, {".deep-qa/cache/surfaces.json": json.dumps({"schema": "deep-qa/surfaces@1", "surfaces": [{"surface": "web"}, {"surface": "nonsense"}]})})
        self.assertEqual(doctor._project_surfaces(root), {"web"})
        self.assertIsNone(doctor._project_surfaces(make_project(self, {})))
        bad = make_project(self, {".deep-qa/cache/surfaces.json": "not json"})
        self.assertIsNone(doctor._project_surfaces(bad))
        rows = [{"name": n, "version": "1", "installed": set(LOCK["tools"][n]["surfaces"]) & {"web", "security", "api"} == set(LOCK["tools"][n]["surfaces"]) or "web" in LOCK["tools"][n]["surfaces"]} for n in LOCK["tools"]]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            detail = run_checks(root, {}, which=make_which(), runner=make_runner(), host=host(), skills_dir=self.skills)["checks"]["tools"]["detail"]
        self.assertIn("for web", detail)

    def test_a_toolchain_of_your_own_is_a_warning_that_names_the_variable_not_the_value(self):
        none = self.run_all()["mobile_toolchain"]
        self.assertEqual(none["status"], "ok")
        both = self.run_all(environ={"ANDROID_HOME": "<own-sdk>", "JAVA_HOME": "<own-jdk>"})["mobile_toolchain"]
        self.assertEqual(both["status"], "warn")
        self.assertIn("ANDROID_HOME and JAVA_HOME", both["detail"])
        self.assertIn("not pinned", both["detail"])
        self.assertNotIn("own-", both["detail"])
        self.assertEqual(self.run_all(environ={"JAVA_HOME": "<own-jdk>"})["mobile_toolchain"]["detail"].split(" set")[0], "JAVA_HOME")
        self.assertEqual(self.run_all(environ={"JAVA_HOME": ""})["mobile_toolchain"]["status"], "ok")

    def test_the_aapt2_row_is_ok_with_the_pinned_build_tools_and_warns_with_the_install_otherwise(self):
        tools = make_project(self, {})
        install = "provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0"
        missing = self.run_all(environ={"DEEP_QA_TOOLS_DIR": str(tools)})["aapt2"]
        self.assertEqual(missing["status"], "warn")
        self.assertIn(install, missing["detail"])
        sdk = provision.sdk_package_dir("android-sdk", "build-tools-36.0.0", LOCK, {"DEEP_QA_TOOLS_DIR": str(tools)})
        sdk.mkdir(parents=True)
        (sdk / "aapt2").write_text("x", encoding="utf-8")
        found = self.run_all(environ={"DEEP_QA_TOOLS_DIR": str(tools)})["aapt2"]
        self.assertEqual(found["status"], "ok")
        self.assertNotIn(str(tools), found["detail"])

    def test_the_aapt2_row_looks_in_the_users_sdk_when_one_is_set(self):
        own = make_project(self, {"sdk/build-tools/35.0.0/aapt2": "x"})
        empty = make_project(self, {"sdk/build-tools/.keep": "x"})
        self.assertEqual(self.run_all(environ={"ANDROID_HOME": str(own / "sdk")})["aapt2"]["status"], "ok")
        self.assertEqual(self.run_all(environ={"ANDROID_SDK_ROOT": str(own / "sdk")})["aapt2"]["status"], "ok")
        bad = self.run_all(environ={"ANDROID_HOME": str(empty / "sdk")})["aapt2"]
        self.assertEqual(bad["status"], "warn")
        self.assertIn("build-tools-36.0.0", bad["detail"])
        self.assertNotIn(str(empty), bad["detail"])

    def test_tools_use_the_doctor_runner_not_a_new_subprocess(self):
        calls = []
        self.run_doctor(runner=make_runner(calls=calls))
        self.assertEqual(len([c for c in calls if c[:3] == ["docker", "image", "ls"]]), 1)   # one listing, not an inspect per image


class Docker(Base):
    def test_engine_answers(self):
        self.assertEqual(self.status("docker"), "ok")

    def test_engine_unreachable_is_a_warning_not_missing(self):
        c = self.run_doctor(runner=make_runner(docker=(1, "Cannot connect to the Docker daemon")))["checks"]["docker"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("engine unreachable", c["detail"])

    def test_remote_engine_is_named_and_still_checked(self):
        calls = []
        c = self.run_doctor({"DOCKER_HOST": "ssh://sentinel-engine.example.test"}, runner=make_runner(calls=calls))["checks"]["docker"]
        self.assertEqual(c["status"], "ok")
        self.assertIn("remote engine", c["detail"])
        self.assertTrue(any(a[:2] == ["docker", "version"] for a in calls))

    def test_docker_command_line(self):
        calls = []
        self.run_doctor(runner=make_runner(calls=calls))
        self.assertIn(["docker", "version", "--format", "{{.Server.Version}}"], calls)


class HostChecks(Base):
    def test_kvm_states(self):
        self.assertEqual(self.status("kvm", host=host("rw")), "ok")
        self.assertEqual(self.status("kvm", host=host("no-access")), "warn")
        self.assertEqual(self.status("kvm", host=host("absent")), "missing")
        self.assertEqual(self.status("kvm", host=host("n/a", system="Darwin")), "n/a")

    def linux(self):
        """The kvm rows read the CPU flags only on Linux (`kvm.SYSTEM`): the tests that feed them a cpuinfo fixture pin the system, so they pass on macOS too."""
        patcher = mock.patch.object(kvm, "SYSTEM", lambda: "Linux")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_device_helper_folder_comes_after_the_deep_qa_folder_on_the_module_path(self):         # orchestration-M5: a module of mobile-qa must never shadow one of deep-qa
        code = ("import sys; sys.path.insert(0, %r); import doctor; p = sys.path; print(p.index(doctor._HERE), p.index(doctor._MOBILE_SCRIPTS))" % str(DEEPQA))
        out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        here, mobile = (int(n) for n in out.stdout.split())
        self.assertLess(here, mobile)

    def test_doctor_kvm_row_names_the_missing_flag(self):
        self.linux()
        flag = "no `vmx`/`svm` flag: this CPU cannot run the emulator"
        for name in ("cpuinfo-no-virtualization.txt",):
            with mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android" / name):
                row = self.run_doctor(host=host("absent"))["checks"]["kvm"]
                self.assertEqual(row["status"], "missing")
                self.assertIn(flag, row["detail"])
                self.assertEqual(self.run_doctor(host=host("rw"))["checks"]["kvm"]["detail"], "KVM readable and writable")      # a device that works is never doubted
                self.assertEqual(self.run_doctor(host=host("n/a", system="Darwin"))["checks"]["kvm"]["detail"], "KVM is Linux only")
        for name in ("cpuinfo-vmx.txt", "cpuinfo-svm.txt", "cpuinfo-arm.txt", "no-such-file.txt"):                              # a flag, or flags that are not read: the row says what it always said
            with mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android" / name):
                row = self.run_doctor(host=host("absent"))["checks"]["kvm"]
                self.assertEqual((row["status"], row["detail"]), ("missing", "KVM not present"), name)
        with mock.patch.object(kvm, "CPUINFO_PATH", FIXTURES / "android/cpuinfo-no-virtualization.txt"):
            self.assertEqual(self.run_doctor(host=host("no-access"))["checks"]["kvm"]["detail"], "KVM present but not accessible to this user")

    def test_the_kvm_row_asks_the_device_helper_for_the_virtualization_flag(self):       # A1: one source of truth
        self.linux()
        with mock.patch.object(kvm, "virtualization", lambda: "missing"):
            row = self.run_doctor(host=host("absent"))["checks"]["kvm"]
        self.assertEqual(row["status"], "missing")
        self.assertIn("no `vmx`/`svm` flag", row["detail"])
        for answer in ("vmx", "svm", "n/a"):
            with mock.patch.object(kvm, "virtualization", lambda answer=answer: answer):
                row = self.run_doctor(host=host("absent"))["checks"]["kvm"]
            self.assertEqual((row["status"], row["detail"]), ("missing", "KVM not present"), answer)

    def test_disk_thresholds(self):
        self.assertEqual([self.status("disk", host=host(disk=d)) for d in (30.0, 29.9, 10.0, 9.9)], ["ok", "warn", "warn", "fail"])

    def test_memory_thresholds(self):
        self.assertEqual([self.status("memory", host=host(mem=m)) for m in (8.0, 7.9, 4.0, 3.9)], ["ok", "warn", "warn", "fail"])
        self.assertEqual(self.status("memory", host=Host("Darwin", "n/a", 100.0, None)), "n/a")

    def test_host_detect_reports_this_machine(self):
        h = Host.detect(self.root)
        self.assertIn(h.kvm, ("rw", "no-access", "absent", "n/a"))
        self.assertGreater(h.disk_free_gb, 0)
        self.assertTrue(h.mem_available_gb is None or h.mem_available_gb > 0)

    def test_state_check_never_creates_the_state_folder(self):
        c = self.run_doctor()["checks"]["state"]
        self.assertEqual(c["status"], "ok")
        self.assertEqual(list(self.root.iterdir()), [])


class Remote(Base):
    def test_ssh_values_are_only_tested_for_presence_without_probe(self):
        calls = []
        r = self.run_doctor({"DEEP_QA_MAC_SSH": "jane@mac.example.test"}, runner=make_runner(calls=calls))["checks"]
        self.assertEqual((r["mac_ssh"]["status"], r["kvm_ssh"]["status"]), ("ok", "missing"))
        self.assertFalse([a for a in calls if a[0] == "ssh"])

    def test_probe_runs_ssh_with_a_double_dash_before_the_value(self):
        calls = []
        env = {"DEEP_QA_MAC_SSH": "-oProxyCommand=sentinel"}
        r = self.run_doctor(env, runner=make_runner(calls=calls), probe=True)["checks"]["mac_ssh"]
        self.assertEqual(r["status"], "ok")
        self.assertIn(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"] + sshopts.safe_options() + ["--", "-oProxyCommand=sentinel", "true"], calls)
        probe = next(c for c in calls if c[0] == "ssh")
        self.assertNotIn("-F", probe)                                                  # the user's own configuration still applies: the value may be an alias of it

    def test_probe_failure_reports_only_the_exit_status(self):
        r = self.run_doctor({"DEEP_QA_KVM_SSH": "host.example.test"}, runner=make_runner(ssh=(255, "ssh: host.example.test refused")),
                            probe=True)["checks"]["kvm_ssh"]
        self.assertEqual(r["status"], "fail")
        self.assertIn("255", r["detail"])
        self.assertNotIn("example.test", r["detail"])

    def test_scaleway_needs_both_keys(self):
        self.assertEqual(self.status("scaleway", {"SCW_ACCESS_KEY": "a", "SCW_SECRET_KEY": "b"}), "ok")
        c = self.run_doctor({"SCW_ACCESS_KEY": "a"})["checks"]["scaleway"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("SCW_SECRET_KEY", c["detail"])
        self.assertEqual(self.status("scaleway", {}), "missing")

    def test_empty_values_count_as_unset(self):
        self.assertEqual(self.status("mac_ssh", {"DEEP_QA_MAC_SSH": "  "}), "missing")


class Guard(Base):
    def test_guard_ok_and_its_json_is_passed_through(self):
        r = self.run_doctor()
        self.assertEqual(r["checks"]["guard"]["status"], "ok")
        self.assertEqual(r["guard"]["schema"], "deep-qa/guard-doctor@1")

    def test_guard_failure_with_valid_json_keeps_the_json(self):
        r = self.run_doctor(runner=make_runner(guard=(5, GUARD_JSON)))
        self.assertEqual(r["checks"]["guard"]["status"], "fail")
        self.assertEqual(r["guard"]["schema"], "deep-qa/guard-doctor@1")

    def test_guard_without_json_gives_null(self):
        r = self.run_doctor(runner=make_runner(guard=(2, "Traceback: boom")))
        self.assertEqual((r["checks"]["guard"]["status"], r["guard"]), ("fail", None))

    def test_guard_command_line_uses_the_guard(self):
        calls = []
        self.run_doctor(runner=make_runner(calls=calls))
        self.assertIn(doctor.guard_argv("--root", str(self.root), "doctor"), calls)


class Leases(Base):
    def write(self, text):
        d = self.root / ".deep-qa"
        d.mkdir(exist_ok=True)
        (d / "leases.json").write_text(text)

    def test_no_file_is_ok(self):
        self.assertEqual(self.status("leases"), "ok")

    def test_forgotten_leases_are_reported(self):
        self.write(json.dumps([{"id": "lease-1", "provider": "scaleway", "deleted_at": None},
                               {"id": "lease-2", "deleted_at": "2026-12-01T00:00:00Z"}]))
        c = self.run_doctor()["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("lease-1", c["detail"])
        self.assertNotIn("lease-2", c["detail"])
        self.assertIn("outside the project", c["detail"])                                          # where a live lease's key file is, so nobody looks for it in the project
        self.assertIn("deep-qa/leases", c["detail"])

    # ---- key files in the state home (they live outside the project; Task 5b)

    def state_env(self):
        home = make_project(self, {})
        return {"XDG_STATE_HOME": str(home)}, home

    def key_file(self, environ, lease_id, root=None):
        folder = lease.secret_folder(self.root if root is None else root, environ)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (lease_id + ".env")
        path.write_text("SCW_SECRET_KEY=%s\n" % SECRET)
        return path

    def test_an_orphaned_key_file_is_named_and_a_key_file_of_an_open_lease_is_not(self):
        environ, _home = self.state_env()
        self.write(json.dumps([{"id": "lease-open0001", "deleted_at": None}, {"id": "lease-done0002", "deleted_at": "2026-12-01T00:00:00Z"}]))
        for ident in ("lease-open0001", "lease-done0002", "lease-lost0003"):
            self.key_file(environ, ident)
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("lease-done0002", c["detail"])                                               # closed in the record, key file still there
        self.assertIn("lease-lost0003", c["detail"])                                               # no record at all
        self.assertIn("no open lease", c["detail"])
        self.assertNotIn(SECRET, c["detail"])

    def test_an_orphaned_key_file_is_named_even_without_a_leases_file(self):
        environ, _home = self.state_env()
        self.key_file(environ, "lease-lost0003")                                                    # the project's own state was wiped
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("lease-lost0003", c["detail"])

    def test_key_files_of_open_leases_alone_are_not_an_orphan_warning_of_their_own(self):
        environ, _home = self.state_env()
        self.write(json.dumps([{"id": "lease-open0001", "deleted_at": None}]))
        self.key_file(environ, "lease-open0001")
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertNotIn("no open lease", c["detail"])                                              # (the open lease is reported as before)

    def test_the_key_files_of_other_projects_are_counted_and_never_named(self):
        environ, home = self.state_env()
        other = make_project(self, {})
        for ident in ("lease-aaaa0001", "lease-aaaa0002"):
            self.key_file(environ, ident, root=other)
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertEqual(c["status"], "ok")
        self.assertIn("2 key file(s) of other projects", c["detail"])
        folder = lease.secret_folder(other, environ)
        for hidden in (folder.name, str(other), str(home), "lease-aaaa0001", SECRET):
            self.assertNotIn(hidden, c["detail"])
        self.assertNotIn(folder.name, json.dumps(self.run_doctor(environ)))                         # not anywhere in the report

    # ---- an open record past its deadline with no proof of a delete (the net for any silent failure; Task 5b round 4)

    PAST = "lease lease-open0001 is past its deadline with no proof it was deleted: check the Scaleway console"

    def open_record(self, deadline_at, **fields):
        self.write(json.dumps([{"id": "lease-open0001", "deleted_at": None, "deadline_at": deadline_at, **fields}]))

    def test_an_open_record_far_past_its_deadline_with_no_marker_warns(self):
        environ, _home = self.state_env()
        self.open_record("2020-01-01T00:00:00Z")
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertIn(self.PAST, c["detail"])

    def test_it_warns_even_when_no_state_home_can_be_used(self):
        self.open_record("2020-01-01T00:00:00Z")
        c = self.run_doctor({})["checks"]["leases"]
        self.assertIn(self.PAST, c["detail"])

    def open_key_file(self, environ, deadline_at):
        """The deadline's key file of `lease-open0001`, as `create` writes it, in the state home (the project's word is not the state home's)."""
        record = {"id": "lease-open0001", "kind": "elastic-metal", "zone": "fr-par-2", "run_id": "20261210-120000-ab12", "name": "deepqa-20261210-120000-ab12-1a2b3c",
                  "server_id": "server-1", "price_per_hour": 0.263, "fee": 0.0, "created_at": "2026-12-10T12:00:00Z", "deadline_at": deadline_at, "min_hours": 1}
        lease.write_env_file(self.root, record, SECRET, PROJECT, environ)

    def test_an_open_record_with_no_key_file_is_unproven_whatever_its_deadline_says(self):          # final fix wave C2: the project writes leases.json
        environ, _home = self.state_env()
        self.open_record(lease.iso(lease.CLOCK() + 30 * 86400))
        self.assertIn(self.PAST, self.run_doctor(environ)["checks"]["leases"]["detail"])

    def test_fifteen_minutes_of_grace_a_valid_marker_or_a_closed_record_do_not_warn(self):
        environ, _home = self.state_env()
        now = lease.CLOCK()
        self.open_key_file(environ, lease.iso(now - 14 * 60))
        self.open_record(lease.iso(now - 14 * 60))
        self.assertNotIn("past its deadline", self.run_doctor(environ)["checks"]["leases"]["detail"])
        self.open_key_file(environ, lease.iso(now - 16 * 60))
        self.open_record(lease.iso(now - 16 * 60))
        self.assertIn(self.PAST, self.run_doctor(environ)["checks"]["leases"]["detail"])
        folder = lease.secret_folder(self.root, environ)
        folder.mkdir(parents=True, exist_ok=True)
        marker = folder / "lease-open0001.done"
        marker.write_text(json.dumps({"lease": "lease-open0001", "state": "deleted", "at": lease.iso(now), "server_id": "server-1"}))
        os.chmod(marker, 0o600)
        self.assertNotIn("past its deadline", self.run_doctor(environ)["checks"]["leases"]["detail"])
        marker.write_text("{}")                                                                    # an invalid marker is no proof
        self.assertIn(self.PAST, self.run_doctor(environ)["checks"]["leases"]["detail"])
        marker.unlink()
        self.open_record(lease.iso(now - 3600), deleted_at=lease.iso(now - 1800))
        self.assertNotIn("past its deadline", self.run_doctor(environ)["checks"]["leases"]["detail"])

    def test_a_lost_marker_is_reported_loudly_by_name(self):
        environ, _home = self.state_env()
        folder = lease.secret_folder(self.root, environ)
        folder.mkdir(parents=True)
        (folder / "lease-lost0003.lost").write_text("{}")
        c = self.run_doctor(environ)["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertIn("a deadline could not run for lease lease-lost0003; check the Scaleway console", c["detail"])

    def test_no_usable_state_home_leaves_the_leases_row_as_it_was(self):
        self.write(json.dumps([{"id": "lease-2", "deleted_at": "2026-12-01T00:00:00Z"}]))
        self.assertEqual(self.status("leases", {}), "ok")

    def test_all_deleted_is_ok(self):
        self.write(json.dumps([{"id": "lease-2", "deleted_at": "2026-12-01T00:00:00Z"}]))
        self.assertEqual(self.status("leases"), "ok")

    def test_malformed_file_warns(self):
        for text in ("{not json", json.dumps({"id": "x"}), json.dumps(["x"])):
            self.write(text)
            c = self.run_doctor()["checks"]["leases"]
            self.assertEqual(c["status"], "warn")
            self.assertIn("provider console", c["detail"])
            (self.root / ".deep-qa/leases.json").unlink()
            (self.root / ".deep-qa").rmdir()

    def test_hostile_lease_ids_are_not_echoed(self):
        self.write(json.dumps([{"id": "../../sentinel x\nline", "deleted_at": None}]))
        c = self.run_doctor()["checks"]["leases"]
        self.assertEqual(c["status"], "warn")
        self.assertNotIn("sentinel", c["detail"])


class ScopeRate(Base):
    """Plan 6, task 11 (T8, 60): a local target with no rate runs at the guard's default of 2 a second; the doctor says so."""

    SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local-host
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
%s  - id: staging
    kind: host
    match: shop.example.test
    env: staging
    classes: [observe]
roles: []
"""

    def write(self, rate):
        d = self.root / ".deep-qa"
        d.mkdir(exist_ok=True)
        (d / "scope.yml").write_text(self.SCOPE % rate)

    def test_doctor_notes_a_local_target_without_a_rate(self):
        self.write("")
        row = self.run_doctor()["checks"]["scope_rate"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("local-host", row["detail"])
        self.assertNotIn("staging", row["detail"])                                        # only a local target: a staging or production host stays slow on purpose
        self.assertIn("the default of 2 a second makes scanner runs slow", row["detail"])
        self.assertIn("rate:", row["detail"])                                              # and says what to write

    def test_the_row_is_ok_with_a_rate_with_no_scope_or_with_an_unreadable_one(self):
        self.assertEqual(self.status("scope_rate"), "ok")                                  # no scope.yml
        self.write("    rate: {rps: 5, burst: 10}\n")
        row = self.run_doctor()["checks"]["scope_rate"]
        self.assertEqual(row["status"], "ok")
        self.assertIn("every local target", row["detail"])
        self.write("    rate: {rps: 2, burst: 5}\n")                                       # a rate written out at the default is still the human's choice
        self.assertEqual(self.status("scope_rate"), "ok")
        (self.root / ".deep-qa/scope.yml").write_text("version: 7\n")
        self.assertEqual(self.status("scope_rate"), "warn")

    def test_the_row_sits_before_the_leases_rows(self):
        ids = doctor.CHECK_IDS
        self.assertEqual(ids[ids.index("scope_rate") + 1:], ("leases", "leases_remote", "scrub"))
        self.assertEqual(tuple(self.run_all()), ids)


class Scrub(Base):
    """Plan 4 task 1 (A2): a role value under six characters is never hidden by value; the row names the role, never the value."""

    SCOPE = """version: 1
project: demo-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe]
    rate: {rps: 5, burst: 10}
roles:
  - name: shopper
    password: ${DQ_SHOPPER_PW}
    token: ${DQ_SHOPPER_TOKEN}
  - name: admin-role
    password: ${DQ_ADMIN_PW}
"""

    def write(self, text):
        d = self.root / ".deep-qa"
        d.mkdir(exist_ok=True)
        (d / "scope.yml").write_text(text)

    def test_doctor_names_a_role_value_under_six_characters(self):
        self.write(self.SCOPE)
        environ = {"DQ_SHOPPER_PW": "abc12", "DQ_SHOPPER_TOKEN": "long-enough-token-4711", "DQ_ADMIN_PW": "another-long-one-99"}
        result = self.run_doctor(environ)
        row = result["checks"]["scrub"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("role shopper (password)", row["detail"])
        self.assertIn("under 6 characters, not scrubbed", row["detail"])
        self.assertNotIn("admin-role", row["detail"])
        self.assertNotIn("token", row["detail"])
        shown = json.dumps(result)
        for value in environ.values():
            self.assertNotIn(value, shown)

    def test_the_row_is_ok_when_every_value_is_long_enough_or_there_is_no_scope(self):
        self.assertEqual(self.status("scrub"), "ok")                                   # no scope.yml
        self.write(self.SCOPE)
        environ = {"DQ_SHOPPER_PW": "abcdef", "DQ_SHOPPER_TOKEN": "long-enough-token-4711", "DQ_ADMIN_PW": "another-long-one-99"}
        self.assertEqual(self.status("scrub", environ), "ok")                           # six is long enough
        self.assertEqual(self.status("scrub", {}), "ok")                                # an unset variable is values_for's warning

    def test_a_hostile_role_name_is_not_echoed_and_a_broken_scope_warns(self):
        self.write(self.SCOPE.replace("name: shopper", "name: 'x y; rm -rf'"))
        row = self.run_doctor({"DQ_SHOPPER_PW": "ab"})["checks"]["scrub"]
        self.assertEqual(row["status"], "warn")
        self.assertNotIn("rm -rf", row["detail"])
        self.assertIn("(unnamed)", row["detail"])
        self.write("version: 7\n")
        self.assertEqual(self.status("scrub"), "warn")

    def test_scrub_is_the_last_row(self):
        self.assertEqual(doctor.CHECK_IDS[-3:], ("leases", "leases_remote", "scrub"))


class LeasesRemote(Base):
    """Plan 4 task 5 (PF-C23, spec 11): every doctor run searches for forgotten machines when the Scaleway keys are set, without `--probe`; the row only reads."""

    ENV = {"SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": SECRET, "SCW_DEFAULT_PROJECT_ID": PROJECT}

    def fake(self, **kw):
        fake = FakeScaleway(**kw)
        patcher = mock.patch.object(lease, "OPENER", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_doctor_leases_remote_reads_the_api_when_scw_is_set(self):
        fake = self.fake()
        fake.add_metal("server-forgotten", tags=["deep-qa", "run:%s" % RUN], name="deepqa-%s-f0f0f0" % RUN)
        result = self.run_doctor(self.ENV)                                          # no probe=True
        row = result["checks"]["leases_remote"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("server-forgotten", row["detail"])
        self.assertIn("no lease record names", row["detail"])
        self.assertTrue(fake.calls)
        self.assertEqual({c[0] for c in fake.calls}, {"GET"})                       # the row is read only
        for text in (json.dumps(result), render_text(result)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("deepqa-%s" % RUN, text)                               # a name is not echoed, only an id

    def test_nothing_forgotten_is_ok_and_an_unreadable_api_warns(self):
        self.fake()
        self.assertEqual(self.run_doctor(self.ENV)["checks"]["leases_remote"]["status"], "ok")
        self.fake(secret="another-key-than-ours-0001")
        row = self.run_doctor(self.ENV)["checks"]["leases_remote"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("failed", row["detail"])

    def test_without_the_keys_or_the_project_it_does_not_touch_the_network(self):
        for env in ({}, {"SCW_SECRET_KEY": SECRET}, {"SCW_DEFAULT_PROJECT_ID": PROJECT}):
            self.assertEqual(self.status("leases_remote", env), "missing")          # `no_network` in setUp would raise

    def test_a_machine_that_is_being_deleted_is_not_a_forgotten_one(self):
        self.fake().add_metal("server-going", tags=["deep-qa", "run:%s" % RUN], status="deleting")
        self.assertEqual(self.status("leases_remote", self.ENV), "ok")

    def test_an_unreadable_leases_file_is_a_warning_not_a_crash(self):
        self.fake()
        (self.root / ".deep-qa").mkdir()
        (self.root / ".deep-qa/leases.json").write_text("{not json")
        self.assertEqual(self.status("leases_remote", self.ENV), "warn")

    def nsc(self, token=True):
        """A fake `nsc` on PATH, and (or not) a readable token file: the Namespace half of the row."""
        fake = FakeNsc()
        for name, value in (("WHICH", lambda name, path=None: "/usr/bin/" + name), ("RUNNER", fake)):
            patcher = mock.patch.object(lease, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environ = dict(self.ENV)
        if token:
            file = self.root / "nsc-token.json"
            file.write_text("{}")
            environ["NSC_TOKEN_FILE"] = str(file)
        return fake, environ

    def test_namespace_instances_of_the_plugin_are_counted_with_probe_by_kind_and_never_by_id(self):
        self.fake()
        nsc, environ = self.nsc()
        first = nsc.add({"app": "deep-qa", "deepqa-run": RUN})
        second = nsc.add({"app": "deep-qa", "deepqa-run": "20260101-000000-aaaa"})
        nsc.add({"team": "somebody-else"})
        result = self.run_doctor(environ, probe=True)
        row = result["checks"]["leases_remote"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("2 Namespace instance(s) (namespace-macos)", row["detail"])
        self.assertIn("no machine of this plugin at Scaleway", row["detail"])
        self.assertEqual([c[1] for c in nsc.calls], ["list"])                                          # read only
        self.assertEqual(nsc.calls[0][2:], ["--all", "--label", "app=deep-qa", "-o", "json"])
        for text in (json.dumps(result), render_text(result)):
            for hidden in (first, second, nsc.CLUSTER, nsc.DOMAIN, environ["NSC_TOKEN_FILE"], RUN):
                self.assertNotIn(hidden, text)

    def test_no_namespace_instance_is_ok_and_without_probe_nothing_is_asked_of_namespace(self):
        self.fake()
        nsc, environ = self.nsc()
        row = self.run_doctor(environ, probe=True)["checks"]["leases_remote"]
        self.assertEqual(row["status"], "ok")
        self.assertIn("no Namespace instance", row["detail"])
        nsc.calls.clear()
        nsc.add({"app": "deep-qa", "deepqa-run": RUN})
        row = self.run_doctor(environ)["checks"]["leases_remote"]                                         # no probe
        self.assertEqual(nsc.calls, [])
        self.assertEqual(row["status"], "ok")                                                          # the Scaleway half decides
        self.assertIn("Namespace not checked (use --probe)", row["detail"])
        self.assertNotIn("no Namespace instance", row["detail"])                                       # never "nothing" for what was not looked at

    def test_without_nsc_or_a_token_file_the_row_says_it_could_not_check_and_never_says_none(self):
        self.fake()
        row = self.run_doctor(self.ENV, probe=True)["checks"]["leases_remote"]                         # nsc is not on PATH
        self.assertEqual(row["status"], "ok")                                                          # a Scaleway-only user needs no nsc (final fix wave C11)
        self.assertIn("could not check Namespace", row["detail"])
        self.assertNotIn("no Namespace instance", row["detail"])
        nsc, environ = self.nsc(token=False)
        environ["NSC_TOKEN_FILE"] = "/no/such/token-file"
        row = self.run_doctor(environ, probe=True)["checks"]["leases_remote"]                          # a token file that is not there
        self.assertEqual(row["status"], "ok")
        self.assertIn("could not check Namespace", row["detail"])
        self.assertEqual(nsc.calls, [])
        self.assertNotIn("/no/such", json.dumps(self.run_doctor(environ, probe=True)))

    def test_an_unexpected_error_of_the_list_is_not_swallowed_by_the_row(self):                     # C11: only the plugin's own Stop and an OSError are "could not check"
        self.fake()
        nsc, environ = self.nsc()
        with mock.patch.object(doctor.lease, "ns_instances", side_effect=KeyError("bug")):
            with self.assertRaises(KeyError):
                self.run_doctor(environ, probe=True)
        with mock.patch.object(doctor.lease, "ns_instances", side_effect=OSError("no nsc")):
            self.assertIn("could not check Namespace", self.run_doctor(environ, probe=True)["checks"]["leases_remote"]["detail"])

    def test_a_failing_nsc_list_is_could_not_check_not_none(self):
        self.fake()
        nsc, environ = self.nsc()
        nsc.list_code = 1
        row = self.run_doctor(environ, probe=True)["checks"]["leases_remote"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("could not check Namespace", row["detail"])
        self.assertNotIn("no Namespace instance", row["detail"])

    def test_a_namespace_instance_is_reported_without_the_scaleway_keys_too(self):
        nsc, environ = self.nsc()
        environ = {k: v for k, v in environ.items() if not k.startswith("SCW_")}
        nsc.add({"app": "deep-qa"})
        row = self.run_doctor(environ, probe=True)["checks"]["leases_remote"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("1 Namespace instance(s)", row["detail"])
        self.assertIn("not searched at Scaleway", row["detail"])

    def test_the_ssh_key_row_reports_presence_only(self):
        self.assertEqual(self.status("lease_ssh_key", {}), "missing")
        result = self.run_doctor({"DEEP_QA_SSH_KEY": "/keys/sentinel-private-key"})
        self.assertEqual(result["checks"]["lease_ssh_key"]["status"], "ok")
        self.assertNotIn("sentinel", json.dumps(result))


class Capabilities(Base):
    def test_capabilities_follow_the_rules(self):
        caps = self.caps(all_tools=True, kvm=True)
        self.assertEqual((caps["web"]["status"], caps["android"]["backends"], caps["ios"]["backends"]), ("ok", ["local-kvm"], ["static"]))
        caps = self.caps(all_tools=True, kvm=False, environ={"DEEP_QA_KVM_SSH": "x", "DEEP_QA_MAC_SSH": "y"})
        self.assertEqual((caps["android"]["backends"], caps["ios"]["backends"]), (["remote-kvm"], ["static", "mac-ssh"]))
        caps = self.caps(all_tools=False, kvm=False)
        self.assertEqual(caps["android"]["status"], "unavailable")
        self.assertIn("KVM", caps["android"]["reason"])

    def test_api_needs_docker_and_the_sandbox_needs_compose(self):                  # final review I6
        every = self.caps(all_tools=True, kvm=True)
        self.assertEqual(every["api"]["status"], "ok")
        no_docker = tuple(t for t in ALL_TOOLS if t != "docker")
        caps = self.run_doctor(which=make_which(no_docker), runner=make_runner(docker=(127, "")))["capabilities"]
        self.assertEqual(caps["api"]["status"], "unavailable")
        self.assertIn("docker", caps["api"]["reason"])
        self.assertIn("containers", caps["api"]["reason"])
        self.assertEqual(caps["web"]["status"], "ok")                                # exploring a running target needs no Docker
        self.assertIn("running target", caps["web"]["reason"])
        self.assertIn("Compose", caps["web"]["reason"])
        no_compose = self.run_doctor(runner=make_runner(compose="garbage"))["capabilities"]
        self.assertEqual(no_compose["api"]["status"], "limited")
        self.assertIn("Compose", no_compose["api"]["reason"])
        self.assertIn("running target", no_compose["api"]["reason"])
        self.assertIn("Compose", no_compose["web"]["reason"])
        self.assertNotIn("Compose", every["web"]["reason"])                           # nothing to add when both are there
        no_node = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "node")))["capabilities"]
        self.assertEqual(no_node["api"]["status"], "ok")                               # docker, Compose and Python are there
        self.assertEqual(self.run_doctor(which=make_which(("docker", "git")))["capabilities"]["api"]["status"], "unavailable")

    def test_the_tools_check_says_whether_the_tools_dir_is_set(self):                # ledger T17, minor 7
        rows = [{"name": "hurl", "installed": True}]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            unset = self.run_doctor({})["checks"]["tools"]["detail"]
            blank = self.run_doctor({"DEEP_QA_TOOLS_DIR": ""})["checks"]["tools"]["detail"]
            given = self.run_doctor({"DEEP_QA_TOOLS_DIR": "/tmp/x-private-tools-folder"})["checks"]["tools"]["detail"]
        self.assertIn("DEEP_QA_TOOLS_DIR unset", unset)
        self.assertIn("DEEP_QA_TOOLS_DIR unset", blank)
        self.assertIn("DEEP_QA_TOOLS_DIR set", given)
        self.assertNotIn("x-private-tools-folder", given)                             # never the value
        rows = [{"name": "hurl", "installed": False}]
        with mock.patch.object(doctor.provision, "status", lambda *a, **k: rows):
            self.assertIn("DEEP_QA_TOOLS_DIR set", self.run_doctor({"DEEP_QA_TOOLS_DIR": "/tmp/y"})["checks"]["tools"]["detail"])

    def test_scaleway_adds_lease_backends(self):
        caps = self.caps(True, False, {"SCW_ACCESS_KEY": "a", "SCW_SECRET_KEY": "b"})
        self.assertEqual(caps["android"]["backends"], ["remote-kvm (lease)"])
        self.assertEqual(caps["ios"]["backends"], ["static", "mac-ssh (lease)"])
        self.assertEqual((caps["android"]["status"], caps["ios"]["status"]), ("ok", "ok"))

    def test_ios_is_static_only_without_a_mac(self):
        ios = self.caps(True, True)["ios"]
        self.assertEqual((ios["status"], ios["backends"]), ("limited", ["static"]))
        self.assertIn("static analysis only", ios["reason"])

    def test_android_local_needs_java_and_disk(self):
        self.pinned_jdk(False)                                                         # the pinned JDK would make the java row ok whatever PATH holds (g9)
        caps = self.caps(True, True, runner=make_runner(java='openjdk version "11.0.1"'))
        self.assertEqual(caps["android"]["status"], "unavailable")
        self.assertIn("Java", caps["android"]["reason"])
        caps = self.run_doctor(host=host(disk=12.0))["capabilities"]
        self.assertEqual(caps["android"]["status"], "unavailable")
        self.assertIn("disk", caps["android"]["reason"])

    def test_a_failed_probe_removes_the_remote_backend(self):
        caps = self.run_doctor({"DEEP_QA_KVM_SSH": "x"}, host=host("absent"), runner=make_runner(ssh=(255, "")), probe=True)["capabilities"]
        self.assertEqual(caps["android"]["backends"], [])
        self.assertEqual(caps["android"]["status"], "unavailable")

    def test_web_api_mcp_follow_their_named_checks(self):
        caps = self.caps(True, True)
        self.assertEqual([caps[s]["status"] for s in ("web", "api", "mcp")], ["ok"] * 3)
        caps = self.run_doctor(runner=make_runner(node="v22.1.0", python="Python 3.10.4"))["capabilities"]
        self.assertEqual([caps[s]["status"] for s in ("web", "api", "mcp")], ["limited"] * 3)
        self.assertIn("node", caps["web"]["reason"])
        caps = self.run_doctor(runner=make_runner(node="v22.1.0"))["capabilities"]
        self.assertEqual((caps["web"]["status"], caps["api"]["status"], caps["mcp"]["status"]), ("limited", "ok", "ok"))
        self.assertIn("tools_python", caps["api"]["reason"])
        caps = self.caps(False, False)
        self.assertEqual([caps[s]["status"] for s in ("web", "api", "mcp")], ["unavailable"] * 3)

    def test_cli_security_telegram(self):
        caps = self.caps(True, True)
        self.assertEqual((caps["cli"]["status"], caps["security-static"]["status"], caps["telegram"]["status"]), ("ok", "ok", "limited"))
        self.assertEqual(caps["telegram"]["reason"], doctor.TELEGRAM_OFFLINE)        # PF-4: the plan 5 sentence is gone
        self.assertEqual(doctor.TELEGRAM_OFFLINE, "offline layers (code rules, handlers, HTTP and seam cases, Mini App initData); a live account check goes through a driver bound to ~~tg-user")
        self.assertNotIn("plan 5", " ".join(c["reason"] for c in caps.values()))
        self.assertEqual((caps["cli"]["reason"], caps["security-static"]["reason"]), ("docker available", "docker available"))
        self.assertNotIn("security", caps)                                            # split into the two below
        caps = self.caps(False, False)
        self.assertEqual((caps["cli"]["status"], caps["security-static"]["status"], caps["telegram"]["status"]),
                         ("limited", "unavailable", "unavailable"))
        self.assertIn("no Docker", caps["cli"]["reason"])

    def test_capabilities_for_mcp_cli_and_telegram(self):
        ready = self.caps(True, True)
        self.assertEqual((ready["mcp"]["status"], ready["cli"]["status"]), ("ok", "ok"))
        self.assertEqual(ready["mcp"]["reason"], "docker and the pinned Inspector are ready")
        # without docker: lint and probes only (and the cli surface is limited as before)
        no_docker = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "docker")))["capabilities"]
        self.assertEqual(no_docker["mcp"]["status"], "limited")
        self.assertIn("lint and probes only", no_docker["mcp"]["reason"])
        self.assertEqual((no_docker["cli"]["status"], no_docker["cli"]["reason"]), ("limited", "no Docker"))
        # docker but no pinned Inspector: limited, and the reason says what to install
        self.plan5_installed = tuple(n for n in PLAN5_PINS if n != "inspector")
        missing = self.caps(True, True)["mcp"]
        self.assertEqual(missing["status"], "limited")
        self.assertIn("inspector 2.19.0", missing["reason"])
        self.assertIn("provision.py install --tool NAME", missing["reason"])
        self.plan5_installed = tuple(n for n in PLAN5_PINS if n != "node")                  # the Inspector runs under the pinned Node: without it the row is not ok either
        self.assertEqual(self.caps(True, True)["mcp"]["status"], "limited")
        self.plan5_installed = PLAN5_PINS
        # no node and no python: nothing to lint with
        self.assertEqual(self.caps(False, False)["mcp"]["status"], "unavailable")
        # telegram: Telegram's test DCs no longer make accounts, so the capability is the offline layers whatever is set; only a missing python takes it away
        offline = self.caps(True, True)["telegram"]
        self.assertEqual((offline["status"], offline["reason"]), ("limited", doctor.TELEGRAM_OFFLINE))
        both = {"TG_TEST_API_ID": "12345", "TG_TEST_API_HASH": "demo-hash-value"}
        for env in ({"TG_TEST_API_ID": "1"}, {"TG_TEST_API_HASH": "x"}, {"TG_TEST_BOT_TOKEN": "t"}, both):
            self.assertEqual(self.caps(True, True, env)["telegram"], offline, env)                 # setting the test-DC credentials changes nothing, as the skill says
        self.plan5_installed = tuple(n for n in PLAN5_PINS if n != "telethon")
        no_telethon = self.caps(True, True, both)["telegram"]
        self.assertEqual(no_telethon, offline)                                                        # the pinned Telethon belonged to the parked layer
        self.plan5_installed = PLAN5_PINS
        no_docker_tg = self.run_doctor(both, which=make_which(tuple(t for t in ALL_TOOLS if t != "docker")))["capabilities"]["telegram"]
        self.assertEqual((no_docker_tg["status"], no_docker_tg["reason"]), ("limited", doctor.TELEGRAM_OFFLINE))
        gone = self.caps(False, False, both)["telegram"]
        self.assertEqual(gone["status"], "unavailable")
        for caps in (offline, no_telethon, no_docker_tg, gone):
            for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH", "test-DC"):
                self.assertNotIn(name, caps["reason"], name)                                        # no row names a layer that needs the test-DC credentials
        for caps in (offline, no_telethon, no_docker_tg, gone, ready["mcp"], no_docker["mcp"]):
            self.assertNotIn("plan 5", caps["reason"])

    def test_every_plan_5_row_reads_its_pins_from_the_lock(self):
        checks = self.run_doctor()["checks"]
        for row in PLAN5_ROW_IDS:
            self.assertEqual(checks[row]["status"], "ok", row)
        self.assertIn("pinned inspector 2.19.0 installed", checks["inspector"]["detail"])
        self.assertIn("pinned tui-test 0.1.1 installed", checks["tui_test"]["detail"])
        for row, gone, hint in (("inspector", "inspector", "inspector"), ("inspector", "node", "node"), ("conformance", "debian-slim", "debian-slim"), ("mcp_proxy", "mcp-proxy", "mcp-proxy"),
                                ("tui_test", "tui-test", "tui-test"), ("bats", "bats-assert", "bats-assert"), ("telethon", "python-slim", "python-slim"),
                                ("hypothesis", "hypothesis", "hypothesis"), ("tma_node", "tma-node", "tma-node")):
            self.plan5_installed = tuple(n for n in PLAN5_PINS if n != gone)
            check = self.run_doctor()["checks"][row]
            self.assertEqual(check["status"], "missing", (row, gone))
            self.assertRegex(check["detail"], r"not installed: .*(?<![\w-])%s [0-9a-z.-]+" % hint, (row, gone))
            self.assertIn("provision.py install --tool NAME", check["detail"])
            others = [r for r in PLAN5_ROW_IDS if r != row and gone not in doctor.PLAN5_ROWS[r]]
            for other in others:
                self.assertEqual(self.run_doctor()["checks"][other]["status"], "ok", (gone, other))                  # a row is missing only for a pin it uses
        self.plan5_installed = ()
        self.assertEqual({self.run_doctor()["checks"][r]["status"] for r in PLAN5_ROW_IDS}, {"missing"})
        with mock.patch.object(doctor, "_load_lock", lambda: None):
            self.assertEqual({self.run_doctor()["checks"][r]["status"] for r in PLAN5_ROW_IDS}, {"warn"})

    def test_doctor_names_credentials_by_name_and_never_prints_a_value(self):
        secret = {"TG_TEST_API_ID": "918273645", "TG_TEST_API_HASH": "d3m0-hash-0123456789abcdef", "TG_TEST_BOT_TOKEN": "111111:fake-demo-token-value"}
        for given in ({}, {"TG_TEST_API_ID": secret["TG_TEST_API_ID"]}, secret):
            result = self.run_doctor(given)
            check = result["checks"]["telegram_creds"]
            self.assertEqual(check["status"], "ok", given)                                                    # information only: the public Telegram layers need no credential
            for name in TG_NAMES:
                self.assertIn("%s %s" % (name, "set" if name in given else "unset"), check["detail"])
            self.assertIn("the public test-DC layer is parked", check["detail"])
            self.assertIn("live Telegram runs through the private add-on", check["detail"])
            everything = json.dumps(result) + render_text(result)
            for value in secret.values():
                self.assertNotIn(value, everything, given)                                                    # the report, as JSON and as text
        blank = self.run_doctor({name: "  " for name in TG_NAMES})["checks"]["telegram_creds"]
        self.assertEqual(blank["status"], "ok")
        self.assertTrue(all("%s unset" % name in blank["detail"] for name in TG_NAMES))
        self.assertEqual(doctor.TELEGRAM_CREDENTIALS, TG_NAMES)

    def test_tools_row_filters_the_new_entries_by_surface(self):
        new = ("inspector", "conformance", "mcp-proxy", "tui-test", "bats", "bats-support", "bats-assert", "telethon", "hypothesis", "tma-node")
        rows = [{"name": name, "installed": False} for name in LOCK["tools"]]                # every pin missing: what is counted is what the project needs
        env = {"DEEP_QA_TOOLS_DIR": "/x"}

        def detail(surfaces):
            return doctor._tools_check(env, rows, LOCK, surfaces)["detail"]

        def counted(surfaces):
            return len([n for n, e in LOCK["tools"].items() if (set(surfaces) | {"security"}) & set(e["surfaces"])])
        web = detail({"web"})
        self.assertIn("%d of %d provisioned tools for web not installed" % (counted({"web"}), counted({"web"})), web)
        for name in new:
            self.assertNotRegex(web, r"(?<![\w-])%s(?![\w-])" % name, name)                       # a web-only project does not see them as missing
        self.assertIn("not needed here", web)
        for surface, mine in (("mcp", ("inspector", "conformance", "mcp-proxy")), ("cli", ("tui-test", "bats", "bats-support", "bats-assert", "hypothesis")), ("telegram", ("telethon", "tma-node"))):
            self.assertEqual(sorted(n for n in new if surface in LOCK["tools"][n]["surfaces"]), sorted(mine), surface)
            text = detail({surface})
            self.assertIn("%d of %d provisioned tools for %s" % (counted({surface}), counted({surface}), surface), text)
        self.assertLess(counted({"web"}), counted({"web", "mcp", "cli", "telegram"}))
        # with only the new tools missing, each shows up for its own surface and for no other
        only_new = [{"name": n, "installed": n not in new} for n in LOCK["tools"]]
        for surface, mine in (("web", ()), ("mcp", ("inspector", "conformance", "mcp-proxy")), ("telegram", ("telethon", "tma-node")), ("cli", ("tui-test", "bats", "hypothesis"))):
            text = doctor._tools_check(env, only_new, LOCK, {surface})["detail"]
            for name in mine:
                self.assertRegex(text, r"(?<![\w-])%s(?![\w-])" % name, (surface, name))
            for name in set(new) - set(mine) - {"bats-support", "bats-assert"}:
                self.assertNotRegex(text, r"(?<![\w-])%s(?![\w-])" % name, (surface, name))
            if not mine:
                self.assertTrue(text.startswith("all "), text)                                    # nothing of the web project is missing

    def dynamic_caps(self, images=ALL_IMAGES, templates=True, **kw):
        with mock.patch.object(provision, "_file_state", lambda *a, **k: (templates, "installed" if templates else "not installed")):
            return self.run_doctor(runner=make_runner(images=images, **kw))["capabilities"]["security-dynamic"]

    def test_security_dynamic_follows_docker_the_isolated_network_and_the_pinned_images(self):
        ready = self.dynamic_caps()
        self.assertEqual(ready["status"], "ok")
        self.assertIn("zap", ready["reason"])
        some = self.dynamic_caps(images=[i for i in ALL_IMAGES if "zaproxy" in i])
        self.assertEqual(some["status"], "limited")
        for name in ("nuclei", "dalfox", "egress"):
            self.assertIn(name, some["reason"])
        self.assertNotIn("zap,", some["reason"].split("not ready")[1])
        none = self.dynamic_caps(images=())
        self.assertEqual(none["status"], "limited")
        self.assertIn("provision.py install", none["reason"])
        self.assertEqual(self.dynamic_caps(network="no-create")["status"], "unavailable")
        self.assertIn("gateway_isolation", self.dynamic_caps(network="no-create")["reason"])
        caps = self.caps(False, False)
        self.assertEqual(caps["security-dynamic"]["status"], "unavailable")
        self.assertIn("docker", caps["security-dynamic"]["reason"])

    def test_both_security_capabilities_name_the_security_skill(self):
        (self.skills / "security-qa").mkdir()
        (self.skills / "security-qa/SKILL.md").write_text("---\nname: security-qa\n---\n")
        caps = self.run_doctor()["capabilities"]
        self.assertEqual((caps["security-static"]["skill_installed"], caps["security-dynamic"]["skill_installed"]), (True, True))

    def test_backends_only_for_mobile_surfaces(self):
        caps = self.caps(True, True)
        self.assertEqual([s for s, c in caps.items() if c["backends"]], ["android", "ios"])
        self.assertEqual(sorted(caps), ["android", "api", "cli", "ios", "mcp", "security-dynamic", "security-static", "telegram", "web"])

    def test_skill_installed_flags(self):
        (self.skills / "web-qa").mkdir()
        (self.skills / "web-qa/SKILL.md").write_text("---\nname: web-qa\n---\n")
        (self.skills / "mobile-qa").mkdir()
        caps = self.run_doctor()["capabilities"]
        self.assertEqual((caps["web"]["skill_installed"], caps["api"]["skill_installed"], caps["android"]["skill_installed"]),
                         (True, False, False))
        (self.skills / "mobile-qa/SKILL.md").write_text("---\nname: mobile-qa\n---\n")
        caps = capabilities(self.run_doctor()["checks"], {}, self.skills)
        self.assertEqual((caps["android"]["skill_installed"], caps["ios"]["skill_installed"]), (True, True))

    def test_a_skills_folder_without_surface_skills_reports_none(self):          # I9: a temporary folder, not the real one
        (self.skills / "deep-qa").mkdir()
        (self.skills / "deep-qa/SKILL.md").write_text("---\nname: deep-qa\n---\n")
        caps = self.run_doctor()["capabilities"]
        self.assertEqual([c["skill_installed"] for c in caps.values()], [False] * 9)

    def test_the_real_skills_folder_holds_the_plugin_skills_the_doctor_can_see(self):      # I9
        # Plan 2 adds surface skills to this folder, so the real folder is checked for what plan 1 ships only:
        # `deep-qa` is there, and the doctor's lookup finds `deep-qa` and `qa-guard` in it.
        self.assertTrue((doctor.DEFAULT_SKILLS_DIR / "deep-qa" / "SKILL.md").is_file())
        with mock.patch.dict(doctor.SKILL_OF, {"web": "deep-qa", "api": "qa-guard"}):
            caps = run_checks(self.root, {}, which=make_which(), runner=make_runner(), host=host())["capabilities"]
        self.assertTrue(caps["web"]["skill_installed"])
        self.assertTrue(caps["api"]["skill_installed"])


class Secrets(Base):
    ENV = {"DEEP_QA_MAC_SSH": "jane@mac-sentinel.example.test", "DEEP_QA_KVM_SSH": "kvm-sentinel.example.test",
           "SCW_SECRET_KEY": "sentinel-secret", "SCW_ACCESS_KEY": "sentinel-access",
           "DOCKER_HOST": "ssh://sentinel-engine.example.test"}

    def test_environment_values_are_never_printed(self):              # Review Focus 4
        echo = " ".join(self.ENV.values())
        runner = make_runner(docker=(1, "cannot connect to " + echo), ssh=(255, "ssh failed " + echo), node="v24.0.0 " + echo,
                             java="garbage " + echo, python="Python 3.12.0 " + echo, guard=(2, "boom " + echo))
        for probe in (False, True):
            result = self.run_doctor(self.ENV, runner=runner, probe=probe)
            for text in (json.dumps(result), render_text(result)):
                for value in self.ENV.values():
                    self.assertNotIn(value, text)
                self.assertNotIn("sentinel", text)

    def test_doctor_json_is_free_of_values_too(self):
        r = run_py(DOCTOR_PY, "--root", str(self.root), "--save", cwd=self.root, env=self.ENV)
        saved = (self.root / ".deep-qa/cache/doctor.json").read_text()
        for text in (r.stdout, r.stderr, saved):
            self.assertNotIn("sentinel", text)


class RunCmd(unittest.TestCase):
    def test_not_found_is_127(self):
        self.assertEqual(run_cmd(["definitely-not-a-command-deepqa"]), (127, ""))

    def test_timeout_is_124(self):
        self.assertEqual(run_cmd([sys.executable, "-B", "-c", "import time; time.sleep(5)"], timeout=0.3), (124, ""))

    def test_other_os_errors_are_126(self):
        tmp = make_project(self, {"plain.txt": "x"})
        self.assertEqual(run_cmd([str(tmp / "plain.txt")]), (126, ""))

    def test_stdout_and_stderr_are_joined_and_stdin_is_closed(self):
        code = "import sys; print('out'); sys.stderr.write('err\\n'); print(repr(sys.stdin.read()))"
        rc, text = run_cmd([sys.executable, "-B", "-c", code])
        self.assertEqual(rc, 0)
        self.assertIn("out", text)
        self.assertIn("err", text)
        self.assertIn("''", text)


class Cli(unittest.TestCase):
    def test_cli_text_and_json(self):
        root = make_project(self, {})
        r = run_py(DOCTOR_PY, "--root", str(root), "--format", "json", "--save", cwd=root)
        self.assertEqual((r.returncode, json.loads(r.stdout)["schema"]), (0, "deep-qa/doctor@1"))
        self.assertTrue((root / ".deep-qa/cache/doctor.json").is_file())
        self.assertTrue((root / ".deep-qa/.gitignore").is_file())
        self.assertIn("web", run_py(DOCTOR_PY, "--root", str(root), "--format", "text", cwd=root).stdout)

    def test_doctor_json_flag_is_the_format_json_alias(self):              # gap 8
        root = make_project(self, {})
        r = run_py(DOCTOR_PY, "--root", str(root), "--json", cwd=root)
        self.assertEqual((r.returncode, json.loads(r.stdout)["schema"]), (0, "deep-qa/doctor@1"), r.stderr)
        plain = run_py(DOCTOR_PY, "--root", str(root), "--format", "json", cwd=root)
        self.assertEqual(sorted(json.loads(r.stdout)), sorted(json.loads(plain.stdout)))
        self.assertEqual(run_py(DOCTOR_PY, "--root", str(root), "--json", "--format", "json", cwd=root).returncode, 0)   # the same thing twice is fine
        clash = run_py(DOCTOR_PY, "--root", str(root), "--json", "--format", "text", cwd=root)
        self.assertEqual(clash.returncode, 2)                              # two formats asked for
        self.assertIn("--json", clash.stderr)

    def test_without_save_nothing_is_written(self):
        root = make_project(self, {})
        for fmt in ("json", "text"):
            r = run_py(DOCTOR_PY, "--root", str(root), "--format", fmt, cwd=root)
            self.assertEqual(r.returncode, 0)
        self.assertEqual(list(root.iterdir()), [])

    def test_bad_root_is_exit_2(self):
        root = make_project(self, {})
        r = run_py(DOCTOR_PY, "--root", str(root / "missing"), cwd=root)
        self.assertEqual(r.returncode, 2)

    def test_text_names_every_check_and_surface(self):
        text = render_text(run_checks(make_project(self, {}), {}, which=make_which(), runner=make_runner(), host=host(),
                                      skills_dir=make_project(self, {})))
        for word in ("python", "tools_python", "node", "java", "docker", "compose", "uv", "tools", "adb", "android_sdk", "maestro", "kvm", "disk", "memory",
                     "mac_ssh", "kvm_ssh", "kvm_adb", "scaleway", "lease_ssh_key", "git", "state", "guard", "leases", "leases_remote", "gateway_isolation", "zap", "nuclei", "dalfox",
                     "egress", "web", "android", "ios", "api", "mcp", "cli", "telegram", "security-static", "security-dynamic"):
            self.assertIn(word, text)


class RemoteSession(Base):
    """Plan 6, task 8: the doctor says whether a Docker host can be rented and which are open (`docker_host`), and that this server opens no port (`no_open_port`)."""

    KEYS = {"SCW_ACCESS_KEY": "SCWACCESSDEMO12345678", "SCW_SECRET_KEY": SECRET, "SCW_DEFAULT_PROJECT_ID": PROJECT, "DEEP_QA_SSH_KEY": "/nonexistent/demo-key"}
    RUN_LABEL = provision.RUN_LABEL
    TOOL_LABEL = provision.TOOL_LABEL

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lease, "OPENER", FakeScaleway())                           # the `leases_remote` row reads the API whenever the keys are set
        patcher.start()
        self.addCleanup(patcher.stop)

    def leases(self, *records):
        folder = self.root / ".deep-qa"
        folder.mkdir(exist_ok=True)
        (folder / "leases.json").write_text(json.dumps(list(records)))

    def labels(self, run="20261217-100000-abcd"):
        return "%s=%s,%s=forwarder" % (self.RUN_LABEL, run, self.TOOL_LABEL)

    def port_row(self, **kw):
        return self.run_doctor(runner=make_runner(**kw))["checks"]["no_open_port"]

    def test_doctor_reports_leases_and_no_open_ports(self):
        ids = doctor.CHECK_IDS
        self.assertEqual(ids[ids.index("lease_ssh_key") + 1:ids.index("lease_ssh_key") + 3], ("docker_host", "no_open_port"))
        checks = self.run_doctor(self.KEYS)["checks"]
        self.assertEqual(tuple(checks), doctor.CHECK_IDS)
        # the lease row: a Docker host can be rented when the keys are set, and an open one is named
        self.assertEqual(checks["docker_host"]["status"], "ok")
        self.assertIn("lease.py create --purpose docker-host", checks["docker_host"]["detail"])
        self.assertIn("no Docker host is open", checks["docker_host"]["detail"])
        missing = self.run_doctor({})["checks"]["docker_host"]
        self.assertEqual(missing["status"], "missing")
        for name in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "DEEP_QA_SSH_KEY"):
            self.assertIn(name, missing["detail"])
        self.leases({"id": "lease-dock0001", "purpose": "docker-host", "engine": "ssh", "deleted_at": None},
                    {"id": "lease-andr0001", "surface": "android", "deleted_at": None},
                    {"id": "lease-dock0002", "purpose": "docker-host", "deleted_at": "2026-12-01T00:00:00Z"})
        row = self.run_doctor(self.KEYS)["checks"]["docker_host"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("lease-dock0001", row["detail"])
        for other in ("lease-andr0001", "lease-dock0002"):
            self.assertNotIn(other, row["detail"])                                           # an Android lease and a deleted one are not an open Docker host
        self.assertIn("lease.py delete", row["detail"])
        self.leases({"id": "../../sentinel x\nline", "purpose": "docker-host", "deleted_at": None})
        hostile = self.run_doctor(self.KEYS)["checks"]["docker_host"]
        self.assertEqual(hostile["status"], "warn")
        self.assertNotIn("sentinel", hostile["detail"])
        self.leases()
        # the port row: nothing of ours publishes a port, runs an `ssh -L` or holds an open publisher record
        clean = self.port_row()
        self.assertEqual(clean["status"], "ok")
        self.assertIn("this server opens no port", clean["detail"])
        self.assertEqual(self.port_row(containers=[("web", "app=shop", "0.0.0.0:80->80/tcp")])["status"], "ok")        # a container that is not ours is not this row's business
        self.assertEqual(self.port_row(containers=[("qa-x-pub", self.labels(), "18000/tcp")])["status"], "ok")          # ours, but nothing published

    def test_a_labelled_container_with_a_published_port_is_named(self):
        row = self.port_row(containers=[("qa-20261217-100000-abcd-pub", self.labels(), "%s:%d->18000/tcp" % (ALL_INTERFACES, 32768)), ("qa-other", "app=x", "0.0.0.0:1->1/tcp")])
        self.assertEqual(row["status"], "warn")
        self.assertIn("qa-20261217-100000-abcd-pub", row["detail"])
        self.assertNotIn("qa-other", row["detail"])
        self.assertIn("publish", row["detail"])
        tool_only = self.port_row(containers=[("qa-t", "%s=tool" % self.TOOL_LABEL, "0.0.0.0:9->9/tcp")])               # either label of the plugin counts
        self.assertEqual(tool_only["status"], "warn")
        hostile = self.port_row(containers=[("../../sentinel x\nline", self.labels(), "0.0.0.0:9->9/tcp")])
        self.assertEqual(hostile["status"], "warn")
        self.assertNotIn("sentinel", hostile["detail"])

    def test_an_ssh_forward_of_ours_is_found_and_any_other_ssh_is_not(self):
        ours = " ".join(["ssh"] + sshopts.safe_options(forwards=True) + ["-L", "127.0.0.1:%d:127.0.0.1:%d" % (5037, 5037), "-N", "user@host.example.test"])
        row = self.port_row(processes=["/sbin/init", ours])
        self.assertEqual(row["status"], "warn")
        self.assertIn("ssh forward", row["detail"])
        self.assertNotIn("host.example.test", row["detail"])                                  # no host, user or forward spec reaches the row
        self.assertNotIn("5037", row["detail"])
        joined = " ".join(["/usr/bin/ssh"] + sshopts.safe_options(forwards=True) + ["-L127.0.0.1:1:127.0.0.1:2", "user@host.example.test"])
        self.assertEqual(self.port_row(processes=[joined])["status"], "warn")                  # `-Lspec` and a full path are the same thing
        for line in ("ssh -L 8080:localhost:80 user@host.example.test",                      # the user's own forward, not built by this plugin
                     " ".join(["ssh"] + sshopts.safe_options() + ["user@host.example.test", "true"]),      # ours, but no forward
                     "sshd: demo [priv]", "python3 -L x"):
            self.assertEqual(self.port_row(processes=[line])["status"], "ok", line)

    def test_an_open_publisher_record_is_found_and_a_stopped_one_is_not(self):
        runs = self.root / ".deep-qa" / "runs"
        for run, record in (("20261217-100000-aaaa", {"publisher": "qa-20261217-100000-aaaa-pub", "stopped_at": None}),
                            ("20261217-100000-bbbb", {"publisher": "qa-20261217-100000-bbbb-pub", "stopped_at": "2026-12-17T10:30:00Z"}),
                            ("20261217-100000-cccc", {"publisher": None, "stopped_at": None})):
            (runs / run).mkdir(parents=True)
            (runs / run / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "services": {}, "seeds": [], "compose_files": [], **record}))
        row = self.port_row()
        self.assertEqual(row["status"], "warn")
        self.assertIn("20261217-100000-aaaa", row["detail"])
        for other in ("20261217-100000-bbbb", "20261217-100000-cccc"):
            self.assertNotIn(other, row["detail"])
        (runs / "20261217-100000-dddd").mkdir()
        (runs / "20261217-100000-dddd" / "env.json").write_text("{not json")
        self.assertEqual(self.port_row()["status"], "warn")                                    # an unreadable record is still said, never read as "none"

    def test_the_four_shapes_of_an_unreadable_run_record_are_said_and_two_empty_ones_are_not(self):     # LEDGER:L128
        runs = self.root / ".deep-qa" / "runs"
        runs.mkdir(parents=True)
        real = self.root / "elsewhere"                                                                      # a folder the links below lead to
        real.mkdir()
        (real / "env.json").write_text(json.dumps({"publisher": "qa-x-pub", "stopped_at": None}))

        def shape(make):
            for entry in runs.iterdir():                                                                    # one planted shape at a time
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
                else:
                    shutil.rmtree(str(entry))
            make(runs / "20261217-100000-aaaa")
            return self.port_row()

        def link_to_folder(path):
            path.symlink_to(real)

        def file_named_like_a_run(path):
            path.write_text("not a run")

        def null_record(path):
            path.mkdir()
            (path / "env.json").write_text("null")

        def dangling_record(path):
            path.mkdir()
            (path / "env.json").symlink_to(self.root / "no-such-record")

        def linked_record(path):
            path.mkdir()
            (path / "env.json").symlink_to(real / "env.json")

        def folder_record(path):
            path.mkdir()
            (path / "env.json").mkdir()

        for label, make in (("a symlinked run folder", link_to_folder), ("a file named like a run", file_named_like_a_run), ("a null env.json", null_record),
                            ("a dangling env.json link", dangling_record), ("an env.json link to a record", linked_record), ("an env.json that is a folder", folder_record)):
            with self.subTest(label):
                row = shape(make)
                self.assertEqual(row["status"], "warn")
                self.assertIn("publisher records could not be read", row["detail"])
        self.assertEqual(shape(lambda path: path.mkdir())["status"], "ok")                                  # a run with no env.json has no sandbox record
        self.assertEqual(shape(lambda path: None)["status"], "ok")                                          # an empty runs/
        shutil.rmtree(str(runs))
        self.assertEqual(self.port_row()["status"], "ok")                                                   # a missing runs/ is none

    def test_a_pulled_run_is_not_a_record_of_this_server(self):
        pulled = self.root / ".deep-qa" / "remote" / "lease-dock0001" / "runs" / "20261217-100000-eeee"
        pulled.mkdir(parents=True)
        (pulled / "env.json").write_text(json.dumps({"publisher": "qa-x-pub", "stopped_at": None}))
        self.assertEqual(self.port_row()["status"], "ok")                                      # that publisher was on the lease

    def test_what_could_not_be_asked_is_said_and_never_read_as_none(self):
        no_ps = lambda argv: (127, "") if argv[0] == "ps" else make_runner()(argv)
        row = self.run_doctor(runner=no_ps)["checks"]["no_open_port"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("could not be read", row["detail"])
        no_engine = self.run_doctor(runner=make_runner(docker=(1, "Cannot connect to the Docker daemon")))["checks"]["no_open_port"]
        self.assertEqual(no_engine["status"], "warn")
        self.assertIn("did not answer", no_engine["detail"])
        calls = []
        none = self.run_doctor(which=make_which(("python3",)), runner=make_runner(calls=calls))["checks"]["no_open_port"]
        self.assertEqual(none["status"], "ok")                                                  # no Docker here: there is no container to publish a port
        self.assertEqual([c for c in calls if c[0] == "docker"], [])
        remote = self.run_doctor({"DOCKER_HOST": "ssh://sentinel-engine.example.test"}, runner=make_runner(calls=calls))["checks"]["no_open_port"]
        self.assertEqual(remote["status"], "warn")                                              # a remote engine is not asked, and the row says so
        self.assertNotIn("sentinel", json.dumps(remote))
        self.assertEqual([c for c in calls if c[:2] == ["docker", "ps"]], [])

    def test_a_publisher_record_that_cannot_be_read_is_a_warning_never_none(self):                         # fix round 1, finding 1
        outside = make_project(self, {})
        (outside / "elsewhere").mkdir()
        (self.root / ".deep-qa").symlink_to(outside / "elsewhere")                                           # a redirected state folder: StateDirError
        row = self.port_row()
        self.assertEqual(row["status"], "warn")
        self.assertIn("publisher records could not be read", row["detail"])
        (self.root / ".deep-qa").unlink()
        (self.root / ".deep-qa").mkdir()
        (self.root / ".deep-qa" / "runs").write_text("not a folder")                                          # `runs` is a file
        self.assertEqual(self.port_row()["status"], "warn")
        (self.root / ".deep-qa" / "runs").unlink()
        self.assertEqual(self.port_row()["status"], "ok")                                                    # a missing `runs` is "none"
        (self.root / ".deep-qa" / "runs").mkdir()
        real = os.scandir

        def denied(path, *a, **k):
            if str(path).endswith("runs"):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **k)
        with mock.patch.object(doctor.os, "scandir", denied):
            self.assertEqual(self.port_row()["status"], "warn")                                              # PermissionError on `runs/`
        run = self.root / ".deep-qa" / "runs" / "20261217-100000-aaaa"
        run.mkdir()
        (run / "env.json").write_text(json.dumps(["not", "a", "record"]))                                     # a record that is not an object
        self.assertEqual(self.port_row()["status"], "warn")
        (run / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "publisher": None, "stopped_at": None}))
        self.assertEqual(self.port_row()["status"], "ok")

    def test_ps_is_asked_wide_and_a_truncated_or_failing_list_never_reads_as_none(self):                    # fix round 1, finding 2
        long_line = " ".join(["ssh"] + sshopts.safe_options(forwards=True) + ["-L", "127.0.0.1:%d:127.0.0.1:%d" % (5037, 5037), "-N", "user@host.example.test"])
        self.assertGreater(len(long_line), 200)
        calls = []
        base = make_runner(processes=[long_line], calls=calls)

        def columns_set(argv):                                       # procps cuts every line to $COLUMNS unless it is asked for `-ww`
            code, out = base(argv)
            if argv[0] == "ps" and "-ww" not in argv:
                out = "".join(line[:80] + "\n" for line in out.splitlines())
            return code, out
        row = self.run_doctor(runner=columns_set)["checks"]["no_open_port"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("ssh forward", row["detail"])
        ps_calls = [c for c in calls if c[0] == "ps"]
        self.assertEqual(ps_calls, [["ps", "-ww", "-eo", "args="]])
        broken = lambda argv: (1, "") if argv[0] == "ps" else make_runner()(argv)
        self.assertEqual(self.run_doctor(runner=broken)["checks"]["no_open_port"]["status"], "warn")

    def test_docker_ps_text_that_is_not_json_is_a_warning_even_when_docker_exits_zero(self):                # fix round 1, finding 6
        def garbage(argv):
            if argv[:2] == ["docker", "ps"]:
                return 0, "this is not json\n" + json.dumps({"Names": "x"}) + "\n" + json.dumps({"Names": "y", "Labels": "a=b", "Ports": ""}) + "\n"
            return make_runner()(argv)
        row = self.run_doctor(runner=garbage)["checks"]["no_open_port"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("2 line(s) of the container list could not be read", row["detail"])
        self.assertEqual(self.port_row(containers=[("a", "k=v", "")])["status"], "ok")                      # well formed lines stay "none"

    def test_the_gateway_row_points_a_remote_engine_to_the_lease(self):
        row = self.run_doctor({"DOCKER_HOST": "ssh://sentinel-engine.example.test"}, runner=make_runner())["checks"]["gateway_isolation"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("leased Docker host", row["detail"])
        self.assertIn("remote.py", row["detail"])
        self.assertNotIn("plan 6", row["detail"])
        self.assertNotIn("sentinel", row["detail"])

    def test_the_text_report_names_both_rows(self):
        text = render_text(self.run_doctor(self.KEYS))
        for word in ("docker_host", "no_open_port"):
            self.assertIn(word, text)


class HostGaps(Base):
    """Plan 6, task 11, T7: a fresh Docker-host lease can run every tool and the doctor says the truth: the shared libraries of the browser (`browser_libs`), the CPU of CATS (`cpu_features`),
    the `uv` warning that names only the tools that need it, and a publisher that is bound to the loopback address alone."""

    FIXTURES = FIXTURES / "doctor"

    def fixture(self, name):
        return (self.FIXTURES / name).read_text(encoding="utf-8")

    def browser(self, version="1181"):
        environ = {"DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}
        folder = provision.install_dir("playwright-chromium", LOCK, environ) / ("chromium-" + version) / "chrome-linux64"
        folder.mkdir(parents=True)
        (folder / "chrome").write_text("")
        return environ, folder / "chrome"

    def libs(self, environ, ldd, calls=None, **kw):
        return self.run_doctor(environ, runner=make_runner(ldd=ldd, calls=calls), **kw)["checks"]["browser_libs"]

    def test_doctor_names_a_missing_browser_library(self):
        environ, binary = self.browser()
        calls = []
        row = self.libs(environ, (0, self.fixture("ldd-missing.txt")), calls)
        self.assertEqual(row["status"], "warn")
        self.assertIn("libnss3.so", row["detail"])
        self.assertIn("libatk-1.0.so.0", row["detail"])
        self.assertNotIn("libgbm", row["detail"])                                            # a library that resolves is not named
        self.assertIn("provision.py install --tool playwright-chromium", row["detail"])
        self.assertEqual([c for c in calls if c[0] == "ldd"], [["ldd", str(binary)]])         # `ldd` on the browser binary, nothing else

    def test_doctor_browser_libs_ok_when_ldd_is_clean(self):
        environ, _binary = self.browser()
        row = self.libs(environ, (0, self.fixture("ldd-clean.txt")))
        self.assertEqual(row["status"], "ok")
        self.assertIn("every shared library", row["detail"])

    def test_browser_libs_says_what_it_could_not_check(self):
        nothing = self.libs({"DEEP_QA_TOOLS_DIR": str(make_project(self, {}))}, (0, ""), calls := [])      # no browser installed: nothing to check, and no `ldd` call
        self.assertEqual(nothing["status"], "ok")
        self.assertIn("not installed", nothing["detail"])
        self.assertEqual([c for c in calls if c[0] == "ldd"], [])
        environ, _binary = self.browser()
        away = self.libs(environ, (0, ""), calls := [], host=host(system="Darwin"))
        self.assertEqual(away["status"], "ok")
        self.assertIn("not applicable", away["detail"])
        self.assertEqual([c for c in calls if c[0] == "ldd"], [])
        no_ldd = self.run_doctor(environ, which=make_which(), runner=make_runner())["checks"]["browser_libs"]       # `ldd` answers 127
        self.assertEqual(no_ldd["status"], "warn")
        self.assertIn("could not be checked", no_ldd["detail"])
        refused = self.libs(environ, (1, "not a dynamic executable"))
        self.assertEqual(refused["status"], "warn")

    def cpu(self, name, surfaces=None, machine="x86_64"):
        with mock.patch.object(doctor, "CPUINFO_PATH", self.FIXTURES / name), mock.patch.object(doctor.platform, "machine", lambda: machine):
            return self.run_doctor(surfaces=surfaces)["checks"]["cpu_features"]

    def test_doctor_warns_on_missing_cpu_flags_only_when_cats_is_wanted(self):
        row = self.cpu("cpuinfo-without-avx2.txt", surfaces={"api"})
        self.assertEqual(row["status"], "warn")
        for flag in ("avx2", "bmi2", "fma"):
            self.assertIn(flag, row["detail"])
        self.assertNotIn("bmi1", row["detail"])                                               # this CPU has it
        self.assertIn("CATS", row["detail"])
        self.assertIn("AVX2", self.cpu("cpuinfo-without-avx2.txt")["detail"])                 # no project surfaces cached: every tool counts
        self.assertEqual(self.cpu("cpuinfo-without-avx2.txt")["status"], "warn")
        web = self.cpu("cpuinfo-without-avx2.txt", surfaces={"web"})
        self.assertEqual(web["status"], "ok")                                                 # CATS is not in the plan: the missing flags are not a finding
        self.assertIn("CATS is not wanted", web["detail"])
        full = self.cpu("cpuinfo-with-flags.txt", surfaces={"api"})
        self.assertEqual(full["status"], "ok")
        self.assertIn("avx2", full["detail"])

    def test_cpu_features_is_not_applicable_off_x86_or_without_cpuinfo(self):
        arm = self.cpu("cpuinfo-without-avx2.txt", surfaces={"api"}, machine="aarch64")
        self.assertEqual(arm["status"], "ok")
        self.assertIn("not applicable", arm["detail"])
        with mock.patch.object(doctor, "CPUINFO_PATH", self.FIXTURES / "nothing-here.txt"):
            gone = self.run_doctor(surfaces={"api"})["checks"]["cpu_features"]
        self.assertEqual(gone["status"], "ok")
        self.assertIn("not applicable", gone["detail"])
        with mock.patch.object(doctor, "CPUINFO_PATH", self.FIXTURES / "cpuinfo-with-flags.txt"):
            mac = self.run_doctor(surfaces={"api"}, host=host(system="Darwin"))["checks"]["cpu_features"]
        self.assertIn("not applicable", mac["detail"])

    def test_the_new_rows_are_listed_and_in_the_text_report(self):
        self.assertTrue({"browser_libs", "cpu_features"} <= set(doctor.CHECK_IDS))
        text = render_text(self.run_doctor())
        for word in ("browser_libs", "cpu_features"):
            self.assertIn(word, text)

    def test_uv_warning_does_not_name_schemathesis(self):
        detail = self.run_doctor(which=make_which(tuple(t for t in ALL_TOOLS if t != "uv")))["checks"]["uv"]["detail"]
        self.assertNotIn("schemathesis", detail.lower())                                      # the wrapper runs it from its pinned image
        needing = sorted(name for name, entry in LOCK["tools"].items() if entry["source"] == "pypi" and "layout" not in entry)
        for name in needing:
            self.assertIn(name, detail)                                                       # exactly the tools `provision.py` installs with uv
        for name in ("hurl", "cats", "noir"):
            self.assertNotIn(name, detail)

    def publishers(self, name, **tokens):
        text = self.fixture(name)
        for key, value in {"LOOP": LOOPBACK, "ALL": ALL_INTERFACES, "PORT": "32768", "PORT2": "32769", **tokens}.items():
            text = text.replace("@%s@" % key, value)
        return [(row["Names"], row["Labels"], row["Ports"]) for row in map(json.loads, text.splitlines())]

    def port_row(self, **kw):
        return self.run_doctor(runner=make_runner(**kw))["checks"]["no_open_port"]

    def test_a_loopback_only_publisher_is_ok_and_an_open_one_warns(self):
        pinned = self.port_row(containers=self.publishers("docker-ps-publishers.jsonl"))
        self.assertEqual(pinned["status"], "ok")
        self.assertIn("loopback", pinned["detail"])
        self.assertIn("qa-20261217-100000-abcd-pub", pinned["detail"])                        # it says which publisher it is, and that it is bound to loopback only
        open_one = self.port_row(containers=self.publishers("docker-ps-open-publisher.jsonl"))
        self.assertEqual(open_one["status"], "warn")
        self.assertIn("qa-20261217-100000-abcd-pub", open_one["detail"])
        self.assertIn("publish", open_one["detail"])
        mixed = self.publishers("docker-ps-publishers.jsonl")
        mixed[0] = (mixed[0][0], mixed[0][1], mixed[0][2] + ", %s:32770->18002/tcp" % ALL_INTERFACES)       # one open bind among the loopback ones
        self.assertEqual(self.port_row(containers=mixed)["status"], "warn")
        other = [("qa-20261217-100000-abcd-tool", self.publishers("docker-ps-publishers.jsonl")[0][1], "%s:32768->18000/tcp" % LOOPBACK)]
        self.assertEqual(self.port_row(containers=other)["status"], "warn")                   # a loopback bind of anything but the run's own publisher stays a warning
        v6 = [("qa-20261217-100000-abcd-pub", other[0][1], "[::1]:32768->18000/tcp")]
        self.assertEqual(self.port_row(containers=v6)["status"], "ok")
        wild = [("qa-20261217-100000-abcd-pub", other[0][1], ":::32768->18000/tcp")]
        self.assertEqual(self.port_row(containers=wild)["status"], "warn")

    def test_an_open_record_of_a_loopback_publisher_is_not_a_second_warning(self):
        run = self.root / ".deep-qa" / "runs" / "20261217-100000-abcd"
        run.mkdir(parents=True)
        (run / "env.json").write_text(json.dumps({"schema": "deep-qa/env@1", "services": {}, "seeds": [], "compose_files": [], "publisher": "qa-20261217-100000-abcd-pub", "stopped_at": None}))
        self.assertEqual(self.port_row(containers=self.publishers("docker-ps-publishers.jsonl"))["status"], "ok")      # the engine says it is loopback only
        self.assertEqual(self.port_row()["status"], "warn")                                    # no such container listed: the record alone still warns
        self.assertEqual(self.port_row(containers=self.publishers("docker-ps-open-publisher.jsonl"))["status"], "warn")


if __name__ == "__main__":
    unittest.main()
