from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

from helpers import *  # noqa: F401,F403
import provision
import report

TOML = (REPO / "tests/plugins/stack-deep-qa/plugin-test.toml").read_text(encoding="utf-8")
README = (PLUGIN / "README.md").read_text(encoding="utf-8")
LEARNINGS = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8")
FLAT_README = " ".join(README.split())


class Release(unittest.TestCase):
    def test_versions_agree(self):
        plugin = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())["version"]
        market = [p for p in json.loads((REPO / ".claude-plugin/marketplace.json").read_text())["plugins"]
                  if p["name"] == "stack-deep-qa"][0]["version"]
        self.assertEqual({plugin, market, report.TOOL_VERSION}, {"0.4.0"})

    def test_readme_names_the_ip_literal_redirect(self):                        # Review Focus 1
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        for needle in ("IP-literal redirect", "Trivy is held at 0.69.3", "DEEP_QA_TOOLS_DIR", "AGPL-3.0"):
            self.assertIn(needle, text)

    def test_env_example_documents_the_tools_dir(self):
        self.assertRegex((REPO / ".env.example").read_text(encoding="utf-8"), r"(?m)^#.*\bDEEP_QA_TOOLS_DIR\b")

    def test_every_pinned_tool_is_an_upstream_source(self):
        for name, entry in provision.load_lock()["tools"].items():
            up = entry["upstream"]
            if up is None:
                continue
            block = '[[upstream.source]]\nkind = "%s"\nid = "%s"\npinned = "%s"' % (up["kind"], up["id"], up["pinned"])
            self.assertIn(block, TOML, name)
        self.assertNotIn("aquasecurity/trivy", TOML)
        self.assertRegex(TOML, r"(?m)^reviewed = 2026-12-\d\d$")

    def test_every_npm_package_of_web_node_is_its_own_source(self):             # Ruling M21
        entry = provision.load_lock()["tools"]["web-node"]
        for package, version in entry["packages"].items():
            block = '[[upstream.source]]\nkind = "npm"\nid = "%s"\npinned = "%s"' % (package, version)
            self.assertIn(block, TOML, package)

    def test_every_tool_is_in_the_readme_with_its_licence(self):
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        for name, entry in provision.load_lock()["tools"].items():
            self.assertIn("`%s`" % name, text, name)
            self.assertIn(entry["license"], text, name)

    def test_the_licence_of_every_tool_is_spelled_as_the_lock_spells_it(self):
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^\|\s*`trufflehog`.*AGPL-3\.0")
        self.assertRegex(text, r"(?m)^\|\s*`opengrep`.*LGPL-2\.1")


