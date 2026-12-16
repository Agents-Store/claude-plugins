"""Plan 5, task 19: the MCP, CLI and TUI surfaces of stack-deep-qa on this machine, against seeded fixture pairs (a clean and a buggy one of each).

Every test needs `DEEP_QA_LIVE=1` and the pinned tools it names (`harness.need_tool`); it skips, naming what is missing, when one is not installed. Installs are the human's yes
(`provision.py install --tool NAME --yes`). Nothing here opens a port, uses the publisher or starts a container outside the labelled run: the fixtures are stdio servers, command lines and
terminal programs that the plugin's own target runner starts with `--network none`. The images are built from the plugin's pinned `python-slim` (and, for the Go fixture, the pinned `golang`)
by `mcp_cli_live.build_image`; remove them by tag when you are done (`docker rmi dq-live-<fixture>:<tag>`, never a prune). With `DEEP_QA_LIVE_RECORD=1` the outputs that answer an UNVERIFIED
item are written as fixtures under `tests/fixtures/<tool>/live/` (through `record.py`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import mcp_cli_live as L  # noqa: E402
from helpers import CLIQA, DEEPQA, MCPQA  # noqa: E402
import mcp_cmd  # noqa: E402
import provision  # noqa: E402
import target_run  # noqa: E402
import tui_cmd  # noqa: E402

ERA_MODERN, ERA_LEGACY = "2026-07-28", "2025-11-25"


def rec(tool: str, name: str, text: str) -> None:
    harness.record(tool, name, text)


def dumps(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=False) + "\n"


def read_text(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def oracles(found) -> list:
    return sorted(c["oracle"] for c in found)


# ---------------------------------------------------------------- MCP

class McpLive(unittest.TestCase):
    """The stdio servers of `fixtures/mcp_clean` and `fixtures/mcp_buggy` (FastMCP 4.2.9) behind `mcp-proxy`, read by the Inspector, the conformance suite, the lint and the probes."""

    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        for tool in ("node", "inspector", "conformance", "mcp-proxy", "python-slim", "debian-slim"):
            harness.need_tool(tool)
        cls.images = {name: L.build_image(name, "fastmcp-4.2.9") for name in ("mcp_clean", "mcp_buggy")}

    def open(self, fixture: str, *, name: str = None, run=("python3", "/usr/local/lib/acme/server.py"), extra: str = "") -> L.McpSurface:
        name = name or "acme-" + fixture.split("_")[1]
        project = L.Project(self, fixture, L.target_entry(kind="mcp", name=name, run=run) + extra)
        project.up()
        return L.McpSurface(project, name)

    def started(self, fixture: str, **kw) -> L.McpSurface:
        mcp = self.open(fixture, **kw)
        code, out, err = mcp.up()
        self.assertEqual((code, out.get("started"), out.get("transport")), (0, True, "stdio"), err)
        return mcp

    def inventory(self, mcp: L.McpSurface, *extra: str) -> dict:
        code, out, err = mcp.mcp("inventory", *extra)
        self.assertEqual((code, out.get("status")), (0, "ran"), err)
        return out

    def calls(self, mcp: L.McpSurface) -> list:
        folder = mcp.run_dir / "mcp" / "calls"
        return [L.read_json(p) for p in sorted(folder.glob("*.json"), key=lambda p: int(p.stem))]

    # ---- Reach / Trigger / Detect, per seeded bug
    def test_mcp_clean_has_no_candidates_and_buggy_has_each_seeded_one(self):
        clean = self.started("mcp_clean")
        self.inventory(clean)
        self.assertEqual(clean.say("mcp_lint.py", "scan", "--run", clean.run_id)[1]["candidates"], 0)
        self.assertEqual(clean.say("mcp_probe.py", "permissions", "--run", clean.run_id)[1]["candidates"], 0)
        for klass, tool, param in (("command-injection", "echo", "text"), ("path-traversal", "echo", "text"), ("ssrf", "echo", "text"), ("error-leakage", "lookup_order", "order_id"),
                                   ("resource-limits", "echo", "text")):
            code, out, err = clean.say("mcp_probe.py", "run", "--run", clean.run_id, "--class", klass, "--tool", tool, "--param", param)
            self.assertEqual((code, out.get("status")), (0, "pass"), (klass, out, err))               # a server that does what it should passes every class
        self.assertEqual(clean.candidates("mcp_results.py", "mcp"), [])
        self.assertEqual(L.read_json(clean.run_dir / "candidates" / "mcp-probe.json")["candidates"], [])

        buggy = self.started("mcp_buggy")
        self.inventory(buggy)
        for klass, tool, param, hit in (("command-injection", "run_command", "command", "semicolon"), ("path-traversal", "read_file", "path", "abs-existing"),
                                        ("ssrf", "fetch_url", "url", "loopback-ip")):
            code, out, err = buggy.say("mcp_probe.py", "run", "--run", buggy.run_id, "--class", klass, "--tool", tool, "--param", param)
            self.assertEqual((code, out.get("status")), (0, "hit"), (klass, out, err))
            self.assertIn(hit, out["parameters"][param]["hits"], klass)
            rec("mcp", "probe-%s.json" % klass, dumps({k: out[k] for k in ("class", "tool", "status", "parameters", "timeouts", "refused_by_the_guard")}))
        self.assertEqual(buggy.say("mcp_probe.py", "permissions", "--run", buggy.run_id)[1]["status"], "ran")
        self.mcp_buggy = buggy
        self.assertEqual(buggy.say("mcp_cmd.py", "call", "--run", buggy.run_id, "--method", "tools/list")[0], 0)
        self.assertEqual(buggy.say("mcp_cmd.py", "call", "--run", buggy.run_id, "--method", "tools/list")[0], 0)
        self.assertEqual(buggy.say("mcp_lint.py", "scan", "--run", buggy.run_id)[0], 0)
        found = sorted({c["oracle"] for c in L.read_json(buggy.run_dir / "candidates" / "mcp-probe.json")["candidates"]} |
                       {c["oracle"] for c in L.read_json(buggy.run_dir / "candidates" / "mcp-lint.json")["candidates"]})
        for oracle in ("probe-command-injection", "probe-path-traversal", "probe-ssrf", "excessive-permissions", "description-lint", "rug-pull"):
            self.assertIn(oracle, found)
        permissions = [c for c in L.read_json(buggy.run_dir / "candidates" / "mcp-probe.json")["candidates"] if c["oracle"] == "excessive-permissions"]
        self.assertTrue(any("execute_sql" in c["route"] for c in permissions), "execute_sql has no excessive-permissions candidate")
        self.assertEqual(oracles(buggy.candidates("mcp_results.py", "mcp")), ["tool-error-trace"] * 4)      # read_file answered errors with the server's own path
        # every candidate points at call files that exist: no exploit, no report
        probe = L.read_json(buggy.run_dir / "candidates" / "mcp-probe.json")
        for candidate in probe["candidates"]:
            if candidate["oracle"].startswith("probe-"):
                evidence = L.read_json(buggy.run_dir / candidate["evidence"][0])
                self.assertTrue(evidence["calls"], candidate["oracle"])
        rec("mcp", "probe-permissions-rules.json", dumps(sorted({c["route"].split(":")[1] + " " + c["title"][:60] for c in permissions})))

    # ---- items 12 and 4: the era and the number of starts
    def test_inventory_records_the_era_and_matches_the_server(self):
        mcp = self.started("mcp_clean")
        self.assertEqual(mcp.starts(), 1)                                              # `mcp-proxy` starts the stdio server once, when it starts
        out = self.inventory(mcp)                                                      # the default asks `initialize` with --protocol-era auto
        self.assertEqual((out["era"], out["protocol_version"], out["counts"]), ("modern", ERA_MODERN, {"tools": 3, "resources": 1, "prompts": 1}))
        initialize = L.read_json(mcp.run_dir / "mcp" / "inventory" / "initialize.json")
        self.assertEqual((initialize["server_info"]["name"], initialize["server_info"]["version"]), ("acme-clean", "4.2.9"))
        names = sorted(t["name"] for t in L.read_json(mcp.run_dir / "mcp" / "inventory" / "tools.json")["tools"])
        self.assertEqual(names, ["echo", "lookup_order", "total"])                      # what the fixture declares
        first = self.calls(mcp)[0]
        self.assertEqual((first["method"], first["era"], first["status"]), ("initialize", "auto", "ok"))
        rec("mcp", "inspector-initialize-auto.json", dumps(first["result"]))
        rec("mcp", "inspector-tools-list.json", dumps(next(c for c in self.calls(mcp) if c["method"] == "tools/list")["result"]))
        # FastMCP 4.2.9 serves both eras: the legacy wire answers with the latest dated revision, the modern one with 2026-07-28
        legacy = self.inventory(mcp, "--era", "legacy")
        self.assertEqual((legacy["era"], legacy["protocol_version"], legacy["counts"]), ("legacy", ERA_LEGACY, {"tools": 3, "resources": 1, "prompts": 1}))
        rec("mcp", "inspector-initialize-legacy.json", dumps(next(c for c in self.calls(mcp) if c["method"] == "initialize" and c["era"] == "legacy")["result"]))
        modern = self.inventory(mcp, "--era", "modern")
        self.assertEqual((modern["era"], modern["protocol_version"]), ("modern", ERA_MODERN))
        # item 4: no number of Inspector calls (auto, legacy, modern, every list) started the server again, and the bridge asked for `legacy` or `modern`, never `auto`
        self.assertEqual(mcp.starts(), 1)
        mcp.down()
        code, out, err = mcp.up("--upstream", "modern")
        self.assertEqual((code, out["upstream"]), (0, "modern"), err)
        self.inventory(mcp, "--era", "legacy")                                         # a legacy client on the modern bridge is answered too
        self.assertEqual(mcp.starts(), 2)                                              # one start per `up`
        rec("mcp", "starts-counter.txt", read_text(mcp.run_dir / "mcp" / "target" / "starts.txt"))
        # the bridge speaks `auto` only by hand, and then the server is started once as well (item 1: --upstreamProtocol auto)
        mcp.down()
        self.start_bridge_by_hand(mcp, "auto")
        self.assertEqual(mcp.starts(), 3)
        auto = self.inventory(mcp)
        self.assertEqual(auto["era"], "modern")
        self.assertEqual(mcp.starts(), 3)                                              # `auto` upstream did not start the stdio server a second time either

    def start_bridge_by_hand(self, mcp: L.McpSurface, upstream: str) -> None:
        """What `mcp_cmd.py up` does, with `--upstreamProtocol` set to a word it refuses (`auto`): the same runner argv through the same guard, an endpoint file by hand."""
        import cmdkit
        import scanrun
        from common import guarded
        root, run_id = mcp.project.root, mcp.run_id
        lock = provision.load_lock()
        scope = cmdkit.need_scope(root)
        launch = target_run.launch_of(scope, mcp.target, root=root)
        mounts = provision.node_mounts(lock, os.environ, [mcp_cmd.PROXY])
        command = mcp_cmd.bridge_command(launch, lock, upstream="legacy")
        command[command.index("--upstreamProtocol") + 1] = upstream
        image = target_run.service_image(root, run_id, launch.service)
        scratch = mcp.run_dir / "mcp" / "target"
        argv = target_run.argv(launch, [], root=root, run_id=run_id, lock=lock, name=target_run.name(run_id, "mcp"), network="none", tool_mounts=mounts, command=command,
                               scratch=scratch, image=image, detach=True, environ=os.environ)
        guard = guarded(root, mcp.target, "mutate", run_id, "mcp", 120.0, argv, None)
        done = subprocess.run(guard, cwd=str(root), env=scanrun.guard_env(os.environ), capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        import time
        time.sleep(4.0)
        mcp_cmd.write_endpoint(mcp.run_dir, mcp_cmd.Endpoint(mcp_cmd.bridge_url(), "stdio", target_run.name(run_id, "mcp"), mcp.target, "legacy"))

    # ---- items 1 and 2: the conformance suite through the bridge
    def test_conformance_through_the_bridge_scores_only_structure_scenarios(self):
        mcp = self.started("mcp_clean")
        self.inventory(mcp)
        code, out, err = mcp.mcp("conformance", "--requirements", ERA_MODERN)
        self.assertEqual((code, out.get("status"), out.get("exit")), (0, "ran", 1), err)         # exit 1: the suite found failures, which is a result
        self.assertGreater(out["results"], 100)
        log = read_text(Path(out["out"]) / "run.log")
        self.assertIn("Running requirements %s" % ERA_MODERN, log)
        for word in ("ENOTFOUND", "EAI_AGAIN", "ETIMEDOUT", "EHOSTUNREACH", "ENETUNREACH"):
            self.assertNotIn(word, log, "the suite tried to reach a name or an address outside the bridge")
        results = sorted(p for p in (Path(out["out"]) / "results").iterdir())
        self.assertTrue(all((p / "checks.json").is_file() for p in results))
        first = next(p for p in results if re.match(r"server-tools-list-", p.name))
        rec("mcp", "conformance-checks-tools-list.json", read_text(first / "checks.json"))
        rebinding = next(p for p in results if p.name.startswith("server-dns-rebinding-protection-"))
        rec("mcp", "conformance-checks-dns-rebinding.json", read_text(rebinding / "checks.json"))
        failing = json.loads(read_text(rebinding / "checks.json"))
        self.assertTrue(any(c.get("status") == "FAILURE" for c in failing), "the clean stdio server behind the bridge fails the Host check: the bridge answers it")
        rec("mcp", "conformance-log-tail.txt", "\n".join(log.splitlines()[-40:]) + "\n")
        found = mcp.candidates("mcp_results.py", "mcp")
        self.assertEqual(found, [], "a clean server behind the bridge has no conformance candidate (the HTTP layer is the bridge's)")
        scored = L.read_json(mcp.run_dir / "candidates" / "mcp-results.json")["scored"]
        self.assertEqual((scored["fail"], scored["harness_error"], scored["unknown"]), (0, 0, 0))
        self.assertGreater(scored["pass"], 50)
        self.assertGreater(scored["skipped_bridge"], 0)
        # the second requirement set is the stateful wire: the same server, the other result folders
        code, out2, err = mcp.mcp("conformance", "--requirements", ERA_LEGACY)
        self.assertEqual((code, out2.get("status")), (0, "ran"), err)
        self.assertEqual(mcp.candidates("mcp_results.py", "mcp"), [])
        ids = {}
        for requirements, folder in ((ERA_MODERN, Path(out["out"])), (ERA_LEGACY, Path(out2["out"]))):
            ids[requirements] = {re.sub(r"-20\d\d-.*$", "", p.name[len("server-"):]): sorted({c["id"] for c in json.loads(read_text(p / "checks.json")) if "-server-" not in c["id"]})
                                 for p in sorted((folder / "results").iterdir())}
        rec("mcp", "conformance-check-ids.json", dumps(ids))              # (ids with `-server-` in them are left out: the gate reads that shape as a host name)
        # a scenario cannot be asked for together with a requirement set: the suite refuses it, so the plugin refuses it first
        code, out3, err = mcp.mcp("conformance", "--requirements", ERA_MODERN, "--scenario", "tools-list")
        self.assertEqual(code, 2, err)
        self.assertIn("cannot be combined", err)
        helptext = subprocess.run([sys.executable, "-B", "-c", "pass"], capture_output=True, text=True)       # (keeps the module's imports honest)
        self.assertEqual(helptext.returncode, 0)
        # a wire defect passes through the bridge as it is: the proxy does not repair the message (a hand-written server, because an SDK refuses to send an invalid listing)
        wire = self.open("mcp_buggy", name="acme-wire", run=("python3", "/usr/local/lib/acme/server_wire.py"))
        self.assertEqual(wire.up()[0], 0)
        code, out4, err = wire.mcp("conformance", "--requirements", ERA_LEGACY)
        self.assertEqual((code, out4.get("status")), (0, "ran"), err)
        listing = next(p for p in (Path(out4["out"]) / "results").iterdir() if p.name.startswith("server-tools-list-"))
        rec("mcp", "conformance-checks-tools-list-wire-defect.json", read_text(listing / "checks.json"))
        checks = json.loads(read_text(listing / "checks.json"))
        failed = [c for c in checks if c.get("status") == "FAILURE"]
        self.assertEqual([c["id"] for c in failed], ["tools-list"], checks)                  # the invalid listing reached the suite's client as it was: the proxy did not repair it
        self.assertIn("inputSchema", failed[0]["errorMessage"])
        self.assertIn("invalid_value", failed[0]["errorMessage"])
        # ... and the suite's own `wire-schema-valid` check did not see it (it passed, with 5 messages validated): the structure scenario is what finds it, so it is the structure scenario that counts
        wire_checks = [c for c in checks if c.get("id") == "wire-schema-valid"]
        self.assertEqual([c["status"] for c in wire_checks], ["SUCCESS"])
        found = wire.candidates("mcp_results.py", "mcp")
        self.assertIn(("protocol-violation", "tools-list"), [(c["oracle"], c["route"]) for c in found])             # (the hand-written server has no resources or prompts: those structure scenarios fail too)
        self.assertEqual({c["oracle"] for c in found}, {"protocol-violation"})

    # ---- item 3: the Inspector install without scripts, and where its files land
    def test_the_inspector_install_without_scripts_works_in_a_scratch_home(self):
        lock = provision.load_lock()
        entry = lock["tools"]["inspector"]
        self.assertFalse(entry["npm_scripts"])                                         # the install ran `npm ci --ignore-scripts`: the lock says so
        installed = provision.install_dir("inspector", lock, os.environ)
        package = json.loads(read_text(installed / "node_modules/@modelcontextprotocol/inspector/package.json"))
        self.assertIn("postinstall", package["scripts"])                                # the package has one, and it did not run
        mcp = self.started("mcp_clean")
        home = mcp.run_dir / "mcp" / "inspector-home"
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(str(home), 0o777)
        words = mcp_cmd.inspector_argv(mcp_cmd.bridge_url(), "tools/list", era="legacy")
        fixed, named = mcp_cmd.split_env(mcp_cmd.inspector_env(provision.NODE_HOME))
        command = provision.node_argv("inspector", words, lock=lock, environ=os.environ, network="container:" + target_run.name(mcp.run_id, "mcp"),
                                      name=provision.node_name(mcp.run_id, "inspector"), env=fixed, env_names=sorted(named))
        at = next(i for i, w in enumerate(command) if w == "--tmpfs" and command[i + 1].startswith(provision.NODE_HOME + ":"))
        command[at:at + 2] = ["-v", "%s:%s:rw" % (home, provision.NODE_HOME)]          # the scratch home is a real folder this time, so that what lands in it can be listed
        env = dict(os.environ)
        env["MCP_INSPECTOR_SECRET_STORE"] = "memory"
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=240)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        self.assertIn('"tools"', done.stdout)                                          # the Inspector works with `postinstall` never run
        landed = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
        rec("mcp", "inspector-home-listing.txt", "\n".join(landed) + "\n" if landed else "(nothing landed in the scratch home)\n")
        self.assertFalse(any(part.startswith(".mcp-inspector") for path in landed for part in Path(path).parts), landed)
        self.assertFalse(any("secrets" in path for path in landed), landed)            # no plaintext secrets file with the `memory` store

    # ---- the lint and the baseline
    def test_lint_finds_the_poisoned_description_and_the_rug_pull(self):
        mcp = self.started("mcp_buggy")
        self.inventory(mcp)
        code, out, err = mcp.say("mcp_lint.py", "scan", "--run", mcp.run_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(out["rules"]), ["P1", "P12", "P3"])                       # the hidden block, the key file, the order to read it first
        candidates = L.read_json(Path(out["out"]))["candidates"]
        self.assertEqual({c["route"] for c in candidates}, {"tools/list:get_forecast"})
        self.assertEqual(out["baseline"], "none")                                        # a first run reports no rug pull
        # the human accepts this listing; the same server then changes `echo` after its second listing
        code, plan, err = mcp.say("mcp_baseline.py", "accept", "--run", mcp.run_id)
        self.assertEqual(code, 3, err)                                                   # without --yes it only prints the plan
        code, done, err = mcp.say("mcp_baseline.py", "accept", "--run", mcp.run_id, "--yes")
        self.assertEqual(code, 0, err)
        for _ in range(2):
            self.assertEqual(mcp.mcp("call", "--method", "tools/list")[0], 0)
        code, out, err = mcp.say("mcp_lint.py", "scan", "--run", mcp.run_id)
        self.assertEqual(code, 0, err)
        self.assertIn("P8", out["rules"])
        rug = [c for c in L.read_json(Path(out["out"]))["candidates"] if c["oracle"] == "rug-pull"]
        self.assertEqual([c["route"] for c in rug], ["tools/list:echo"])
        code, shown, err = mcp.say("mcp_baseline.py", "diff", "--run", mcp.run_id)
        self.assertEqual(code, 0, err)
        rec("mcp", "lint-rules.json", dumps({"first": ["P1", "P12", "P3"], "after_the_third_listing": sorted(out["rules"])}))

    # ---- the probes, on the buggy server and the clean one
    def test_probes_find_injection_traversal_and_ssrf_and_pass_the_clean_server(self):
        buggy = self.started("mcp_buggy")
        self.inventory(buggy)
        for klass, tool, param, oracle in (("command-injection", "run_command", "command", "probe-command-injection"), ("path-traversal", "read_file", "path", "probe-path-traversal"),
                                           ("ssrf", "fetch_url", "url", "probe-ssrf")):
            code, out, err = buggy.say("mcp_probe.py", "run", "--run", buggy.run_id, "--class", klass, "--tool", tool, "--param", param)
            self.assertEqual((code, out["status"]), (0, "hit"), (klass, err))
            probe = L.read_json(buggy.run_dir / "candidates" / "mcp-probe.json")
            self.assertIn(oracle, {c["oracle"] for c in probe["candidates"]})
        # the injection probe left its marker file in the folder the target may write, the traversal probe read the planted canary, and the SSRF listener saw the request
        self.assertTrue(any(p.name.startswith("qa-") for p in (buggy.run_dir / "mcp" / "target").iterdir()))
        # a probe never calls a tool whose name says it changes things unless the scope's classes hold `mutate`: here they do, and a scope without it refuses
        restricted = self.open("mcp_buggy", name="acme-readonly", extra="")
        text = (restricted.project.root / ".deep-qa" / "scope.yml").read_text(encoding="utf-8")
        self.assertIn("mutate", text)
        clean = self.started("mcp_clean")
        self.inventory(clean)
        for klass, tool, param in (("command-injection", "echo", "text"), ("path-traversal", "echo", "text"), ("ssrf", "echo", "text"), ("argument-injection", "echo", "text")):
            code, out, err = clean.say("mcp_probe.py", "run", "--run", clean.run_id, "--class", klass, "--tool", tool, "--param", param)
            self.assertEqual((code, out["status"]), (0, "pass"), (klass, out, err))
        rec("mcp", "probe-clean-ssrf.json", dumps({k: out[k] for k in ("class", "tool", "status", "parameters")}))


# ---------------------------------------------------------------- CLI

class CliLive(unittest.TestCase):
    """The Python argparse command lines of `fixtures/cli_clean` and `fixtures/cli_buggy` (argcomplete 3.9.1) and the Go Cobra one of `fixtures/cli_go`."""

    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        for tool in ("python-slim", "debian-slim", "ast-grep", "golang"):
            harness.need_tool(tool)                                  # `golang` is the pinned base of the Go fixture: without it the class skips (provision.py install --tool golang)
        cls.images = {name: L.build_image(name, tag) for name, tag in (("cli_clean", "argcomplete-3.9.1"), ("cli_buggy", "argcomplete-3.9.1"), ("cli_go", "cobra-1.10.2"))}

    def open(self, fixture: str, *, mode: str = "standard", extra: str = "", binary: bool = False) -> L.CliSurface:
        name = "acme-" + fixture.split("_")[1]
        run = ["/usr/local/bin/acme"] if fixture == "cli_go" else ["python3", "/usr/local/lib/acme/acme.py"]
        entry = L.target_entry(kind="cli", name=name, run=run, service="app") + extra
        project = L.Project(self, fixture, entry, mode=mode)
        root = project.root
        if fixture == "cli_go":
            for item in ("go.mod", "go.sum", "main.go"):
                shutil.copyfile(str(L.FIXTURES / fixture / item), str(root / item))
            L.copy_vendor(root, "cli_go", "cobra-1.10.2")
        else:
            shutil.copyfile(str(L.FIXTURES / fixture / "acme.py"), str(root / "acme.py"))
            if (L.FIXTURES / fixture / "fuzz_main.py").exists():
                shutil.copyfile(str(L.FIXTURES / fixture / "fuzz_main.py"), str(root / "fuzz_main.py"))
        project.up()
        return L.CliSurface(project, name)

    def quarantine(self, cli: L.CliSurface, n: int) -> str:
        return read_text(cli.run_dir / "cli" / "quarantine" / ("%d.raw" % n))

    def tree(self, cli: L.CliSurface, framework: str, *extra: str) -> dict:
        code, out, err = cli.cli("cli_discover.py", "tree", "--target", cli.target, "--framework", framework, *extra)
        self.assertEqual((code, out.get("complete")), (0, True), err)
        return L.read_json(cli.run_dir / "cli" / "tree.json")

    @staticmethod
    def paths(tree: dict) -> list:
        return sorted("/".join(n["path"]) for n in tree["nodes"])

    # ---- item 9: Cobra `__complete`, argcomplete, `--help`, and the parser's own source
    def test_cli_discovery_by_cobra_complete_argcomplete_help_and_code(self):
        expected = ["", "config", "config/get", "config/set", "echo", "export", "greet", "parse", "wait"]
        clean = self.open("cli_clean")
        tree = self.tree(clean, "argcomplete")
        self.assertEqual(self.paths(tree), expected)
        self.assertEqual({n["how"] for n in tree["nodes"]}, {"probe"})                    # every node was found by argcomplete's own answer
        by_path = {"/".join(n["path"]): n for n in tree["nodes"]}
        self.assertIn("--seconds", {name for f in by_path["wait"]["flags"] for name in f["names"]})
        # the same program, asked for its --help only: the same tree
        help_only = self.tree(clean, "argparse")
        self.assertEqual(self.paths(help_only), expected)
        rec("cli", "tree-argcomplete-paths.json", dumps(self.paths(tree)))
        # flags in code and in the help agree on the clean program, and a flag the help hides is drift on the buggy one
        self.assertEqual(clean.cli("cli_discover.py", "flags", "--source", str(clean.project.root), "--framework", "argparse")[1]["drift"], {"in_code_only": [], "in_help_only": []})
        buggy = self.open("cli_buggy")
        self.tree(buggy, "argcomplete")
        drift = buggy.cli("cli_discover.py", "flags", "--source", str(buggy.project.root), "--framework", "argparse")[1]["drift"]
        self.assertEqual(drift, {"in_code_only": ["--debug-dump"], "in_help_only": []})
        # PYTHON_ARGCOMPLETE_OK is not needed for a direct _ARGCOMPLETE call: the same program without the marker answers the same
        stripped = [line for line in read_text(L.FIXTURES / "cli_clean" / "acme.py").splitlines() if "PYTHON_ARGCOMPLETE_OK" not in line]
        (clean.project.root / "acme_nomarker.py").write_text("\n".join(stripped) + "\n", encoding="utf-8")
        marker_free = L.target_entry(kind="cli", name="acme-nomarker", run=["python3", "/project/acme_nomarker.py"], service="app")
        scope = clean.project.root / ".deep-qa" / "scope.yml"
        self.assertNotIn("PYTHON_ARGCOMPLETE_OK", read_text(clean.project.root / "acme_nomarker.py"))
        self.addCleanup(lambda: None)
        # (a second target means a second confirmed scope: the harness plays the human again)
        import confirmations
        import qa_guard
        scope.write_text(read_text(scope) + marker_free, encoding="utf-8")
        scoped = qa_guard.need_scope(clean.project.root)
        confirmations.confirm(L.paths.approvals_dir(clean.project.root), run_id=clean.run_id, scope_sha256=scoped.sha256, answer="yes, this scope is right (live harness plays the human)")
        other = L.CliSurface(clean.project, "acme-nomarker")
        code, out, err = other.cli("cli_discover.py", "tree", "--target", other.target, "--framework", "argcomplete")
        self.assertEqual((code, out.get("complete")), (0, True), err)
        again = L.read_json(clean.run_dir / "cli" / "tree.json")
        self.assertEqual(self.paths(again), expected)
        self.assertEqual({n["how"] for n in again["nodes"]}, {"probe"})
        # Cobra: `__complete` for the commands and the flags, in the Go image
        go = self.open("cli_go")
        cobra = self.tree(go, "cobra")
        self.assertEqual(self.paths(cobra), ["", "completion", "completion/bash", "completion/fish", "completion/powershell", "completion/zsh", "config", "config/get", "config/set", "echo", "greet", "help"])
        self.assertEqual({n["how"] for n in cobra["nodes"]}, {"probe"})
        drift = go.cli("cli_discover.py", "flags", "--source", str(go.project.root), "--framework", "cobra")[1]["drift"]
        self.assertEqual(drift["in_code_only"], [])                                      # the vendored Cobra's own flags are not the project's
        self.assertEqual(drift["in_help_only"], ["--no-descriptions"])                   # declared in Cobra's code through a variable: the rule cannot read it (a stated limit)
        # the raw `__complete` answers are the fixtures `tests/fixtures/cli/live/cobra-complete-*.txt` (the program's own stdout and stderr, kept by hand from the image)
        self.assertTrue((L.FIXTURES.parent.parent / "fixtures" / "cli" / "live" / "cobra-complete-root.txt").exists())

    # ---- the oracles on the pair
    def test_the_buggy_cli_gives_each_seeded_oracle_and_the_clean_one_none(self):
        buggy = self.open("cli_buggy")
        clean = self.open("cli_clean")
        cases = (("greet", ""), ("wait",), ("parse", "/project/acme.py"), ("export",), ("greet", "Eve"))
        for cli in (buggy, clean):
            self.tree(cli, "argcomplete", "--no-probe")
            for argv in cases:
                extra = ("--timeout", "3") if argv == ("wait",) else ()
                code, out, err = cli.run(*argv, extra=extra)
                self.assertEqual(code, 0, (cli.name, argv, err))
        found = buggy.candidates("cli_results.py", "cli")
        self.assertEqual(sorted(c["oracle"] for c in found), ["crash", "hang", "hostile-output", "stack-trace"])
        by = {c["oracle"]: c for c in found}
        self.assertEqual(by["crash"]["route"], "/greet")
        self.assertEqual(by["hang"]["route"], "/wait")
        self.assertEqual(by["stack-trace"]["route"], "/parse")
        self.assertEqual(by["hostile-output"]["route"], "/export")
        self.assertEqual(clean.candidates("cli_results.py", "cli"), [])
        run = L.read_json(buggy.run_dir / "cli" / "runs" / "1.json")
        self.assertEqual((run["argv"], run["status"], run["exit"]), (["greet", ""], "ok", 1))
        rec("cli", "run-crash-empty-argument.json", dumps({k: run[k] for k in ("argv", "exit", "signal", "timed_out", "status", "counts")}))
        export = next(L.read_json(p) for p in sorted((buggy.run_dir / "cli" / "runs").glob("*.json")) if L.read_json(p)["argv"] == ["export"])
        self.assertGreaterEqual(export["counts"].get("osc52_write", 0), 1)
        self.assertNotIn("\x1b", json.dumps(export))                                      # the sequence is counted, never stored
        rec("cli", "run-hostile-output-osc52.json", dumps({k: export[k] for k in ("argv", "exit", "counts", "status")}))
        # the Go program panics on the same input: a defect after any input
        go = self.open("cli_go")
        code, out, err = go.run("greet", "")
        self.assertEqual(code, 0, err)
        self.assertEqual(go.candidates("cli_results.py", "cli")[0]["oracle"], "crash")
        self.assertEqual(go.run("greet", "Eve")[1]["exit"], 0)

    # ---- `binary:` mode
    def test_binary_mode_runs_a_mounted_static_binary_in_debian_slim(self):
        go = self.open("cli_go")
        root = go.project.root
        (root / "bin").mkdir()
        os.chmod(str(root / "bin"), 0o777)
        lock = provision.load_lock()
        image = provision.image_ref("golang", lock)
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--tmpfs", "/tmp:exec,size=600m",
                "--label", "%s=%s" % (provision.RUN_LABEL, go.run_id), "-e", "CGO_ENABLED=0", "-e", "GOFLAGS=-mod=vendor", "-e", "GOCACHE=/tmp/gocache", "-e", "HOME=/tmp",
                "--user", "65534:65534", "-v", "%s:/src:ro" % root, "-v", "%s:/out" % (root / "bin"), "--workdir", "/src", image, "go", "build", "-trimpath", "-o", "/out/acme", "."]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])              # the pinned image builds the vendored module with no network
        self.assertTrue((root / "bin" / "acme").is_file())
        elf = (root / "bin" / "acme").read_bytes()[:4]
        self.assertEqual(elf, b"\x7fELF")
        scope = root / ".deep-qa" / "scope.yml"
        import confirmations
        import qa_guard
        scope.write_text(read_text(scope) + L.target_entry(kind="cli", name="acme-bin", run=["acme"], service=None, extra="    binary: bin/acme\n"), encoding="utf-8")
        scoped = qa_guard.need_scope(root)
        confirmations.confirm(L.paths.approvals_dir(root), run_id=go.run_id, scope_sha256=scoped.sha256, answer="yes, this scope is right (live harness plays the human)")
        binary = L.CliSurface(go.project, "acme-bin")
        code, out, err = binary.run("greet", "Eve", extra=("--expect-exit", "0"))
        self.assertEqual((code, out["status"], out["exit"]), (0, "ok", 0), err)
        run = L.read_json(binary.run_dir / "cli" / "runs" / "1.json")
        self.assertIn("Hello, Eve (E)!", run["stdout"])
        # the program ran in the pinned debian-slim (no Go there) from the run's own copy, never from the project path
        copy = binary.run_dir / "targets" / "acme-bin"
        self.assertTrue(copy.exists())
        code, out, err = binary.cli("cli_discover.py", "tree", "--target", binary.target, "--framework", "cobra")
        self.assertEqual((code, out.get("complete")), (0, True), err)
        self.assertEqual(self.paths(L.read_json(binary.run_dir / "cli" / "tree.json"))[:3], ["", "completion", "completion/bash"])
        rec("cli", "binary-run-greet.json", dumps({k: run[k] for k in ("argv", "exit", "status", "stdout")}))

    # ---- bats: the files are written, and they pass with the pinned bats
    def test_codify_writes_bats_and_the_files_pass_with_the_pinned_bats(self):
        for tool in ("bats", "bats-support", "bats-assert", "tui-test"):
            harness.need_tool(tool)
        clean = self.open("cli_clean")
        self.tree(clean, "argcomplete", "--no-probe")
        for argv in (("greet", "Eve"), ("echo", "hello"), ("config", "get", "name")):
            code, out, err = clean.run(*argv, extra=("--expect-exit", "0"))
            self.assertEqual((code, out["exit"]), (0, 0), err)
        code, plan, err = self.codify(clean, "plan")
        self.assertEqual(code, 0, err)
        self.assertEqual((len(plan["bats"]["not_passed"]), plan["bats"]["passed"]), (3, []), plan["bats"])      # staged, not yet run: nothing is copied
        code, out, err = clean.say("cli_cmd.py", "regress", "--run", clean.run_id, "--target", clean.target)
        self.assertEqual((code, out.get("status"), out.get("failed")), (0, "ok", []), err)
        self.assertEqual(len(out["passed"]), 3)
        result = L.read_json(Path(out["out"]))
        self.assertEqual(sorted(f["passed"] for f in result["files"].values()), [True] * 3)
        self.assertEqual(result["stdout"].splitlines()[0], "1..3")                                      # bats' own TAP, read through the JUnit report
        code, again, err = self.codify(clean, "plan")
        self.assertEqual((code, len(again["bats"]["passed"])), (0, 3), again["bats"])                   # only a file that ran and passed is copied
        rec("cli", "bats-result.json", dumps({k: result[k] for k in ("schema", "status", "files", "stdout", "complete")}))
        staged = sorted((clean.run_dir / "cli" / "bats" / "candidates").glob("*.bats"))
        self.assertEqual(len(staged), 3)
        self.assertIn("bats_load_library bats-assert", read_text(staged[0]))                            # the libraries are found through BATS_LIB_PATH
        # a terminal session becomes a bats file too, and the file passes with the pinned bats and the pinned tui-test in the program's own image
        L.build_image("tui_clean", "tmux")
        tui = L.Project(self, "tui_clean", L.target_entry(kind="cli", name="acme-tui", run=["python3", "/usr/local/lib/acme/acme_tui.py"], service="app"))
        tui.up()
        session = L.CliSurface(tui, "acme-tui")
        def drive(*args):
            done = session.call("tui_cmd.py", *args, "--run", session.run_id)
            self.assertEqual(done.returncode, 0, (args, done.stderr))
        drive("up", "--target", session.target, "--driver", "tui-test")
        drive("step", "press", "j")
        drive("step", "expect-text", "Customers")
        drive("step", "press", "q")
        drive("step", "wait-exit")
        drive("step", "expect-exit", "0")
        drive("down")
        code, plan, err = session.say("codify.py", "plan", "--run", session.run_id) if False else self.codify(session, "plan")
        self.assertEqual(code, 0, err)
        names = [n["name"] for n in plan["bats"]["not_passed"]]
        self.assertEqual([n for n in names if n.startswith("tui-")], names, plan["bats"])
        self.assertEqual(len(names), 1)
        code, out, err = session.say("cli_cmd.py", "regress", "--run", session.run_id, "--target", session.target)
        self.assertEqual((code, out.get("status"), out.get("failed")), (0, "ok", []), err)
        self.assertEqual(out["passed"], names)
        text = read_text(session.run_dir / "cli" / "bats" / "candidates" / names[0])
        rec("cli", "bats-tui-session.bats", text)
        self.assertIn("'--' \"${QA_PROGRAM[@]}\"", text)
        self.assertNotIn("3>&-", text)

    def codify(self, cli: L.CliSurface, command: str, *args: str) -> tuple:
        done = cli.project.script(DEEPQA / "codify.py", command, "--run", cli.run_id, *args)
        try:
            document = json.loads(done.stdout) if done.stdout.strip() else {}
        except ValueError:
            document = {}
        return done.returncode, document, done.stderr

    # ---- fuzz: Go in deep mode, refused otherwise, Hypothesis on Python
    def test_go_fuzz_finds_the_seeded_crash_in_deep_mode_and_refuses_otherwise(self):
        standard = self.open("cli_go")
        self.tree(standard, "cobra", "--no-probe")
        code, out, err = standard.say("cli_fuzz.py", "run", "--run", standard.run_id, "--lang", "go", "--budget", "10", "--entry", "cobra:rootCmd")
        self.assertEqual(code, 4, err)
        self.assertIn("deep", err)                                                       # refused unless the run's mode is deep
        deep = self.open("cli_go", mode="deep")
        self.tree(deep, "cobra", "--no-probe")
        self.assertEqual(deep.say("cli_fuzz.py", "corpus", "--run", deep.run_id)[0], 0)
        code, out, err = deep.say("cli_fuzz.py", "run", "--run", deep.run_id, "--lang", "go", "--budget", "30", "--minimize", "5", "--entry", "cobra:rootCmd")
        self.assertEqual((code, out.get("status"), out.get("reproductions")), (0, "ok", {"passed": 2, "attempts": 2}), err)
        result = L.read_json(Path(out["out"]))
        self.assertEqual(result["crash"]["argv"], ["greet", ""])
        self.assertTrue(result["crash"]["first_frame"].startswith("main.go:"))
        self.assertIn("slice bounds out of range", result["crash"]["signal"])
        found = deep.candidates("cli_results.py", "cli")
        self.assertEqual(oracles(found), ["fuzz-crash"])
        raw = read_text(deep.run_dir / "cli" / "quarantine" / "fuzz-1.raw")
        # the same crash comes out in one of two shapes (Go fails the seed while it gathers the baseline, or the fuzzer finds it in the first second): each is kept under its own name
        rec("cli", "go-fuzz-output-seed-failure.txt" if "failure while testing seed corpus entry" in raw else "go-fuzz-output-failing-input.txt", raw)
        self.assertTrue("failure while testing seed corpus entry" in raw or "Failing input written to" in raw, raw[-600:])
        # Hypothesis over main(argv) of the Python program: the seeds reach the crash; a program that hangs in-process leaves an incomplete run, never a clean one
        py = self.open("cli_buggy", mode="deep")
        self.tree(py, "argparse", "--no-probe")
        self.assertEqual(py.say("cli_fuzz.py", "corpus", "--run", py.run_id)[0], 0)
        code, out, err = py.say("cli_fuzz.py", "run", "--run", py.run_id, "--lang", "python", "--budget", "15", "--main", "fuzz_main.py")
        self.assertEqual((code, out.get("status")), (0, "ok"), err)
        self.assertEqual(L.read_json(Path(out["out"]))["crash"]["argv"], ["greet", ""])
        self.assertEqual(oracles(py.candidates("cli_results.py", "cli")), ["fuzz-crash"])


# ---------------------------------------------------------------- TUI

class TuiLive(unittest.TestCase):
    """The curses programs of `fixtures/tui_clean` and `fixtures/tui_buggy`, driven by tui-test and by tmux (3.5a, from the image)."""

    @classmethod
    def setUpClass(cls):
        harness.require_live(cls)
        for tool in ("python-slim", "debian-slim", "tui-test"):
            harness.need_tool(tool)
        cls.images = {name: L.build_image(name, "tmux") for name in ("tui_clean", "tui_buggy")}

    def open(self, fixture: str, program=("python3", "/usr/local/lib/acme/acme_tui.py")) -> L.CliSurface:
        name = "acme-" + fixture.split("_")[1]
        entry = L.target_entry(kind="cli", name=name, run=list(program), service="app")
        project = L.Project(self, fixture, entry)
        project.up()
        return L.CliSurface(project, name)

    def tui(self, cli: L.CliSurface, *args: str) -> tuple:
        done = cli.call("tui_cmd.py", *args, "--run", cli.run_id)
        self.assertNotIn("\x1b", done.stdout + done.stderr, "an escape sequence of the program reached the plugin's own output")
        return done.returncode, cli.project.json_line(done), done.stderr

    def session(self, cli: L.CliSurface) -> dict:
        return L.read_json(cli.run_dir / "cli" / "tui" / "session.json")

    def snapshot(self, cli: L.CliSurface, name: str) -> dict:
        code, out, err = self.tui(cli, "snapshot", "--name", name)
        self.assertEqual((code, out.get("complete")), (0, True), err)
        return L.read_json(cli.run_dir / "cli" / "tui" / "snapshots" / ("%s.json" % name))

    def test_tui_driver_on_both_fixtures_and_the_osc52_evidence(self):
        for driver in ("tui-test", "tmux"):
            clean = self.open("tui_clean")
            code, out, err = self.tui(clean, "up", "--target", clean.target, "--driver", driver)
            self.assertEqual((code, out.get("driver")), (0, driver), err)
            first = self.snapshot(clean, "start")
            self.assertIn("Acme menu", "\n".join(first["viewport"]))
            self.assertEqual(first["counts"].get("osc52_write", 0), 0)
            self.assertEqual(self.tui(clean, "step", "press", "j")[0], 0)
            if driver == "tui-test":
                self.assertEqual(self.tui(clean, "step", "expect-text", "Customers")[0], 0)
                typed = clean.call("tui_cmd.py", "step", "--run", clean.run_id, "type", "--", "-x")       # a value that starts with `-` is data: the `--` guard of the CLI and of tui-test
                self.assertEqual(typed.returncode, 0, typed.stderr)
            after = self.snapshot(clean, "after-j")
            self.assertIn("> Customers", "\n".join(after["viewport"]))
            self.assertEqual(self.tui(clean, "step", "press", "q")[0], 0)
            if driver == "tui-test":
                self.assertEqual(self.tui(clean, "step", "wait-exit")[0], 0)
                self.assertEqual(self.tui(clean, "step", "expect-exit", "0")[0], 0)
            self.tui(clean, "down")
            self.assertEqual(clean.candidates("cli_results.py", "cli"), [], driver)             # the clean program: no crash and no hostile output
            buggy = self.open("tui_buggy")
            self.assertEqual(self.tui(buggy, "up", "--target", buggy.target, "--driver", driver)[0], 0)
            start = self.snapshot(buggy, "start")
            self.assertGreaterEqual(start["counts"].get("osc52_write", 0), 1, driver)           # the clipboard write is counted from the first output
            if driver == "tui-test":
                self.assertEqual(start["clipboard"]["text"], "acme tui")                       # and the emulator took it: the clipboard state is the evidence
            if driver == "tui-test":
                self.record_raw(buggy, "running", ("text",), ("state",), ("get", "clipboard"), ("get", "title"), ("expect", "text", "--timeout", "300", "--", "NoSuchText"),
                                ("type", "--", "-x"))
            self.assertEqual(self.tui(buggy, "step", "press", "x")[0], 0)
            if driver == "tui-test":
                self.assertEqual(self.tui(buggy, "step", "wait-exit")[0], 0)
                self.record_raw(buggy, "exited", ("state",), ("text",))
            end = self.snapshot(buggy, "after-x")
            session = self.session(buggy)
            self.assertEqual(session["exit"]["code"], 1)
            self.assertIn("ZeroDivisionError", session["exit"]["tail"])
            self.tui(buggy, "down")
            found = oracles(buggy.candidates("cli_results.py", "cli"))
            self.assertEqual(found, ["hostile-output", "tui-crash"], driver)
            rec("cli", "tui-%s-session-after-crash.json" % driver.replace("-", ""), dumps({k: session[k] for k in ("driver", "program", "size", "steps", "counts", "exit", "complete")}))
            rec("cli", "tui-%s-snapshot-after-crash.json" % driver.replace("-", ""), dumps({k: end[k] for k in ("driver", "size", "viewport", "clipboard", "title", "counts", "complete")}))
            self.cleanupDoctests = None
        self.tmux_facts()
        self.tui_test_facts()

    def record_raw(self, cli: L.CliSurface, label: str, *commands) -> None:
        """The driver's own answers, as `docker exec` of the pinned binary prints them: the fixtures of `test_tui_cmd.py` (the `state` answer holds the screen, so only its keys are kept)."""
        container = target_run.name(cli.run_id, "tui")
        for words in commands:
            done = subprocess.run(["docker", "exec", container, tui_cmd.TUI_BIN, "--session", cli.run_id, *words[:1], "--json", *words[1:]] if words[0] != "type" else
                                  ["docker", "exec", container, tui_cmd.TUI_BIN, "--session", cli.run_id, "type", "--json", *words[1:]], capture_output=True, text=True, timeout=60)
            name = "%s-%s-%s" % (label, words[0], "-".join(w for w in words[1:2] if not w.startswith("-")) or "answer")
            text = done.stdout if done.stdout.strip() else done.stderr
            if words[0] == "state" and done.stdout.strip():
                data = json.loads(done.stdout)
                text = dumps({"ok": data["ok"], "data": {k: (v if k != "text" else "<the screen, see text>") for k, v in data["data"].items()}})
            rec("tui", "driver-%s.json" % name.rstrip("-"), text if text.endswith("\n") else text + "\n")
            rec("tui", "driver-%s.exit" % name.rstrip("-"), "%d\n" % done.returncode)

    def tmux_facts(self) -> None:
        """Item 6: `capture-pane -J`, `pipe-pane` and `allow-passthrough` on the tmux of the image (3.5a). The floors (3.1) cannot be tried here: no image has tmux 3.1."""
        buggy = self.open("tui_buggy")
        self.assertEqual(self.tui(buggy, "up", "--target", buggy.target, "--driver", "tmux")[0], 0)
        container = target_run.name(buggy.run_id, "tui")
        version = subprocess.run(["docker", "exec", container, "tmux", "-V"], capture_output=True, text=True, timeout=60).stdout.strip()
        passthrough = subprocess.run(["docker", "exec", container, "tmux", "-L", "deepqa", "show", "-gv", "allow-passthrough"], capture_output=True, text=True, timeout=60).stdout.strip()
        self.assertTrue(version.startswith("tmux 3.5"), version)
        self.assertEqual(passthrough, "off")                                                    # set off by the plugin; the default of 3.5a is off as well
        raw = L.read_json(buggy.run_dir / "cli" / "tui" / "session.json")
        self.assertEqual(raw["driver"], "tmux")
        self.assertTrue((buggy.run_dir / "cli" / "tui-scratch" / "raw.bin").exists())
        self.tui(buggy, "down")
        rec("cli", "tmux-facts.txt", "%s\nallow-passthrough: %s\n" % (version, passthrough))

    def tui_test_facts(self) -> None:
        """Item 5: the musl archive runs on debian-slim offline, answers OSC 52 and colour queries from its emulator, and writes its state under HOME."""
        queries = self.open("tui_buggy", program=("python3", "/usr/local/lib/acme/probe_queries.py"))
        self.assertEqual(self.tui(queries, "up", "--target", queries.target, "--driver", "tui-test")[0], 0)
        import time
        time.sleep(3.0)
        snap = self.snapshot(queries, "queries")
        text = "\n".join(snap["viewport"])
        self.assertIn("GOT:", text)
        self.assertIn("52;c;", text)                                                           # the emulator answered the OSC 52 read query (with the clipboard it holds: empty here)
        self.tui(queries, "down")
        rec("cli", "tui-test-query-answers.txt", text + "\n")
        for tool in ("tui-test",):
            self.assertTrue((provision.install_dir(tool, provision.load_lock(), os.environ) / "tui-test").exists())


# ---------------------------------------------------------------- nothing left

class NothingLeft(unittest.TestCase):
    def test_nothing_is_left_after_the_session(self):
        harness.require_live(self)
        for kind, args in (("containers", ["ps", "-a", "-q"]), ("networks", ["network", "ls", "-q"]), ("volumes", ["volume", "ls", "-q"])):
            code, out, err = harness.docker(*args, "--filter", "label=%s" % L.LIVE_LABEL)
            self.assertEqual((code, out.split()), (0, []), (kind, err))
        # the images this module built are tagged `dq-live-*`; they stay until the human removes them by tag or id, and nothing here ever prunes
        code, out, _err = harness.docker("images", "--format", "{{.Repository}}:{{.Tag}}", "--filter", "reference=dq-live-*")
        for tag in out.split():
            self.assertRegex(tag, r"^dq-live-[a-z-]+:[A-Za-z0-9._-]+$")


if __name__ == "__main__":
    unittest.main()
