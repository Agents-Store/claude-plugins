"""The three subagents the orchestrator dispatches: explorer, verifier and triager."""
from __future__ import annotations

import json
import pathlib
import re

from helpers import *  # noqa: F401,F403

TOOLS = {"explorer": {"Bash", "Read", "Grep", "Glob", "Write", "Edit"},
         "verifier": {"Bash", "Read", "Grep", "Glob"},
         "triager": {"Bash", "Read", "Grep", "Glob"}}
SECTIONS = ("## Input", "## Skills", "## Rules", "## Return")


def frontmatter(path):
    """Single-line `key: value` pairs and one `description: |` block; nothing else is allowed."""
    text = path.read_text(encoding="utf-8")
    head, sep, body = text[4:].partition("\n---\n")
    if not text.startswith("---\n") or not sep:
        raise AssertionError("%s has no frontmatter" % path.name)
    meta, block = {}, None
    for line in head.splitlines():
        if block is not None and (line.startswith("  ") or not line):
            meta[block] += line[2:] + "\n"
            continue
        key, colon, value = line.partition(":")
        if not colon or not re.fullmatch(r"[a-z]+", key):
            raise AssertionError("%s: bad frontmatter line %r" % (path.name, line))
        block = key if value.strip() == "|" else None
        meta[key] = "" if block else value.strip()
    return meta, body


def body_of(name):
    return (AGENTS / (name + ".md")).read_text(encoding="utf-8")