class PlanThreeRelease(unittest.TestCase):                                      # Task 17 of plan 3
    def checklist(self):
        return LEARNINGS.split("manual checklist (tools the refresh does not watch)")[1].split("\n## ")[0]

    def test_a_pin_with_no_upstream_source_is_on_the_manual_checklist(self):
        aliases = {"python-slim": "python:3.12-slim", "debian-slim": "debian:trixie-slim"}
        text = self.checklist().lower()
        for name, entry in provision.load_lock()["tools"].items():
            if entry["upstream"] is None:
                self.assertIn(aliases.get(name, name).lower(), text, name)

    def test_the_mobile_tools_are_upstream_sources_and_the_google_pieces_are_on_the_manual_checklist(self):     # plan 4, task 4
        for source in ("adoptium/temurin17-binaries", "nodejs/node", "mobile-dev-inc/maestro", "skylot/jadx", "mobsfscan",
                       "MobSF/Mobile-Security-Framework-MobSF", "mitmproxy"):
            self.assertIn('id = "%s"' % source, TOML, source)
        lock = provision.load_lock()["tools"]
        for name in ("android-sdk", "android-image-34"):
            self.assertIsNone(lock[name]["upstream"], name)
            self.assertIn("`%s`" % name, self.checklist(), name)
        self.assertEqual(lock["node"]["upstream"]["pinned"], "v24.24.0")

    def test_the_mobile_licences_are_in_the_readme(self):
        for pattern in (r"`android-sdk`.*Android SDK License Agreement", r"`android-image-34`.*Android SDK License Agreement",
                        r"`temurin-jdk`.*GPL-2\.0 with Classpath Exception", r"`node`.*MIT", r"`maestro`.*Apache-2\.0",
                        r"`jadx`.*Apache-2\.0", r"`mobsfscan`.*LGPL-3\.0", r"`mobsf`.*GPL-3\.0", r"`mitmproxy`.*MIT"):
            self.assertRegex(README, r"(?m)^\|\s*" + pattern)
        self.assertRegex(FLAT_README, r"MobSF \(GPL-3\.0\) runs only as the pinned container, offline, never in the tree; mobsfscan \(LGPL-3\.0\)")

    def test_the_docs_name_the_minimum_uv_that_provision_uses(self):
        provisioning = " ".join((PLUGIN / "skills/deep-qa/references/provisioning.md").read_text(encoding="utf-8").split())
        self.assertIn("uv 0.2.30 or newer", provisioning)
        self.assertEqual(provision.MIN_UV, (0, 2, 30))

    def test_the_docs_say_why_the_plugin_never_runs_the_pinned_sdkmanager(self):
        provisioning = " ".join((PLUGIN / "skills/deep-qa/references/provisioning.md").read_text(encoding="utf-8").split())
        for needle in ("never runs `sdkmanager`", "writes no `licenses/` file", "`sdkmanager --list_installed` does list packages that were unzipped by hand",
                       "The --licenses option is no longer needed", "avdmanager", "ANDROID_CLI_BIN", "--no-metrics"):
            self.assertIn(needle, provisioning, needle)
        flat = " ".join(LEARNINGS.split())
        for needle in ("the pinned sdkmanager is a shim", "never runs `sdkmanager`, `avdmanager` or `android`", "No `licenses/` folder is written",
                       "--list_installed"):
            self.assertIn(needle, flat, needle)

    def test_the_dynamic_tools_are_upstream_sources_and_squid_is_not(self):
        for source in ("zaproxy/zaproxy", "projectdiscovery/nuclei", "projectdiscovery/nuclei-templates", "hahwul/dalfox"):
            self.assertIn('id = "%s"' % source, TOML, source)
        self.assertNotRegex(TOML, r'(?m)^id = ".*squid')                          # an image the refresh does not watch
        self.assertRegex(TOML, r"(?m)^#.*Squid")                                  # the comment points to the checklist

    def test_licences_of_the_new_tools_in_the_readme(self):
        for pattern in (r"`zap`.*Apache-2\.0", r"`nuclei`.*MIT", r"`nuclei-templates`.*MIT", r"`dalfox`.*MIT", r"`squid`.*GPL-2\.0-or-later"):
            self.assertRegex(README, r"(?m)^\|\s*" + pattern)

    def test_the_copyleft_sentences_name_squid(self):
        self.assertRegex(FLAT_README, r"TruffleHog \(AGPL-3\.0\), Opengrep \(LGPL-2\.1\) and Squid \(GPL-2\.0-or-later\)[^.]*image")
        provisioning = " ".join((PLUGIN / "skills/deep-qa/references/provisioning.md").read_text(encoding="utf-8").split())
        self.assertRegex(provisioning, r"TruffleHog, Opengrep and Squid\) run only as downloaded processes or images")

    def test_the_status_says_what_plan_4_built_and_where_it_ran(self):
        status = README.split("## Status")[1].split("## The surfaces")[0]
        flat = " ".join(status.split())
        self.assertIn("Pre-release 0.4.0, plan 4 of 6", flat)
        self.assertNotIn("Pre-release 0.3.0", flat)
        self.assertNotIn("0.2.0", flat)
        self.assertNotIn("none has run against a live target yet", flat)
        self.assertNotIn("first job of plan 3", flat)
        self.assertIn("a Docker host with tool containers capped at 4 CPUs and 8 GB", flat)
        self.assertIn("demo apps", flat)
        for needle in ("ZAP", "Nuclei", "dalfox", "role matrix", "egress proxy"):
            self.assertIn(needle, flat, needle)
        for needle in ("`mobile-qa`", "`local-kvm`", "`remote-kvm`", "`mac-ssh`", "Namespace macOS", "Scaleway Elastic Metal", "each machine was deleted right after its tests",
                       "`local-kvm` was not run live", "Scaleway Mac mini lease is covered at unit level only", "Four surface skills"):
            self.assertIn(needle, flat, needle)

    def test_the_plan_table_gives_rented_machines_to_plan_4_and_the_remote_engine_to_plan_6(self):
        rows = {r.split("|")[1].strip(): r for r in README.split("What arrives with which plan:")[1].split("\n\n")[1].splitlines()
                if r.startswith("| ") and r.split("|")[1].strip().isdigit()}
        self.assertEqual(sorted(rows), ["3", "4", "5", "6"])
        self.assertTrue(rows["4"].split("|")[2].strip().startswith("Done in this version"))            # plan 4 is delivered
        for number in ("5", "6"):
            self.assertNotIn("Done", rows[number], number)                                                 # plans 5 and 6 are still to come
        three = rows["3"].lower()
        self.assertNotIn("rented", three)
        self.assertNotIn("remote docker", three)
        self.assertNotIn("first live run", three)
        for needle in ("dynamic security", "done", "zap", "nuclei", "role matrix"):
            self.assertIn(needle, three, needle)
        four = rows["4"]
        for needle in ("`local-kvm`", "`remote-kvm`", "`mac-ssh`", "Namespace", "Scaleway Mac mini"):
            self.assertIn(needle, four, needle)
        six = rows["6"].lower()
        for needle in ("remote docker", "scan server", "strix"):
            self.assertIn(needle, six, needle)
        self.assertNotIn("rented", six)                                              # rented machines are plan 4 (`lease.py`)

    def test_the_owners_decisions_are_in_the_readme(self):
        self.assertIn("no sqlmap", FLAT_README.lower())
        self.assertRegex(FLAT_README, r"SQL injection is confirmed by running ZAP or Nuclei again on the one URL")
        self.assertRegex(FLAT_README, r"Strix waits for the pilots")

    def residual(self):
        return README.split("### Residual risks")[1].split("\n## ")[0]

    def test_residual_risk_tool_containers_run_as_the_callers_uid(self):
        text = " ".join(self.residual().split())
        self.assertRegex(text, r"uid:gid of the caller[^.]*0:0 \(root\)")
        self.assertIn("Every tool container except Squid", text)
        self.assertIn("`584792:584792`", text)                                       # the user the lock pins for Squid
        self.assertEqual(provision.load_lock()["tools"]["squid"]["user"], "584792:584792")

    def test_residual_risk_the_value_scrub_matches_exact_strings(self):
        text = " ".join(self.residual().split())
        for needle in ("exact strings", "split or re-encoded value", "screenshot of a typed password",
                       "a value under six characters is not scrubbed at all"):
            self.assertIn(needle, text, needle)
        import masking
        self.assertEqual(masking.MIN_SECRET_LEN, 6)                                  # the limit the README states
        self.assertEqual(masking.value_forms("a" * 5), set())

    def test_residual_risk_a_post_only_issue_is_not_confirmed(self):
        text = " ".join(self.residual().split())
        for needle in ("non-GET", "POST-only", "never confirmed"):
            self.assertIn(needle, text, needle)

    def test_residual_risk_dynamic_scanners_do_not_verify_tls(self):
        text = " ".join(self.residual().split())
        for needle in ("do not verify TLS", "private-CA", "Nuclei and dalfox accept any certificate", "ZAP is left at the image's default"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("ZAP, Nuclei and dalfox accept", text)                      # ZAP's own default was not verified

    def test_residual_risk_hurl_uploads_are_refused(self):
        text = " ".join(self.residual().split())
        for needle in ("`file,`", "upload tests", "not supported"):
            self.assertIn(needle, text, needle)

    def test_residual_risk_names_every_hook_gap(self):
        text = " ".join(self.residual().split())
        for needle in ("rm -rf .deep-qa/{cache,x}", "python3 -c", "node -e", "| node", "| perl", "| ruby", "| php", "| bash -",
                       "| bash /dev/stdin", "source /dev/stdin", "xargs sh -c", "exec(input())", "process substitution"):
            self.assertIn(needle, text, needle)

    def test_residual_risk_squid_answers_purge_with_403_in_cats_reference(self):
        cats = " ".join((PLUGIN / "skills/api-qa/references/cats.md").read_text(encoding="utf-8").split())
        self.assertRegex(cats, r"PURGE[^.]*403[^.]*one request")

    def test_the_readme_does_not_say_the_final_review_items_are_fixed(self):     # decoys, here-string timing, cookie names with spaces
        flat = FLAT_README.lower()
        for phrase in ("guard decoys are fixed", "decoys are closed", "decoy-proof", "here-string loop", "here-string timing",
                       "quadratic", "cookie names with whitespace", "cookie names with spaces", "cookie name with whitespace",
                       "cookie name with a space"):
            self.assertNotIn(phrase, flat, phrase)

    def test_learnings_carry_the_plan_rulings_one_line_each(self):
        section = LEARNINGS.split("## 2026-12-10 — plan 3: the process rulings")[1].split("\n## ")[0]
        for number in range(1, 22):
            self.assertEqual(len(re.findall(r"\(P%d\)\.$" % number, section, re.M)), 1, "P%d" % number)
        for line in section.splitlines():
            if line.startswith("- "):
                self.assertLessEqual(len(line), 600, line[:60])                  # one line, not an essay

    TASK_RULING_PINS = [
        'holding `:` or `,`',
        "never see the project's `.deep-qa/`",
        'Package-manager caches of every install',
        'reaches every raw tool folder',
        "Exit 125 stays the guard's own refusal",
        'removes its temporary project folder',
        "rewrites the target's free text",
        '`bkimminich/juice-shop` in',
        'carries `uid=<uid>,gid=<gid>`',
        'record what the Squid binary reports',
        'swallowed error that keeps unscrubbed text',
        'credential parameter name from a short exact list',
        'scope rate under 1 request a second',
        'hash the same string',
        'share one helper module, `cmdkit.py`',
        '`common.Rate` was renamed `Pace`',
        'strips the upstream copyright line',
        'must lie inside the project, for every wrapper alike',
        'makes a temporary one',
        'LEARNINGS is a dated log',
        'placeholder example for every required parameter',
        'Five Nuclei and `scanrun` leftovers',
        'runs the attempt itself through `scanrun`',
        '`zap-40014` (persistent XSS) replays with ZAP',
        'counts as completed only when the one warning',
        'keeps its default TLS behaviour',
        "cells run in-process through `api_cmd`'s Hurl path",
        'owner request fails, and an owner or optional-auth mismatch',
        'failed reset after a write cell',
        'multi-parameter routes get no cells',
        'denied cell answered with a 5xx',
        '`scanrun.py` moved to `skills/deep-qa/scripts/`',
        "skips exactly the run's own egress proxy origin",
        '`third-party-observe`',
        'refuses a `file,` body and a file part',
        'That refusal holds in every section',
        'A body after `[Options]`',
        'ignores role-matrix notes',
        'probe network that a timed-out create left',
        '`[[unit]]` timeout in `plugin-test.toml`',
        'A path is not a tool',
        'executed directly and not only through node',
        'No data-word relaxation applies inside text',
        'scans text that a shell reads as typed and as decoded',
        'A pipe into a shell never gets the importer relaxation',
        'python3 -Bmjson.tool',
        'found with the wrapper and interpreter option tables',
        "explorer's list of scripts that wrap the guard",
        "role JWTs are absent from the run's files",
        'own `--internal` network',
        'No sqlmap (owner, 2026-12-09)',
    ]

    def test_learnings_carry_one_line_per_task_ruling_that_changed_behaviour(self):
        section = LEARNINGS.split("## 2026-12-10 — plan 3: task rulings that changed behaviour")[1].split("\n## ")[0]
        lines = [line for line in section.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), len(self.TASK_RULING_PINS))                       # one line each, none extra
        for pin in self.TASK_RULING_PINS:
            self.assertEqual(len([line for line in lines if pin in line]), 1, pin)      # each pin names exactly one line
        for line in lines:
            self.assertEqual(len([pin for pin in self.TASK_RULING_PINS if pin in line]), 1, line[:70])
            self.assertLessEqual(len(line), 700, line[:70])

    def test_the_fixture_repo_carries_no_real_manifest_names(self):                 # GitHub raises dependency alerts on them after a merge
        repo = FIXTURES / "live" / "repo"
        for name in ("package.json", "package-lock.json", "requirements.txt"):
            self.assertFalse((repo / name).exists(), name)
            self.assertTrue((repo / (name + ".fixture")).is_file(), name)

    def test_the_live_copy_restores_the_real_names(self):
        sys.path.insert(0, str(PLUGIN / "tests/live"))
        import harness
        with tempfile.TemporaryDirectory() as tmp:
            harness.copy_repo(Path(tmp))
            for name in ("package.json", "package-lock.json", "requirements.txt", "Dockerfile", "app.py"):
                self.assertTrue((Path(tmp) / name).is_file(), name)
            self.assertEqual(sorted(p.name for p in Path(tmp).rglob("*.fixture")), [])


