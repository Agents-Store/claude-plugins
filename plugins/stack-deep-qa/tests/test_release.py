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
PYTHON_FLOOR_CLAIM = re.compile(r"Python 3\.[0-9] or later|[Pp]ython ?3\.[0-9]\+|\(3, ?[0-9]\)|3\.[0-9]\+ needed|requires-python|python_requires"
                                r"|3\.9 or newer|python_version\s*<\s*['\"]3\.9|Python 3\.9\b")      # bare `python3.9` stays out: tests/test_tools.py uses it as a program name


class Release(unittest.TestCase):
    def test_python_floor_claim_regex_matches_the_three_extra_spellings(self):      # M7 L30a: a planted line per spelling; a bare program name is no claim
        for line in ("Needs Python 3.9 or newer.", "install requires 3.9 or newer", "python_version < '3.9'", 'python_version<"3.9"', "Tested on Python 3.9.", "Python 3.9 is enough"):
            self.assertTrue(any("3.9" in found.group(0) for found in PYTHON_FLOOR_CLAIM.finditer(line)), line)
        for line in ('for ok in ("python", "python3", "python3.12", "python3.9"):', "Python 3.10 or later", "Python 3.90", "python_version < '3.10'"):
            self.assertFalse(any("3.9" in found.group(0) for found in PYTHON_FLOOR_CLAIM.finditer(line)), line)

    def test_python_floor_is_3_10_everywhere(self):                             # plan 6, task 3: an author decision (the owner's answers and the spec name no floor)
        import doctor
        from unittest import mock
        for version, status in (((3, 9, 18, "final", 0), "fail"), ((3, 10, 0, "final", 0), "ok"), ((3, 12, 1, "final", 0), "ok")):
            with mock.patch.object(sys, "version_info", version):
                self.assertEqual(doctor._python_check()["status"], status, version)      # the doctor fails below 3.10 and passes from it
        with mock.patch.object(sys, "version_info", (3, 9, 18, "final", 0)):
            self.assertIn("3.10+ needed", doctor._python_check()["detail"])
        self.assertIn("Python 3.10 or later", README)
        self.assertEqual(len(re.findall(r"(?m)^Python 3\.\d+ or later", README)), 1)      # one statement of the floor
        claim = PYTHON_FLOOR_CLAIM
        seen: dict = {}
        skipped = {"test_release.py", "test_doctor.py"}                                  # these two spell the numbers below the floor on purpose, to test the refusal
        files = [PLUGIN / "README.md", PLUGIN / "CONNECTORS.md"] + [f for d in ("skills", "hooks", "agents", "tests") for f in sorted((PLUGIN / d).rglob("*"))
                                                                    if f.suffix in (".py", ".md", ".json", ".toml", ".yml", ".yaml", ".sh") and f.name not in skipped
                                                                    and "fixtures" not in f.parts and "__pycache__" not in f.parts]
        for f in files:
            for number, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                for found in claim.finditer(line):
                    if "3.9" in found.group(0) or "3, 9" in found.group(0) or "3,9" in found.group(0):
                        seen.setdefault("3.9", []).append("%s:%d" % (f.relative_to(PLUGIN), number))
        self.assertEqual(seen, {}, "a Python 3.9 claim is left: the floor is 3.10")
        # the documented 3.11+ statements are the tools' Python (the scanners), not the floor: the doctor's two lines, and nothing else in the scripts
        doctor_lines = (PLUGIN / "skills/deep-qa/scripts/doctor.py").read_text(encoding="utf-8").splitlines()
        eleven = [n for n, line in enumerate(doctor_lines, 1) if re.search(r"3\.11\+|\(3, 11\)", line)]
        self.assertEqual(len(eleven), 3, eleven)                                           # `_tools_python_check` (one line) and the offline Telegram capability (its docstring and its reason)
        self.assertIn("(3, 10)", (PLUGIN / "skills/deep-qa/scripts/doctor.py").read_text(encoding="utf-8"))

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

    def test_the_status_keeps_what_plan_3_and_plan_4_built_and_where_it_ran(self):
        status = README.split("## Status")[1].split("## The surfaces")[0]
        flat = " ".join(status.split())
        for stale in ("Pre-release 0.4.0", "Pre-release 0.3.0", "0.2.0", "none has run against a live target yet", "first job of plan 3", "Four surface skills"):
            self.assertNotIn(stale, flat, stale)
        self.assertIn("a Docker host with tool containers capped at 4 CPUs and 8 GB", flat)
        self.assertIn("demo apps", flat)
        for needle in ("ZAP", "Nuclei", "dalfox", "role matrix", "egress proxy"):
            self.assertIn(needle, flat, needle)
        for needle in ("`mobile-qa`", "`local-kvm`", "`remote-kvm`", "`mac-ssh`", "Namespace macOS", "Scaleway Elastic Metal", "each machine was deleted right after its tests",
                       "`local-kvm` was not run live", "Scaleway Mac mini lease is covered at unit level only"):
            self.assertIn(needle, flat, needle)

    def test_the_plan_table_gives_rented_machines_to_plan_4_and_the_remote_docker_host_session_to_plan_6(self):
        rows = {r.split("|")[1].strip(): r for r in README.split("What arrives with which plan:")[1].split("\n\n")[1].splitlines()
                if r.startswith("| ") and r.split("|")[1].strip().isdigit()}
        self.assertEqual(sorted(rows), ["3", "4", "5", "6"])
        self.assertTrue(rows["3"].split("|")[2].strip().startswith("Done in 0.3.0"))
        self.assertTrue(rows["4"].split("|")[2].strip().startswith("Done in 0.4.0"))                    # plan 4 shipped in the version before this one
        self.assertTrue(rows["5"].split("|")[2].strip().startswith("Done in 0.5.0"))                    # plan 5 shipped in the version before this one
        self.assertTrue(rows["6"].split("|")[2].strip().startswith("Done in this version"))            # plan 6 is delivered here (1.0.0)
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
        for needle in ("remote docker host", "five pilots", "calibrated", "strix"):
            self.assertIn(needle, six, needle)
        self.assertNotIn("rented", six)                                              # rented machines are plan 4 (`lease.py`)

    def test_the_owners_decisions_are_in_the_readme(self):
        self.assertIn("no sqlmap", FLAT_README.lower())
        self.assertRegex(FLAT_README, r"SQL injection is confirmed by running ZAP or Nuclei again on the one URL")
        self.assertRegex(FLAT_README, r"Strix and the LLM surfaces of the target are not part of 1\.0\.0")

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
                       "**A screenshot taken by hand cannot be scrubbed.**", "**Only `lease.py` rents machines;",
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

    def test_the_converted_agents_table_is_dated_by_the_conversion_run_that_made_it(self):     # the table is a record of one run, not a claim about the current version
        self.assertIn("A conversion run on 2026-12-25 into a scratch folder showed the table below (version 1.0.0, no errors; the report lists 44 dropped items and 2 warnings", FLAT_README)
        self.assertNotIn("A conversion run on 2026-12-16", FLAT_README)
        self.assertNotIn("(version 0.5.0", FLAT_README)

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
        for needle in ("the Inspector's npm `latest` tag is v2 today and `v1-latest` is the old line", "the conformance suite", "0.2.0", "no `--protocol-era` flag",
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

    # ---------------------------------------------------------------- Task 23 of plan 5: release prep for 0.5.0

    def status(self):
        return " ".join(README.split("## Status")[1].split("## The surfaces")[0].split())

    def pf31_rows(self):
        """The rows of the PF-31 tables of LEARNINGS (task 19 and task 20): item, state, answer."""
        rows = []
        for line in LEARNINGS.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if line.startswith("| ") and len(cells) == 3 and cells[1] and cells[0] not in ("Item", "---") and not cells[0].startswith("---"):
                rows.append(tuple(cells))
        return rows

    def test_the_status_says_what_plan_5_built_and_where_it_ran(self):
        flat = self.status()
        for stale in ("Pre-release", "plan 4 of 6", "plan 5 of 6"):
            self.assertNotIn(stale, flat, stale)
        for needle in ("Seven surface skills", "`mcp-qa`", "`cli-qa`", "`telegram-qa`", "the Inspector", "conformance suite", "`mcp-proxy`", "tui-test", "tmux", "bats", "Hypothesis",
                       "the relay", "FastMCP 4.2.9", "Go Cobra", "aiogram 3.34.0", "no open port", "seven things wrong", "two in the Telegram code"):
            self.assertIn(needle, flat, needle)
        self.assertIn("a Docker host with tool containers capped at 4 CPUs and 8 GB", flat)
        self.assertIn("are not rates over real projects", flat)
        self.assertIn("At that point nothing had run against a real MCP server, command-line program or bot of a project; the pilots of plan 6 did", flat)

    def test_the_status_names_the_pending_checks_of_the_pf_31_table_and_never_calls_them_passed(self):
        flat = self.status()
        rows = self.pf31_rows()
        self.assertGreater(len(rows), 30)                                                               # both tables were read
        credentials = [r for r in rows if r[1].startswith("parked: test DCs closed to new accounts (2026-12-17)") and "no account could be signed up" in r[2]]
        browser = [r for r in rows if r[1].startswith(("pending", "partly settled")) and ("browser" in r[2] or "a browser" in r[2] or "Chromium" in r[2])]
        self.assertTrue(credentials)                                                                    # the table says the test-DC class is parked ...
        self.assertTrue(browser)                                                                        # ... and the Mini App browser run
        for needle in ("**Pending, and never reported as passed:**", "other unverified checks of plan 5 (the Mini App browser run", "TypeScript MCP servers", "clap and urfave", "grammY and Telegraf",
                       "the 3.1 floor of tmux", "the PF-31 tables of `LEARNINGS.md`"):
            self.assertIn(needle, flat, needle)
        self.assertNotRegex(flat, r"(?i)test-DC class (passed|ran)")
        for row in rows:                                                                                # an item that needs the owner's credentials is never plainly settled
            if "no credentials" in row[2] and not row[1].startswith("pending"):
                self.assertIn("pending", row[1], row)                                                   # only a partly settled item may say so, naming what is pending

    def test_the_readme_and_learnings_name_no_driver_the_reader_cannot_get(self):
        for name, text in (("README.md", README), ("LEARNINGS.md", LEARNINGS)):
            low = text.lower()
            for word in ("another repository", "production-driver", "production driver"):
                self.assertNotIn(word, low, (name, word))
            for found in re.finditer(r"add-on|adapter", low):                                           # the 1.0.0 release names the maintainers' private add-on and adapter, and only as what the plugin does not carry
                self.assertIn("private ", low[max(0, found.start() - 8):found.end()], (name, low[max(0, found.start() - 60):found.end() + 60]))
        row = [r for r in self.pf31_rows() if r[0].startswith("TG 11")]
        self.assertEqual(len(row), 1)                                                                   # one row per TG section 11 item stays
        self.assertIn("out of scope for the public plugin", row[0][2])
        self.assertEqual([r for r in self.pf31_rows() if r[0].startswith("carry 530")], [])             # that row lives in the other repository
        self.assertNotIn("nothing in this version names", README.lower())

    def test_the_l1_timeout_is_2400_s_with_the_reason_in_the_manifest_and_m19_keeps_its_measurements_as_history(self):
        unit = TOML.split("[[unit]]")[1].split("[upstream]")[0]
        self.assertRegex(unit, r"(?m)^timeout = 2400$")
        self.assertIn("up to about 40 minutes on a loaded shared host", unit)                          # the comment line says why the limit is that high
        self.assertIn("689 seconds for 6,365 tests on a CI runner", unit)
        line = [l for l in self.lines_of("## 2026-12-16 — plan 5: the process rulings") if l.endswith("(M19).")][0]
        self.assertIn("**Superseded:** the timeout is 2400 s", line)
        self.assertIn("and 2400 s since the final review of plan 6", [l for l in LEARNINGS.splitlines() if l.startswith("- The `[[unit]]` timeout in `plugin-test.toml` is 900 s")][0])
        ci = LEARNINGS.split("### CI\n")[1].split("\n### ")[0]
        self.assertIn("The `[[unit]]` timeout of the plugin's own suite is 2400 s", ci)                                      # the 1200 s entry is marked, not left standing
        for needle in ("1200 s", "741 s for the default suite at a load of 28.4 before and 18.7 after", "735 s for the strict L1 run at a load of 23 to 28", "376 s at a load of 4.6 at `5fe978d0`",
                       "the 480 s goal of the default suite is a quiet-machine figure"):
            self.assertIn(needle, line, needle)
        self.assertNotIn("the controller", (README + LEARNINGS).lower().replace("the controller's", ""))              # no to-do for the controller in a public text
        self.assertNotIn("stays at 900 s", LEARNINGS)

    def test_the_old_900_s_timeout_line_is_marked_superseded_by_the_1200_s_one(self):                   # final fix wave B9: LEARNINGS marks a superseded line, it does not leave it standing
        old = [l for l in LEARNINGS.splitlines() if l.startswith("- The `[[unit]]` timeout in `plugin-test.toml` is 900 s")]
        self.assertEqual(len(old), 1)
        self.assertIn("**Superseded:**", old[0])
        self.assertIn("1200 s", old[0])
        for line in LEARNINGS.splitlines():                                                               # any other line that gives the timeout as 900 s says it is superseded too
            if re.search(r"timeout[^.\n]{0,60}\bis 900 s", line):
                self.assertIn("uperseded", line)

    def test_the_unproven_live_checks_are_named_in_the_what_works_bullets(self):
        works = README.split("What works now:")[1].split("**Where it ran live.**")[0]
        flat = " ".join(works.split())
        self.assertIn("an http target ran in the pilots, inside a remote session on a leased Docker host", flat)
        self.assertIn("the plugin's own test-DC accounts layer is parked, see the pending list below", flat)
        self.assertIn("a React Native app without Expo is unproven", FLAT_README)

    def test_the_plan_table_keeps_the_llm_surfaces_out_of_plan_5_and_names_them_as_not_part_of_1_0_0(self):
        rows = {r.split("|")[1].strip(): r.split("|")[2].strip() for r in README.split("What arrives with which plan:")[1].split("\n\n")[1].splitlines()
                if r.startswith("| ") and r.split("|")[1].strip().isdigit()}
        five = rows["5"]
        self.assertTrue(five.startswith("Done in 0.5.0"))
        for needle in ("MCP servers", "command-line", "terminal", "Telegram", "relay"):
            self.assertIn(needle, five, needle)
        for needle in ("LLM", "garak", "PyRIT", "promptfoo"):
            self.assertNotIn(needle, five, needle)
        six = rows["6"]
        for needle in ("Not part of 1.0.0: the LLM surfaces of the target (garak, PyRIT, promptfoo)", "remote Docker host", "five pilots", "Strix"):      # the LLM surfaces left plan 6 and the release
            self.assertIn(needle, six, needle)

    def test_the_surfaces_table_has_the_mcp_cli_and_telegram_rows(self):
        table = README.split("## The surfaces")[1].split("## How a run goes")[0]
        rows = {line.split("|")[2].strip(): line for line in table.splitlines() if line.startswith("| ") and len(line.split("|")) > 4}
        for skill in ("`mcp-qa`", "`cli-qa`", "`telegram-qa`"):
            self.assertIn(skill, rows, skill)
        self.assertRegex(rows["`mcp-qa`"], r"^\| MCP server \|")
        self.assertRegex(rows["`cli-qa`"], r"^\| CLI and terminal UI \|")
        self.assertRegex(rows["`telegram-qa`"], r"^\| Telegram \|")
        for skill, needles in (("`mcp-qa`", ("Inspector", "conformance", "description lint", "`mcp-proxy`", "runner")),
                               ("`cli-qa`", ("`tui-test`", "tmux", "bats", "Hypothesis", "runner", "`--network none`")),
                               ("`telegram-qa`", ("offline", "`~~tg-user`", "relay", "initData", "Mini App", "Telethon", "aiogram"))):
            for needle in needles:
                self.assertIn(needle, rows[skill], (skill, needle))

    def test_every_lock_entry_has_a_readme_row_with_its_licence_and_an_upstream_or_a_checklist_line(self):
        checklist = self.checklist().lower()
        aliases = {"python-slim": "python:3.12-slim", "debian-slim": "debian:trixie-slim"}
        for name, entry in provision.load_lock()["tools"].items():
            self.assertRegex(README, r"(?m)^\|\s*`%s`[^|]*\|[^|]*\|\s*[^|]*%s[^|]*\|" % (re.escape(name), re.escape(entry["license"])), name)
            up = entry["upstream"]
            if up is None:
                self.assertIn(aliases.get(name, name).lower(), checklist, name)
            else:
                self.assertIn('id = "%s"' % up["id"], TOML, name)
                self.assertIn('pinned = "%s"' % up["pinned"], TOML, name)
        lock = provision.load_lock()["tools"]
        for tool, package in (("inspector", "@modelcontextprotocol/inspector"), ("mcp-proxy", "mcp-proxy")):   # the npm packages of modelcontextprotocol/inspector and punkpeye/mcp-proxy
            block = '[[upstream.source]]\nkind = "npm"\nid = "%s"\npinned = "%s"' % (package, lock[tool]["version"])
            self.assertEqual(TOML.count(block), 1, tool)                                                      # the toml's own source fields, not a word somewhere
            self.assertEqual(lock[tool]["upstream"], {"kind": "npm", "id": package, "pinned": lock[tool]["version"]}, tool)

    def test_the_upstream_sources_were_reviewed_on_the_release_day(self):
        self.assertGreaterEqual(re.search(r"(?m)^reviewed = (\d{4}-\d{2}-\d{2})$", TOML).group(1), "2026-12-25")      # a later refresh moves the date on
        for source in ("@modelcontextprotocol/inspector", "mcp-proxy", "microsoft/tui-test", "bats-core/bats-core", "bats-core/bats-support", "bats-core/bats-assert", "@tma.js/sdk",
                       "@tma.js/init-data-node"):
            self.assertIn('id = "%s"' % source, TOML, source)
        self.assertRegex(TOML, r'(?m)^kind = "pypi"\nid = "telethon"\npinned = "1\.46\.0"$')            # the archived GitHub repository is not a source; PyPI is

    PLAN5_PROCESS_PINS = [
        "pre-flight scan", "importer shapes only", "`assert_linear` warms the subject", "names the model that made it", "opens no port", "recorded as pending and never retried",
        "were not supplied on 2026-12-16", "knows no driver beyond the `~~tg-user` contract of `CONNECTORS.md` (M8)", "moved to plan 6", "Atheris is not provisioned", "host's own Node is never used",
        "with `mcp-proxy --host 127.0.0.1`", "Cisco `mcp-scanner`", "Go fuzzing needs a vendored copy", "none is `exploit`", "can only pass is replaced", "may be read by an LLM agent",
        "reads Cobra, pflag and mousetrap", "80% of the old 900 s"]
    PLAN5_TASK_PINS = [
        "`hidden_format`", "never run as uid 0", "run-owned 0700 folder", "`provision._ENV_VALUE_RE`", "may not start with `-` or `.`", "`up --upstream modern`",
        "never reads as complete or clean", "500 high-severity", "`auth-boundary` is `not_run`", "`mcp_baseline.py accept", "`minimized` is a label", "`stack-trace` fires only",
        "`cli_cmd.py regress`", "one table that the creators", "`/bot<token>/test/<method>`", "`tg_http.py exec`", "two repeated-user strings", "`BotFullInfo`",
        "`tg_accounts.py provision`", "`tg_purge.py`", "`telegram-web-app.js`", "a `sleep`", "`skipped_bridge`", "floors of `tmux` and `tui-test`", "`unpack`", "production helper",
        "findings.STATIC_ORACLES"]

    def lines_of(self, heading):
        section = LEARNINGS.split(heading)[1].split("\n## ")[0]
        return [line for line in section.splitlines() if line.startswith("- ")]

    def test_the_plan_5_learnings_carry_one_pin_per_line_at_most_700_characters(self):
        lines = self.lines_of("## 2026-12-16 — plan 5: the process rulings")
        self.assertEqual(len(lines), len(self.PLAN5_PROCESS_PINS))
        for number, line in enumerate(lines, 1):
            self.assertTrue(line.endswith("(M%d)." % number), line[-20:])                                  # numbered in order
        for pin in self.PLAN5_PROCESS_PINS:
            self.assertEqual(len([line for line in lines if pin in line]), 1, pin)
        tasks = self.lines_of("## 2026-12-16 — plan 5: task rulings that changed behaviour")
        self.assertEqual(len(tasks), len(self.PLAN5_TASK_PINS))                                              # one line each, none extra
        for pin in self.PLAN5_TASK_PINS:
            self.assertEqual(len([line for line in tasks if pin in line]), 1, pin)
        for line in lines + tasks:
            self.assertLessEqual(len(line), 700, line[:70])
            self.assertEqual(len([pin for pin in self.PLAN5_PROCESS_PINS + self.PLAN5_TASK_PINS if pin in line]), 1, line[:70])

    def test_the_expo_release_claims_say_it_ran_and_passed_at_15967a64(self):                  # CARRY5 H1: README, building.md and LEARNINGS said it had not run
        building = " ".join((PLUGIN / "skills/mobile-qa/references/building.md").read_text(encoding="utf-8").split())
        for text in (FLAT_README, building, " ".join(LEARNINGS.split())):
            for stale in ("has not yet been installed and launched", "Not yet proven live", "and has not run", "its live class is written and has not run"):
                self.assertNotIn(stale, text, stale)
        for text, needle in ((FLAT_README, "the Expo build ran live and passed on a leased machine"),
                             (building, "**Proven live, for one case:**"),
                             (building, "`15967a64`"),
                             (" ".join(LEARNINGS.split()), "ran and passed at `15967a64` on one short lease")):
            self.assertIn(needle, text, needle)
        for text in (FLAT_README, building):
            for needle in ("`assembleRelease`", "513 s", "No script URL provided"):
                self.assertIn(needle, text, needle)
            self.assertIn("unproven", text)                                                              # one SDK and one template: the rest is not claimed

    def test_the_frida_line_says_the_pilots(self):                                                       # CARRY5 H7: plan 5 did not take it
        line = [l for l in LEARNINGS.splitlines() if l.startswith("- Deferred, with the cost if wrong in the plan:")]
        self.assertEqual(len(line), 1)
        self.assertIn("Frida (the pilots)", line[0])
        self.assertNotIn("plan 5 or the pilots", LEARNINGS)

    def test_residual_risks_of_the_relay_the_bridge_and_the_runner_are_listed(self):
        text = " ".join(README.split("### Residual risks")[1].split("\n## ")[0].split())
        for needle in ("**The MCP conformance suite's scenarios are fixture-bound.**", "`not_applicable`", "0.2.0",
                       "**The bridge hides what a server asks of its client.**", "elicitation, sampling and roots",
                       "**Probes and fuzz runs execute the target's code inside the runner.**", "A Python CLI fuzzed in-process shares the harness's process and scratch, so it can forge its own result",
                       "**The relay is the one container with a route out, and it says little.**", "`/bot<token>/test/<method>`", "three pinned test-DC addresses",
                       "the only container of the Telegram surface with a route out; the publisher and a staging session's egress proxy have one too",
                       "only for the token of the run's own test bot", "every other token is refused with a 403", "until a bot is set it refuses all",
                       "SOCKS listens on the relay's own address on the driver's network alone", "has no SOCKS listener to use",
                       "the bot that holds the run's own token can call any test-environment Bot API method as itself",
                       "**Telegram text is purged after the report.**", "`tg_purge.py`", "a screenshot of a chat or a chat export is the same case",
                       "**Telethon's upstream is archived on GitHub.**", "Codeberg", "**`tmux` is the image's own.**", "**The class of a fuzz run is declared by the agent.**",
                       "**MCP tools the plugin does not wrap.**", "through `mcp_cmd.py`"):
            self.assertIn(needle, text, needle)

    def test_the_env_examples_name_the_telegram_test_variables_and_no_value(self):
        env = (REPO / ".env.example").read_text(encoding="utf-8")
        section = env.split("# ── stack-deep-qa (optional, documented for reference) ───")[1].split("\n# ── ")[0]
        for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH", "TG_TEST_BOT_TOKEN"):
            self.assertRegex(section, r"(?m)^#.*\b%s\b" % name)
            self.assertNotRegex(env, r"(?m)^%s=\S" % name)                                              # a name and a placeholder, never a value
        phone = "DEEP_QA_" + "TG_PHONE"                                                                  # joined here: the variable belongs to the other repository
        self.assertNotIn(phone, env + README + LEARNINGS)

    def test_the_converted_agents_paragraph_names_the_three_new_skills(self):
        paragraph = FLAT_README.split("## Where each part runs")[1].split("| Part |")[0]
        for needle in ("2026-12-25", "`web-qa`", "`api-qa`", "`security-qa`", "`mobile-qa`", "`mcp-qa`", "`cli-qa`", "`telegram-qa`", "`deep-qa`", "`qa-guard`", "`examples`", "all ten skills", "arrived in all eleven",
                       "`qa_guard.py --help` started from every converted tree", "no final newline"):
            self.assertIn(needle, paragraph, needle)


class PlanSixRemoteSessionRelease(unittest.TestCase):                           # plan 6, task 8
    def test_the_readme_describes_the_remote_session_and_counts_eleven_sections(self):
        self.assertIn("The `deep-qa` skill has eleven sections:", README)
        self.assertEqual(len(re.findall(r"(?m)^## ", (PLUGIN / "skills/deep-qa/SKILL.md").read_text(encoding="utf-8"))), 11)         # the README counts what the skill has
        self.assertRegex(README, r"(?m)^6\. \*\*Remote session\*\*")
        for needle in ("`lease.py create --purpose docker-host`", "`remote.py`", "this server opens no port", "`docker_host`", "`no_open_port`",
                       "the remote login shell must be bash", "nothing of ours is left on either machine", "`publish.refuse_remote_engine`"):
            self.assertIn(needle, FLAT_README)
        self.assertIn("thirteen ordered steps", FLAT_README)                    # the Run steps are not renumbered

    def test_the_doctor_rows_of_the_remote_session_are_documented(self):
        import doctor
        for row in ("docker_host", "no_open_port"):
            self.assertIn(row, doctor.CHECK_IDS)
            self.assertIn("`%s`" % row, FLAT_README)
        self.assertIn(doctor.TELEGRAM_OFFLINE, " ".join((PLUGIN / "skills/examples/references/scenarios/first-run.md").read_text(encoding="utf-8").split()))
        self.assertNotIn("test-DC layer needs", FLAT_README)


class PlanSixCalibration(unittest.TestCase):                                    # plan 6, task 16: the LEARNINGS table and the code say the same numbers
    SECTION = LEARNINGS.split("## 2026-12-25 — calibration of the start limits on five pilots")[1].split("\n## ")[0]

    def rows(self):
        out = {}
        for line in self.SECTION.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("|") else []
            if len(cells) == 4 and cells[0] not in ("Default", "---"):
                out[cells[0]] = cells[1:]
        return out

    def test_there_is_one_row_for_every_default_the_pilots_measured_or_left(self):
        rows = self.rows()
        for default in ("`state.SURFACE_LIMITS` web actions", "`state.SURFACE_LIMITS` api actions", "`state.SURFACE_LIMITS` mcp actions", "`state.SURFACE_LIMITS` security actions",
                        "`state.SURFACE_LIMITS` android, ios, cli, telegram actions", "token budgets (`state.MODES`, per-surface tokens)",
                        "`scope.SANDBOX_RPS`, `SANDBOX_BURST` (the scope draft's rate)", "`zap_cmd.DEFAULT_MINUTES[\"full\"]`", "`nuclei_cmd.DEFAULT_MINUTES`", "stage timeouts", "doctor hints"):
            self.assertIn(default, rows)
        self.assertEqual(len(rows), 11)
        for old, new, evidence in rows.values():
            self.assertTrue(old and new and evidence)
        self.assertEqual(rows["stage timeouts"][1], "none added")
        self.assertIn("no stage timeout exists", rows["stage timeouts"][2])
        self.assertIn("no pilot measured a value behind a hint", rows["doctor hints"][2])

    def test_the_new_values_in_the_table_are_the_ones_in_the_code(self):
        import nuclei_cmd
        import scope
        import state
        import zap_cmd
        rows = self.rows()
        for surface in ("web", "api", "mcp", "security"):
            row = rows["`state.SURFACE_LIMITS` %s actions" % surface]
            self.assertEqual(int(row[1]), state.SURFACE_LIMITS[surface]["actions"], surface)
        self.assertEqual([int(n) for n in rows["`state.SURFACE_LIMITS` android, ios, cli, telegram actions"][0].split(", ")],
                         [state.SURFACE_LIMITS[s]["actions"] for s in ("android", "ios", "cli", "telegram")])
        self.assertEqual(int(rows["`zap_cmd.DEFAULT_MINUTES[\"full\"]`"][1]), zap_cmd.DEFAULT_MINUTES["full"])
        self.assertEqual(int(rows["`zap_cmd.DEFAULT_MINUTES[\"full\"]`"][0]), 30)
        self.assertEqual(int(rows["`nuclei_cmd.DEFAULT_MINUTES`"][0]), nuclei_cmd.DEFAULT_MINUTES)
        self.assertEqual(rows["`scope.SANDBOX_RPS`, `SANDBOX_BURST` (the scope draft's rate)"][0], "%d, %d" % (scope.SANDBOX_RPS, scope.SANDBOX_BURST))
        for name in ("token budgets (`state.MODES`, per-surface tokens)", "`scope.SANDBOX_RPS`, `SANDBOX_BURST` (the scope draft's rate)", "`nuclei_cmd.DEFAULT_MINUTES`", "doctor hints"):
            self.assertEqual(rows[name][1], "unchanged", name)

    def test_the_section_names_no_pilot(self):
        self.assertNotRegex(self.SECTION, r"\bP[1-5]\b")


class PlanSixRelease(unittest.TestCase):                                        # plan 6, task 17: the release prep for 1.0.0
    COPYLEFT = re.compile(r"(?<![A-Za-z])(?:AGPL|GPL|LGPL|SSPL|BUSL|FSL)")      # a licence that names one of these runs only outside the tree
    SHA256 = re.compile(r"[0-9a-f]{64}")
    OUTSIDE = "separate process or container"
    GATES = ("Findings with evidence", "A clean audit per pilot", "The generated tests without an LLM", "iOS live", "No lease left")
    GATES_HEADING = "## 2026-12-25 — the release gates of the spec, recorded"
    FIX_HEADING = "## 2026-12-25 — plan 6 fix lanes: what the pilots changed"
    FINAL_HEADING = "## 2026-12-25 — the final review of plan 6: what it found and what changed"
    MARKERS = ("__GATEFIX__", "__L2__")                                         # the two evidence lines that were pending are written: neither marker may stand any more

    def manifest(self):
        return json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))

    def market(self):
        return next(p for p in json.loads((REPO / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"] if p["name"] == "stack-deep-qa")

    def test_versions_agree(self):
        version = self.manifest()["version"]
        self.assertRegex(version, r"^1\.\d+\.\d+$")
        self.assertEqual({version, self.market()["version"], report.TOOL_VERSION}, {version})
        self.assertEqual(re.findall(r"(?m)^Release (\d+\.\d+\.\d+)", README.split("## Status")[1]), [version])    # the status line says the same version

    def test_descriptions_say_what_exists_and_no_plan_is_pending(self):
        manifest, market = self.manifest(), self.market()
        self.assertEqual(market["description"], manifest["description"])
        text = manifest["description"]
        for needle in ("web", "Android", "APIs", "security", "iOS", "simulator when a Mac is available, static otherwise", "MCP servers", "command-line", "terminal", "Telegram bots",
                       "offline layers", "stdlib guard", "plain regression tests", "remote session on a leased Docker host"):
            self.assertIn(needle, text, needle)
        for pending in ("planned", "pending", "coming", "wait for", "waits for", "will ", "later", "not yet"):
            self.assertNotIn(pending, text.lower(), pending)
        self.assertNotRegex(text, r"(?i)\bplan \d")
        self.assertNotIn("test environment", text)                                                         # live Telegram is not promised
        self.assertLessEqual(len(text), 1024)                                                              # the converter's description limit

    def licence_rows(self):
        table = README.split("### Pinned tools and licences")[1].split("\nCopyleft and source-available licences")[0]
        rows = {}
        for line in table.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            found = re.match(r"^`([a-z0-9-]+)`", cells[0]) if line.startswith("| `") and len(cells) >= 4 else None
            if found:
                rows[found.group(1)] = cells
        return rows

    def runs_outside_the_tree(self, name, entry):
        """True when a pin is fetched at run time and checked: an image by digest, a release archive by sha256, a Python tool by hash-pinned requirements."""
        source = entry["source"]
        if source == "docker":
            return bool(entry.get("image")) and bool(re.fullmatch(r"sha256:" + self.SHA256.pattern, entry.get("digest", "")))
        if source == "release":
            assets = entry.get("assets") or {}
            return bool(assets) and all(str(a.get("url", "")).startswith("https://") and self.SHA256.fullmatch(str(a.get("sha256", ""))) for a in assets.values())
        if source == "pypi":
            requirements = (PLUGIN / "skills/deep-qa" / entry["requirements"]).read_text(encoding="utf-8")
            stanzas = re.split(r"(?m)^(?=\S)", requirements)
            stanzas = [x for x in stanzas if x.strip() and not x.lstrip().startswith("#")]
            return bool(stanzas) and all("--hash=sha256:" in x for x in stanzas)
        return False

    def test_the_run_time_download_rule_judges_a_planted_pin(self):                                       # the rule is a real check: it refuses what is not a checked download
        good = {"source": "docker", "image": "ghcr.io/example/tool", "digest": "sha256:" + "a" * 64}
        self.assertTrue(self.runs_outside_the_tree("x", good))
        self.assertFalse(self.runs_outside_the_tree("x", dict(good, digest="sha256:abc")))
        self.assertFalse(self.runs_outside_the_tree("x", {"source": "npm", "license": "GPL-3.0"}))
        self.assertFalse(self.runs_outside_the_tree("x", {"source": "release", "assets": {"linux": {"url": "http://example.test/x", "sha256": "b" * 64}}}))
        self.assertFalse(self.runs_outside_the_tree("x", {"source": "release", "assets": {"linux": {"url": "https://example.test/x", "sha256": "short"}}}))
        for licence in ("AGPL-3.0", "GPL-2.0-or-later", "LGPL-2.1", "GPL-2.0 with Classpath Exception", "SSPL-1.0", "BUSL-1.1", "FSL-1.1-MIT"):
            self.assertRegex(licence, self.COPYLEFT, licence)
        for licence in ("MIT", "Apache-2.0, MPL-2.0", "DFSG-free (mixed licences)", "Android SDK License Agreement", "BSD-3-Clause", "0BSD", "CC0-1.0", "PSF-2.0"):
            self.assertNotRegex(licence, self.COPYLEFT, licence)

    def test_every_pin_has_a_licence_row_and_copyleft_pins_run_only_outside_the_tree(self):
        lock = provision.load_lock()["tools"]
        rows = self.licence_rows()
        self.assertEqual(sorted(set(lock) - set(rows)), [], "a pin without a row of the licence table")
        self.assertEqual(sorted(set(rows) - set(lock)), [], "a row of the licence table without a pin")
        copyleft = []
        for name, entry in lock.items():
            self.assertEqual(rows[name][2], entry["license"], name)                                       # the row spells the licence as the lock does
            if self.COPYLEFT.search(entry["license"]):
                copyleft.append(name)
                self.assertTrue(self.runs_outside_the_tree(name, entry), name)                            # a checked run-time download
                self.assertIn(self.OUTSIDE, " ".join(rows[name]), name)                                   # and the row says so
        self.assertEqual(sorted(copyleft), sorted(["mobsf", "mobsfscan", "opengrep", "squid", "temurin-jdk", "trufflehog"]))   # a new copyleft pin is a decision: name it here
        self.assertIn("Copyleft and source-available licences (AGPL, GPL, LGPL, SSPL, BUSL, FSL) are allowed only as a separate process or container downloaded at run time, "
                      "never in the tree and never in the mirrors.", FLAT_README)

    def test_the_tree_holds_no_binary_and_no_vendored_copyleft_source(self):
        magics = (b"\x7fELF", b"MZ", b"PK\x03\x04", b"\x1f\x8b", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"!<arch>")
        texts = [re.compile(p) for p in (r"GNU (Affero |Lesser |Library )?General Public License", r"Server Side Public License", r"Business Source License", r"Functional Source License")]
        seen = 0
        for path in sorted(PLUGIN.rglob("*")):
            relative = path.relative_to(PLUGIN)
            if not path.is_file() or "__pycache__" in relative.parts or relative.as_posix() == "tests/test_release.py":    # this file spells the licence names it looks for
                continue
            seen += 1
            self.assertFalse({"vendor", "node_modules", "third_party", "site-packages", ".venv"} & set(relative.parts), str(relative))
            head = path.read_bytes()[:8192]
            self.assertFalse(any(head.startswith(m) for m in magics) or b"\0" in head, "binary file: %s" % relative)
            text = head.decode("utf-8", "replace")
            for pattern in texts:
                self.assertIsNone(pattern.search(text), "copyleft licence text in %s" % relative)
            if relative.parts[:3] == ("skills", "deep-qa", "assets") and relative.parts[3] in ("npm", "pypi"):
                self.assertTrue(path.name in ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", ".npmrc") or path.suffix == ".txt", str(relative))   # lockfiles and requirements only
        self.assertGreater(seen, 500)                                                                      # the walk read the tree

    def section(self, heading):
        self.assertEqual(LEARNINGS.count(heading), 1, heading)
        return LEARNINGS.split(heading)[1].split("\n## ")[0]

    def test_the_release_gates_of_spec_12_are_recorded(self):
        gates = self.section(self.GATES_HEADING)
        facts = {"Findings with evidence": ("15 new findings", "43", "20", "37", "48", "evidence", "owner's folder"),
                 "A clean audit per pilot": ("`pilot.py audit`", "12 runs", "five pilots", "clean", "1,091 entries"),
                 "The generated tests without an LLM": ("no LLM", "156 of 156", "94 of 96", "134 Hurl files", "22 Playwright specs", "fresh rented Docker host",
                                                        "159 of 159", "97 of 98", "spec_files", "exits 0", "134 of 134", "83 of 83", "`--mcp-server MODULE:FACTORY()`"),
                 "iOS live": ("rented Apple-silicon Mac", "Xcode", "5 of 6 flows", "simulator"),
                 "No lease left": ("deletion timer", "`lease.py sweep`", "no machine", "none unvouched, lost or unproven")}
        self.assertEqual(re.findall(r"(?m)^### (.+)$", gates)[:5], list(self.GATES))                       # one subsection per gate, in the spec's order
        for gate in self.GATES:
            body = gates.split("### " + gate + "\n")[1].split("\n### ")[0]
            lines = [l for l in body.splitlines() if l.startswith("- ")]
            self.assertGreaterEqual(len(lines), 1, gate)
            for needle in facts[gate]:
                self.assertIn(needle, " ".join(body.split()), (gate, needle))
        for marker in self.MARKERS:                                                                         # both evidence lines arrived: no marker stands in the file
            self.assertEqual(LEARNINGS.count(marker), 0, marker)
        for heading in ("L2 (advisory)", "CI"):
            self.assertIn("### " + heading + "\n", gates)
        l2 = " ".join(gates.split("### L2 (advisory)\n")[1].split("\n### ")[0].split())
        for needle in ("13 of 152", "2 of 152", "52 of 56", "34 of 56", "0.33", "advisory", "56 quality cases", "eight skill descriptions", "`--json`", "`--state-dir`"):
            self.assertIn(needle, l2, needle)
        self.assertTrue(all(l.startswith("- ") for l in gates.split("### L2 (advisory)\n")[1].split("\n### ")[0].strip().splitlines()))
        self.assertNotRegex(gates, r"(?i)\b(production|prod)[ -]?(secret|token)")

    def test_the_learnings_end_with_the_pilot_records_the_fix_lane_section_and_the_gates_in_that_order(self):
        order = [LEARNINGS.index(h) for h in ("## 2026-12-25 — calibration of the start limits on five pilots", "## 2026-12-25 — pilot P2:", "## 2026-12-25 — pilot P3:", "## 2026-12-25 — pilot P4:",
                                             "## 2026-12-25 — pilot P5:", self.FIX_HEADING, self.FINAL_HEADING, self.GATES_HEADING)]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(re.findall(r"(?m)^## ", LEARNINGS[order[0]:order[-1]])), 7)                     # nothing else sits between them
        later = re.findall(r"(?m)^## (\d{4}-\d{2}-\d{2})", LEARNINGS[order[-1]:])[1:]
        self.assertTrue(all(date > "2026-12-25" for date in later), later)                                  # after the gates only what came after the release
        self.assertIn("## 2026-12-22 — pilot P1:", LEARNINGS)                                              # P1's record was already there

    def test_the_fix_lane_section_says_what_a_user_sees_per_surface_and_names_no_pilot(self):
        text = self.section(self.FIX_HEADING)
        flat = " ".join(text.split())
        for part in ("Guard and hook", "Remote session and leases", "Provisioning and the sandbox", "Web", "API", "Security", "Mobile", "MCP", "CLI", "Telegram", "Findings and the report", "Codify"):
            self.assertRegex(text, r"(?m)^- \*\*%s[^*]*\*\*" % re.escape(part), part)
        for needle in ("`playwright.deep-qa.config.ts`", "`deep-qa/RUNNING.md`", "a file that holds a real secret is left out and listed", "`--mcp-server`", "`module:function()`",
                       "`--no-build`", "sandbox.py logs --service", "restart --service", "`findings.py update`", "--signing adhoc", "--exclude-operation"):
            self.assertIn(needle, flat, needle)
        self.assertNotRegex(text, r"\bP[1-5]\b")
        self.assertNotRegex(text, r"(?i)https?://|\b\d{1,3}(\.\d{1,3}){3}\b")                              # no host, no address

    def test_the_final_review_section_says_what_a_user_sees_per_area_and_lists_what_is_left_for_after_1_0_0(self):
        text = self.section(self.FINAL_HEADING)
        flat = " ".join(text.split())
        body, left = text.split("### Left for after 1.0.0\n")
        for part in ("Web", "API and security scans", "Remote session and leases", "Guard and masker", "Mobile, MCP and Telegram", "Codify and findings", "Skill descriptions and L2"):
            self.assertRegex(body, r"(?m)^- \*\*%s\*\* — " % re.escape(part), part)
        for needle in ("`pw_project.py test`", "`DEEP_QA_DATA_<NAME>`", "`pw_project.py init`", "`network.har`", "`spec_files`", "`build_app.py --build-var`", "`--ignore-scripts`", "`mcp_results.scored_checks`",
                       "`envfile.refused`", "`exec --with-secrets`", "`--from-env NAME`", "`left_out_unknown`", "`masking.IDENTIFIER_FIELDS`", "-----BEGIN PGP PRIVATE KEY BLOCK-----", "`IMPORTER_PATHS`",
                       "`core.hooksPath=/dev/null`", "`--no-verify`", "`api/hurl/<n>/in/<name>`", "`findings.py update`", "`findings.py evidence`", "`stale_groups_skipped`"):
            self.assertIn(needle, flat, needle)
        items = [l for l in left.splitlines() if l.startswith("- ")]
        self.assertEqual(len(items), len([l for l in left.splitlines() if l.strip()]))                      # one line each, nothing else in the subsection
        for needle in ("Playwright inside the pinned runner container", "`remote.py push --allow-env-file`", "`remote.py authorize-hop`", "`Origin:`", "`tools.py`", "`--mcp-server MODULE:OBJECT`",
                       "`importkit.mask_string`", "`api_cmd.py login --all`", "digest", "`--json`", "`--state-dir`",
                       "stays opt-out, not opt-in", "`--ignore-pnpmfile`", "scratch `HOME`",                                                   # the docs-final review's mobile note
                       "`name@domain`", "`0x7f000001`", "only the first origin of a value is",                                                  # parked and residual-lane items: one line each
                       "A lowercase-hex or single-case key", "comments included", "assets of the plugin that runs it", "`pw_project._sha256_file`", "before the first attempt", "git filter and diff drivers",
                       "`*.spec.*` helper", "`scope.yml` as it stands on disk", "`sandbox.py mail --save-link`", "`execute()`", "a 4-digit PIN", "does not parse", "Namespace Mac", "must be created again"):
            self.assertTrue(any(needle in item for item in items), needle)
        self.assertEqual(len([l for l in body.splitlines() if l.startswith("- **Web")]), 2)                  # the Web bullet is two bullets of their own
        for line in body.splitlines():
            if line.startswith("- **Web"):
                self.assertLess(len(line.split()), 200, line[:40])
        for needle in ("`ftp://host:/x`", "`https:host`", "`https:/host`", "`\"value\":`", "`macssh.py hop_down`", "the lease's key file does not vouch for it", "`device.py --backend mac-ssh`",
                       "`device.py --backend remote-kvm --lease`", "refuses one below any `.git` folder", "an issued-format literal (kind: GitHub token)",
                       "the assets of the plugin that runs it", "`server` or `mcp` as a word part", "and is not covered"):
            self.assertIn(needle, flat, needle)                                                                  # each residual lane's release notes are in the per-area bullets
        self.assertNotRegex(text, r"\bP[1-5]\b")
        self.assertNotRegex(text, r"(?i)https?://|\b\d{1,3}(\.\d{1,3}){3}\b")                              # no host, no address

    def test_the_reference_sentences_that_the_final_fix_wave_made_stale_say_what_the_code_does(self):
        skills = PLUGIN / "skills"

        def flat(path):
            return " ".join((skills / path).read_text(encoding="utf-8").split())
        scenario = flat("examples/references/scenarios/web-and-api-run.md")                                  # codify takes a Hurl file only from the run's kept copy
        self.assertIn('"src": "api/hurl/1/in/orders-list.hurl"', scenario)
        self.assertNotIn("api/flows/orders-list.hurl", scenario)
        self.assertIn("refused when that copy is missing, a link or too big", scenario)
        self.assertIn("carries positive `tokens`", flat("deep-qa/references/pilots.md"))                       # the run state counts a positive number only
        self.assertNotIn("any ledger entry carries `tokens`", flat("deep-qa/references/pilots.md"))
        findings = flat("deep-qa/references/findings-format.md")
        for needle in ("`nothing to change`", "`evidence-copy.lock`", "above 256 KiB takes noticeable time", "on standard error before it starts"):
            self.assertIn(needle, findings, needle)
        conformance = flat("mcp-qa/references/conformance.md")
        for needle in ("one per scenario whose own `wire-schema-harness-error` check failed", "`mcp_results.scored_checks`", "the lifecycle check was refused with 401"):
            self.assertIn(needle, conformance, needle)
        self.assertNotIn("(the suite's own wire check failed)", conformance)
        confirmation = flat("security-qa/references/confirmation.md")
        self.assertIn("Strix is not part of 1.0.0", confirmation)
        self.assertNotIn("Strix waits for the pilots", confirmation)
        for path in ("examples/references/scenarios/web-and-api-run.md", "deep-qa/references/findings-format.md", "mcp-qa/references/conformance.md", "security-qa/references/confirmation.md"):
            self.assertNotRegex((skills / path).read_text(encoding="utf-8"), r"\bP[1-5]\b", path)           # no pilot label in a reference

    def test_the_readme_pending_list_is_the_follow_ups_that_stay_open_one_line_each(self):
        status = README.split("## Status")[1].split("## The surfaces")[0]
        block = status.split("**Pending, and never reported as passed:**")[1].split("\n\n", 2)
        items = [l for l in block[1].splitlines() if l.startswith("- ")]
        self.assertEqual(len(items), 7, items)
        for item, needle in zip(items, ("real Telegram user", "ZAP", "one base URL per run", "rate limit (HTTP 429)", "on a fresh stack", "has no CI", "L2 behaviour checks")):
            self.assertIn(needle, item)
            self.assertNotIn("\n", item)
        self.assertNotRegex(" ".join(items).lower(), r"\bp[1-5]\b|pilot [a-z]")                            # generic words only

    def test_the_status_says_the_release_and_what_it_rests_on(self):
        status = " ".join(README.split("## Status")[1].split("## The surfaces")[0].split())
        for needle in ("Release " + self.manifest()["version"], "all six plans are built", "five pilots ran on real projects on rented machines", "the release gates of the spec are recorded in `LEARNINGS.md`",
                       "its offline layers", "private adapter", "the live layer is not released"):
            self.assertIn(needle, status, needle)
        self.assertNotIn("Not in the catalogue", status)
        self.assertNotIn("not to be merged", status.lower())
        risks = " ".join(README.split("### Residual risks")[1].split("\n## ")[0].split())
        for risk in ("runs on a machine you rent", "deleted by its own deadline timer", "generated tests need the run's variables"):
            self.assertIn(risk, risks, risk)
        for risk in ("executes the spec as Node on the host that drives the run", "a lint for honest mistakes, not a boundary", "tested in a session on a rented Docker host",   # the final review's residual risks
                     "does not stop a committed package-manager hook file", "`.pnpmfile.cjs`", "Build a repository you do not trust on a lease", "The chain is not keyed",
                     "complete and consistent, not authentic", "trusts the leased host's key on first use", "`remote.py authorize-hop`", "`remote.py push --allow-env-file`",
                     "descriptor word", "Hurl captures are hidden by default", "vouched for by the state home"):
            self.assertIn(risk, risks, risk)
        for risk in ("every string that follows a `\"value\":` key", "reads every line, comments included", "equal the assets of the plugin that runs it", "has the fixture, the policy and the specs that need them refused",   # the residual lanes' limits
                     "Every path that reaches a leased machine by address", "(`device.py --backend remote-kvm --lease`)", "The Namespace Mac has no key file", "A Scaleway Mac leased before 1.0.0 has no address in its key file and must be created again",
                     "refuses a file below any `.git` folder", "`https:host`", "`0x7f000001`"):
            self.assertIn(risk, risks, risk)
        self.assertEqual(risks.count("The value scrub matches exact strings"), 1)                                  # an existing bullet is extended, not repeated
        flat = FLAT_README
        for sentence in ("identifier fields (`username`, `user`, `login`, `email`, `account`) stay visible unless their value is shaped like a credential",   # the masker hides role and target secrets by value, not usernames
                         "`masking.IDENTIFIER_FIELDS`", "port-less `url` scope line of the `http` scheme does not cover it", "`--from-env NAME`", "(`spec_files`)", "runs every git command with the project's hooks off"):
            self.assertIn(sentence, flat, sentence)
        self.assertNotRegex(flat, r"values of the roles' variables and of the (?:targets' )?ownership tokens are")        # the false form of the masker sentences is gone