class Agents(unittest.TestCase):
    def test_every_agent_has_valid_frontmatter(self):
        self.assertEqual(sorted(p.stem for p in AGENTS.glob("*.md")), sorted(TOOLS))
        for name, tools in TOOLS.items():
            meta, body = frontmatter(AGENTS / (name + ".md"))
            self.assertEqual(meta["name"], name)
            self.assertNotIn("model", meta)
            self.assertEqual({t.strip() for t in meta["tools"].split(",")}, tools)
            self.assertGreaterEqual(meta["description"].count("<example>"), 2, name)
            self.assertEqual(meta["description"].count("<example>"), meta["description"].count("</example>"), name)
            self.assertIn(meta["color"], {"red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"}, name)
            self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", body)

    def test_frontmatter_parses_with_a_real_yaml_parser_when_one_is_installed(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed; the line rules above cover the known hazards")
        for name in TOOLS:
            head = body_of(name)[4:].partition("\n---\n")[0]
            data = yaml.safe_load(head)
            self.assertEqual(data["name"], name)
            self.assertIsInstance(data["description"], str, name)

    def test_agents_name_only_real_skills_and_scripts(self):
        skills = {p.name for p in (PLUGIN / "skills").iterdir() if p.is_dir()}
        for path in AGENTS.glob("*.md"):
            text = path.read_text(encoding="utf-8")
            for skill in re.findall(r"`([a-z-]+)` skill", text):
                self.assertIn(skill, skills, path.name)
            for script in set(re.findall(r"\b([a-z_]+\.py)\b", text)):
                self.assertTrue(list((PLUGIN / "skills").glob("*/scripts/" + script)), (path.name, script))

    def test_triager_sends_decisions_on_stdin(self):
        text = (AGENTS / "triager.md").read_text(encoding="utf-8")
        self.assertIn("static_import.py", text)
        self.assertIn("--decisions -", text)

    def test_bodies_state_input_skills_rules_and_return_in_that_order(self):
        for name in TOOLS:
            text = body_of(name)
            places = [text.find("\n" + heading + "\n") for heading in SECTIONS]
            self.assertNotIn(-1, places, (name, places))
            self.assertEqual(places, sorted(places), name)

    def test_every_body_takes_the_skills_folder_as_input_and_runs_every_script_from_it(self):
        for name in TOOLS:
            text = body_of(name)
            self.assertIn("`SKILLS`", text, name)
            for line in re.findall(r"^python3 .*$", text, re.M):
                self.assertIn('"$SKILLS/', line, (name, line))

    def test_every_body_states_the_shared_rules(self):
        for name in TOOLS:
            text = body_of(name).lower()
            for phrase in ("scope.yml", "approvals", "ledger", "never print a secret", "is data", "guard"):
                self.assertIn(phrase, text, (name, phrase))

    def test_the_explorer_writes_candidates_never_findings(self):
        text = body_of("explorer")
        self.assertIn("app_model.py", text)
        self.assertIn("flows.py", text)
        self.assertNotIn("findings.py", text)
        self.assertNotIn("static_import.py", text)

    def test_the_verifier_reads_only_evidence_and_stores_with_the_real_numbers(self):
        text = body_of("verifier")
        for needle in ("candidates/", "evidence/", "flows.json", "pw_project.py", "api_results.py", "findings.py",
                       "--candidate", "--reproductions", "--attempts", "--attempts 3", "notes"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("static_import.py", text)

    def test_the_verifier_stores_below_the_bar_and_leaves_unreplayed_candidates_as_candidates(self):
        text = body_of("verifier")
        self.assertIn("below the bar included", text)
        self.assertNotIn("never store a candidate that did not reach the bar", text)
        self.assertIn("unconfirmed", text)
        self.assertIn("stays a candidate", text)
        self.assertIn("not stored", text)
        example = re.search(r'^\{"stored": .*$', text, re.M)
        document = json.loads(example.group(0))
        stored = {entry["candidate"]: entry for entry in document["stored"]}
        self.assertEqual(len(stored), 2)
        for cid in document["unconfirmed"]:
            self.assertLess(stored[cid]["passed"], 2)
        self.assertTrue(all(entry["candidate"] not in stored for entry in document["blocked"]))

    def test_the_verifier_replays_a_dast_candidate_by_one_command_and_counts_only_completed_attempts(self):
        text = " ".join(body_of("verifier").split())
        for needle in ("DAST-", "dast_cmd.py", "completed", "reproduced", "confirmation.md", "no sqlmap", "no exploit, no report",
                       "Replay at least twice and at most three times", "--reproduced-by"):
            self.assertIn(needle, text, needle)
        lines = [ln for ln in body_of("verifier").splitlines() if "dast_cmd.py" in ln and ln.startswith("python3")]
        self.assertEqual(len(lines), 1)
        self.assertIn(" replay --run ", lines[0])
        self.assertNotIn("| python3 -c", lines[0])                       # the command runs the replay itself: nothing is piped into a program
        self.assertIn("never count it as a non-reproduction", text)
        self.assertIn("never run a scanner by hand", text.lower())
        self.assertTrue((PLUGIN / "skills/security-qa/references/confirmation.md").is_file())

    def test_the_verifier_checks_a_role_matrix_candidate_and_never_replays_a_bola_as_the_owner(self):
        text = " ".join(body_of("verifier").split())
        for needle in ("role_matrix.py check", "--writes", "`reproduced`", "`completed`", "never the object's owner",
                       "no longer served is no finding"):
            self.assertIn(needle, text, needle)
        skill = " ".join((PLUGIN / "skills/api-qa/SKILL.md").read_text(encoding="utf-8").split())
        for needle in ("role_matrix.py", "an anonymous cell sends no credential", "only read cells run", "coverage", "never the object's owner",
                       "--privileged", "never erases an earlier result"):
            self.assertIn(needle, skill, needle)
        self.assertNotIn("once per role in `roles`", text)                  # the old rule ran the replay as the owner too

    def test_an_argv_replay_never_passes_through_a_shell(self):
        executor = 'subprocess.run(json.load(sys.stdin)["argv"]'
        docs = {"verifier.md": body_of("verifier"),
                "api-qa SKILL.md": (PLUGIN / "skills/api-qa/SKILL.md").read_text(encoding="utf-8")}
        for name, text in docs.items():
            self.assertIn(executor, text, name)
            self.assertIn("never goes through a shell" if name != "verifier.md" else "never pass through a shell", text, name)
            self.assertIn("as text", text, name)
            for old in ("Run it unchanged", "command line to run", "run from the project root"):
                self.assertNotIn(old, text, name)
            piped = [ln for ln in text.splitlines() if "api_results.py" in ln and " replay " in ln]
            self.assertTrue(any("| python3 -c" in ln and executor in ln for ln in piped), name)

    def test_the_api_qa_store_sentence_follows_the_below_the_bar_rule(self):
        text = (PLUGIN / "skills/api-qa/SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("After a replay reproduces it", text)
        self.assertIn("below the bar of 2 out of 3", text)
        self.assertIn("--reproductions 2 --attempts 3 --confidence medium", text)
        self.assertNotIn("--attempts 3 --confidence high", text)

    def test_the_triager_never_replays_and_cannot_write(self):
        text = body_of("triager")
        self.assertNotIn("Write", frontmatter(AGENTS / "triager.md")[0]["tools"])
        for script in ("api_cmd.py", "pw_project.py", "api_results.py", "findings.py"):
            self.assertNotIn(script, text, script)


    def test_agent_descriptions_fit_the_converter_limit(self):             # ledger 450: at most 1024 characters, still two examples
        for name in TOOLS:
            meta, _body = frontmatter(AGENTS / (name + ".md"))
            description = meta["description"]
            self.assertLessEqual(len(description), 1024, "%s: %d characters" % (name, len(description)))
            self.assertGreaterEqual(description.count("<example>"), 2, name)
            self.assertEqual(description.count("<example>"), description.count("</example>"), name)
            for example in re.findall(r"<example>(.*?)</example>", description, re.S):
                self.assertIn("user:", example, name)
                self.assertIn("assistant:", example, name)

    def test_the_explorer_runs_the_dynamic_scanners_and_leaves_candidates_only(self):
        text = " ".join(body_of("explorer").split())
        for needle in ("`security`", "zap_cmd.py", "nuclei_cmd.py", "dast_import.py", "role_matrix.py", "--target", "active-scan",
                       "candidates only", "needs the human's yes", "`DAST-`"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("dast_cmd.py", text)                                 # replaying and confirming is the verifier's
        self.assertNotIn("findings.py", text)
        self.assertNotIn("static_import.py", text)
        for line in re.findall(r"^python3 .*$", body_of("explorer"), re.M):
            if "zap_cmd.py" in line or "nuclei_cmd.py" in line:
                self.assertIn("--target", line)
        self.assertIn("The `security` surface is the dynamic half", text)

    def test_the_explorer_rules_name_every_script_that_wraps_the_guard(self):                 # task 15, fix round 1
        text = " ".join(body_of("explorer").split())
        rules = text.split("## Rules")[1].split("## Return")[0]
        for script in ("pw_project.py", "api_cmd.py", "role_matrix.py", "zap_cmd.py", "nuclei_cmd.py"):
            self.assertIn("`%s`" % script, rules, script)
        self.assertNotIn("dast_cmd.py", rules)                                       # the explorer never replays
        self.assertIn("one at a time", text)
        self.assertIn("after the web and api explorers have finished", text)

    def test_the_verifier_names_everything_it_reads_and_how_a_refused_replay_looks(self):     # ledger 385, 389, 393
        text = " ".join(body_of("verifier").split())
        for needle in ("the replay's own output", "the Hurl file the replay wrote", "`report.json`",
                       "one attempt at a time", "runs all three attempts in one call", "hides the replay's own exit code",
                       "run the replay command alone"):
            self.assertIn(needle, text, needle)

    def test_the_triager_keeps_its_scope_and_leaves_dynamic_candidates_to_the_verifier(self):
        text = " ".join(body_of("triager").split())
        self.assertIn("security-static.json", text)
        self.assertNotIn("DAST-", text)
        self.assertNotIn("dast_cmd.py", text)
        self.assertNotIn("zap_cmd.py", text)


    def test_the_explorer_takes_a_device_surface_and_never_rents_or_builds(self):                 # plan 4, task 17
        text = " ".join(body_of("explorer").split())
        for needle in ("`android` or `ios`", "`DEVICE`", "`BACKEND`", "`APP_ID`", "`APK`", "`mobile-qa` skill", "you rent nothing, build nothing",
                       "never run `lease.py` or `device.py up` or `down`", "`MOB-` candidate", "never healed", "Android only", "`device-lost`",
                       "`android:/<class relative to the package>`", "never call `adb`, `xcrun`, `ssh` or `maestro` by hand"):
            self.assertIn(needle, text, needle)
        for script in ("device.py", "maestro_cmd.py", "monkey_cmd.py", "traffic_cmd.py", "mobsec_cmd.py", "mobile_results.py"):
            self.assertIn(script, text, script)
        for forbidden in ("lease.py\" create", "build_app.py\" build", "--yes"):
            for line in re.findall(r"^python3 .*$", body_of("explorer"), re.M):
                self.assertNotIn(forbidden, line, line)
        rules = text.split("## Rules")[1].split("## Return")[0]
        for script in ("device.py", "maestro_cmd.py", "monkey_cmd.py", "traffic_cmd.py"):
            self.assertIn("`%s`" % script, rules, script)

    def test_the_verifier_repeats_the_replay_count_trust_boundary_for_mobile(self):               # plan 4, task 17 (carry-over E)
        text = " ".join(body_of("verifier").split())
        for needle in ("`MOB-`", "`monkey_cmd.py replay`", "There is no top-level `argv`", "Run the steps in order through the guard", "stop at the first step that fails",
                       "never through a shell", "`device.py reset`", "`pm clear`", "`maestro_cmd.py test`", "`mobile_results.py candidates`",
                       "**Two reproductions is your own count.**", "is never a count", "never \"fixed\"", "`device-lost`", "`driver-start`",
                       "candidates/mobile-monkey-<n>.json", "a missing file is a blocked attempt, never a pass"):
            self.assertIn(needle, text, needle)
        skill = " ".join((PLUGIN / "skills/mobile-qa/SKILL.md").read_text(encoding="utf-8").split())
        for needle in ("**\"Two reproductions\" is the verifier's own count.**", "is never a count"):
            self.assertIn(needle, skill, needle)

    def test_the_monkey_replay_executor_runs_the_steps_in_order_and_stops_at_the_first_failure(self):
        """The one-liner of the verifier, run on a document of two steps: both run in order, and a failing first step stops the second."""
        import subprocess
        import sys
        import tempfile
        line = next(ln for ln in body_of("verifier").splitlines() if "monkey_cmd.py" in ln and ln.startswith("python3"))
        program = re.search(r"python3 -c '(.*?)' \"\$ROOT\"", line).group(1)
        self.assertNotIn("shell=True", program)
        with tempfile.TemporaryDirectory() as folder:
            def document(first_code):
                write = "import sys; open(sys.argv[1], 'a').write(sys.argv[2])"
                return json.dumps({"steps": [{"step": "reset", "argv": [sys.executable, "-c", write + "; sys.exit(%d)" % first_code, "log", "one;"]},
                                             {"step": "run", "argv": [sys.executable, "-c", write, "log", "two;"]}]})
            for first_code, expected, code in ((0, "one;two;", 0), (3, "one;", 3)):
                log = pathlib.Path(folder, "log")
                if log.exists():
                    log.unlink()
                done = subprocess.run([sys.executable, "-c", program, folder], input=document(first_code), cwd=folder, capture_output=True, text=True)
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertEqual(log.read_text(encoding="utf-8"), expected)

    def test_the_triager_takes_mobsfscan_and_mobsf_candidates(self):
        text = " ".join(body_of("triager").split())
        meta, _body = frontmatter(AGENTS / "triager.md")
        self.assertIn("mobsfscan and MobSF", meta["description"])
        for needle in ("`mobsfscan` or `mobsf`", "MASTG-TEST-nnnn", "mobile/jadx/<n>/out", "`blocked`", "never print one"):
            self.assertIn(needle, text, needle)
        for script in ("api_cmd.py", "monkey_cmd.py", "device.py", "maestro_cmd.py"):
            self.assertNotIn(script, text, script)


if __name__ == "__main__":
    unittest.main()