class PlanFourRelease(unittest.TestCase):                                       # Task 18 of plan 4
    def residual(self):
        return " ".join(README.split("### Residual risks")[1].split("\n## ")[0].split())

    def test_every_pinned_tool_of_plan_4_has_a_readme_row_with_its_licence_and_a_source_or_a_checklist_line(self):
        checklist = LEARNINGS.split("manual checklist (tools the refresh does not watch)")[1].split("\n## ")[0].lower()
        lock = provision.load_lock()["tools"]
        mobile = ("android-sdk", "android-image-34", "android-build", "temurin-jdk", "node", "maestro", "jadx", "mobsfscan", "mobsf", "mitmproxy")
        for name in mobile:
            entry = lock[name]
            self.assertRegex(README, r"(?m)^\|\s*`%s`\s*\|.*%s" % (re.escape(name), re.escape(entry["license"])), name)
            if entry["upstream"] is None:
                self.assertIn("`%s`" % name, checklist, name)                                              # Google's repository XML is not an upstream kind
            else:
                up = entry["upstream"]
                self.assertIn('id = "%s"' % up["id"], TOML, name)
        for name, source in (("mobsf", "MobSF/Mobile-Security-Framework-MobSF"), ("maestro", "mobile-dev-inc/maestro"), ("jadx", "skylot/jadx"), ("mitmproxy", "mitmproxy"),
                             ("mobsfscan", "mobsfscan"), ("node", "nodejs/node"), ("temurin-jdk", "adoptium/temurin17-binaries")):
            self.assertEqual(lock[name]["upstream"]["id"], source, name)

    def test_the_licence_sentences_of_the_mobile_tools(self):
        self.assertRegex(FLAT_README, r"The Android SDK is not distributed with the plugin")
        self.assertRegex(README, r"(?m)^\|\s*`android-sdk`.*downloaded from Google's repository on the machine that uses it")
        self.assertRegex(README, r"(?m)^\|\s*`mobsf`.*GPL-3\.0.*runs only as the pinned container, offline")

    def test_residual_risks_of_the_rented_machines_and_the_mobile_build(self):
        text = self.residual()
        for needle in ("The deletion deadline of a Scaleway machine is a timer on this machine", "a reboot of this machine drops it", "the sweep",
                       "A Namespace instance's deadline is server-side (`--duration` of `nsc create`)", "`ssh -R` exposes the sandbox's ports to the rented host",
                       "`local-kvm` has no network confinement beyond the allow-list proxy", "runs the project's own `npm ci --ignore-scripts`, Expo prebuild and Gradle scripts",
                       "The apt packages of a lease are not pinned", "MobSF and mitmproxy telemetry is unverified", "MobSF is GPL-3.0",
                       "Maestro lists Android API 29, 30, 31, 33 and 34 as supported"):
            self.assertIn(needle, text, needle)

    def test_the_readme_does_not_over_claim_the_traffic_capture_or_the_proxy(self):                      # final fix wave B5
        text = " ".join((PLUGIN / "README.md").read_text(encoding="utf-8").split())
        for needle in ("**HTTPS capture and CA trust are unproven.**", "`cells: 0`", "**Traffic that ignores the global proxy is not confined by the allow-list.**",
                       "QUIC or any UDP", "**Maestro can lose the device on a small emulator.**", "(4096 MB and 6 cores) come from one measurement",
                       "**A screenshot taken by hand cannot be scrubbed.**", "has not yet been installed and launched on an emulator", "**Only `lease.py` rents machines;",
                       "a traffic capture through mitmproxy of plain HTTP"):
            self.assertIn(needle, text)

    def test_residual_risk_a_namespace_mac_gets_the_plugins_own_sshd_entry(self):
        text = self.residual()
        for needle in ("enables the rented Mac's own sshd", "appends the lease key to the key file of the rented Mac's login",
                       "The Namespace gateway allows command channels only and no port forwarding", "The simulator's `ssh -R` reaches the sandbox through that hop"):
            self.assertIn(needle, text, needle)
        self.assertIn("Namespace bills per minute, and the price table of the plugin is copied from Namespace's documentation of 2026-12-12; it can drift", text)
        self.assertIn("Make sure your use fits Apple's macOS licence", text)

    def test_nsc_is_the_users_own_cli(self):
        requirements = README.split("## Requirements")[1].split("\n## ")[0]
        flat = " ".join(requirements.split())
        for needle in ("`nsc`, the Namespace CLI", "the user's own CLI", "does not pin, install or update it"):
            self.assertIn(needle, flat, needle)
        self.assertRegex(README, r"(?m)^\| `NSC_TOKEN_FILE` \|")
        self.assertNotIn("nsc", provision.load_lock()["tools"])                                             # not pinned, so not in the lock

    def test_the_converted_agents_table_names_this_version(self):
        self.assertIn("(version 0.4.0, no errors)", FLAT_README)
        self.assertNotIn("(version 0.3.0", FLAT_README)

    PROCESS_PINS = ["subagent-driven", "at most EUR 20", "right after its tests", "Macs for the iOS tests come from Namespace", "Deferred, with the cost if wrong",
                    "`qa-<run>-pub`, is the only run container", "package id of an app lives", "No new `pip` source kind", "mitmproxy capture runs where the emulator runs",
                    "are not renumbered", "licence plan", "match Scaleway Apple servers", "named 0600 path", "class cleanup before the create call",
                    "`monkey_cmd.verdict(signatures)`", "`passed_flows` returns", "hand-written from the SDK shapes", "adds its own `[[upstream.source]]` blocks"]

    def test_learnings_carry_the_plan_4_process_rulings_one_line_each(self):
        section = LEARNINGS.split("## 2026-12-13 — plan 4: the process rulings")[1].split("\n## ")[0]
        lines = [line for line in section.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), len(self.PROCESS_PINS))
        for number, line in enumerate(lines, 1):
            self.assertTrue(line.endswith("(Q%d)." % number), line[-20:])                                     # numbered in order
            self.assertLessEqual(len(line), 700, line[:60])
        for pin in self.PROCESS_PINS:
            self.assertEqual(len([line for line in lines if pin in line]), 1, pin)

    TASK_PINS = ["replaced the plan's global deny", "allow-list of read-only forms", "whatever its path", "one shared option set from `sshopts.py`",
                 "lives outside the project, in the state home", "A machine is deleted on every failure path", "The pinned SDK is unzipped, never driven",
                 "commits that touch only `scripts/scrub_check.py`", "never with the persistent `--disable-analytics`", "Maestro never runs the user's flow folder in place",
                 "masked on its parsed form", "prints `{\"steps\": [...]}`", "jadx writes into a 2 GiB tmpfs", "reach the host through an alias",
                 "CA material lives only as long as the run's device", "never re-runs a flow by itself", "--install-sdk-parts", "is the lease kind `namespace-macos`",
                 "`xcrun simctl bootstatus UDID -b` is `mutate`", "\"denied, or asked about, never waved through\"", "carry the surface of the lease record",
                 "`lease.py sweep --kind namespace-macos` without `--run` lists every instance"]

    def test_learnings_carry_one_line_per_plan_4_task_ruling_that_changed_behaviour(self):
        section = LEARNINGS.split("## 2026-12-13 — plan 4: task rulings that changed behaviour")[1].split("\n## ")[0]
        lines = [line for line in section.splitlines() if line.startswith("- ")]
        self.assertEqual(len(lines), len(self.TASK_PINS))                                                     # one line each, none extra
        for pin in self.TASK_PINS:
            self.assertEqual(len([line for line in lines if pin in line]), 1, pin)
        for line in lines:
            self.assertEqual(len([pin for pin in self.TASK_PINS if pin in line]), 1, line[:70])
            self.assertLessEqual(len(line), 700, line[:70])

    def test_the_plan_4_marketplace_and_manifest_descriptions_list_only_what_exists(self):
        market = next(p for p in json.loads((REPO / ".claude-plugin/marketplace.json").read_text())["plugins"] if p["name"] == "stack-deep-qa")
        manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(market["description"], manifest["description"])
        for text in (market["description"], manifest["description"]):
            for needle in ("web", "Android", "API", "security", "iOS", "simulator when a Mac is available, static otherwise"):
                self.assertIn(needle, text, needle)
            self.assertIn("MCP servers, CLIs and Telegram bots wait for plan 5", text)
            self.assertNotIn("any application: web, Android, iOS, APIs, MCP servers", text)                    # the old list named what did not exist yet


class PlanFiveRelease(unittest.TestCase):                                       # Task 5 of plan 5 (the README rows are checked here only: PF-33)
    NEW = ("inspector", "conformance", "mcp-proxy", "tma-node", "tui-test", "bats", "bats-support", "bats-assert", "telethon", "hypothesis")

    def checklist(self):
        return LEARNINGS.split("manual checklist (tools the refresh does not watch)")[1].split("\n## ")[0]

    def test_every_new_pin_has_a_readme_row_and_an_upstream_source_or_a_checklist_line(self):
        lock = provision.load_lock()["tools"]
        for name in self.NEW:
            entry = lock[name]
            self.assertRegex(README, r"(?m)^\|\s*`%s`[^|]*\|[^|]*\|\s*%s\s*\|" % (re.escape(name), re.escape(entry["license"])), name)           # the row names the tool, then the licence column
            if entry["upstream"] is None:
                self.assertIn("`%s`" % name, self.checklist(), name)
            else:
                up = entry["upstream"]
                block = '[[upstream.source]]\nkind = "%s"\nid = "%s"\npinned = "%s"' % (up["kind"], up["id"], up["pinned"])
                self.assertIn(block, TOML, name)
        for package, version in lock["tma-node"]["packages"].items():                  # each npm package of a multi-package entry is its own source
            self.assertIn('[[upstream.source]]\nkind = "npm"\nid = "%s"\npinned = "%s"' % (package, version), TOML, package)

    def test_the_manual_checklist_names_the_four_traps_of_the_new_pins(self):
        text = " ".join(self.checklist().split())
        for needle in ("the Inspector's npm `latest` tag is v2 today and `v1-latest` is the old line", "the conformance suite is an alpha line", "0.2.0-alpha.12",
                       "tui-test", "Telethon", "archived on GitHub and developed on Codeberg", "peeled commit"):
            self.assertIn(needle, text, needle)

    def test_the_provisioning_reference_names_the_new_kinds_and_every_new_tool(self):
        provisioning = " ".join((PLUGIN / "skills/deep-qa/references/provisioning.md").read_text(encoding="utf-8").split())
        for name in self.NEW:
            self.assertIn("| `%s` |" % name, provisioning, name)
        for needle in ("Git (`\"source\": \"git\"`", "`core.symlinks=false`", "Python site (`\"layout\": \"site\"`", "--require-hashes", "`unpack`", "`pyaes` has no wheel", "`o+rx`",
                       "`.installed.json`", "never pin an npm `latest` tag", "**peeled** commit"):
            self.assertIn(needle, provisioning, needle)

    def test_learnings_carry_the_task_5_entry_with_its_decisions(self):
        entry = " ".join(LEARNINGS.split("## 2026-12-14 — plan 5 task 5")[1].split("\n## ")[0].split())
        for needle in ("`tui-test` is `observe`, not the brief's `mutate`", "`pyaes` 1.6.1 has no wheel on PyPI", "`provision.open_up`", "plan5-artefacts.json", "PF-21", "PF-22", "PF-23", "PF-33", "PF-34", "PF-4"):
            self.assertIn(needle, entry, needle)

    def test_the_licences_that_need_a_sentence_have_one(self):
        self.assertRegex(README, r"(?m)^\|\s*`hypothesis`.*MPL-2\.0.*runs only in a container")
        self.assertRegex(README, r"(?m)^\|\s*`bats`.*one pinned git commit")
