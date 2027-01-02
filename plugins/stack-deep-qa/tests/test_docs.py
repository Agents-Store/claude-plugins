"""The documentation is part of the product: every skill's frontmatter is strict YAML and every command it shows exists."""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import re
import shlex
import subprocess
import sys
import unittest
from typing import Iterator, List, Optional, Tuple

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import api_cmd
import build_app
import api_results
import role_matrix
import app_model
import codify
import detect
import device
import doctor
import findings
import flows
import forwarder
import heal_check
import lease
import maestro_cmd
import mobile_results
import mcp_cmd
import mcp_baseline
import mcp_probe
import canary_listener
import tg_relay
import tg_gen
import tg_cmd
import tg_http
import tg_miniapp
import tg_rules
import tg_user
import tg_accounts
import tg_results
import tg_purge
import cli_cmd
import cli_discover
import cli_fuzz
import cli_results
import tui_cmd
import mcp_lint
import mcp_results
import mobsec_cmd
import monkey_cmd
import origins
import pilot
import pilot_env
import provision
import remote
import pw_project
import pw_results
import qa_guard
import report
import sandbox
import state
import static_import
import static_scan
import totp
import traffic_cmd
import dast_import
import zap_cmd
import nuclei_cmd
import dast_cmd
from findings import COMPUTED, normalize
from scope_yaml import loads as subset_loads

setUpModule, tearDownModule = module_scrub_scope()                 # the writers scrub for a named project

PARSERS = {
    "qa_guard.py": qa_guard.build_parser,
    "state.py": state.build_parser,
    "detect.py": detect.build_parser,
    "doctor.py": doctor.build_parser,
    "findings.py": findings.build_parser,
    "report.py": report.build_parser,
    "app_model.py": app_model.build_parser,
    "flows.py": flows.build_parser,
    "codify.py": codify.build_parser,
    "origins.py": origins.build_parser,
    "pw_project.py": pw_project.build_parser,
    "pw_results.py": pw_results.build_parser,
    "heal_check.py": heal_check.build_parser,
    "provision.py": provision.build_parser,
    "lease.py": lease.build_parser,
    "remote.py": remote.build_parser,
    "pilot.py": pilot.build_parser,
    "pilot_env.py": pilot_env.build_parser,
    "sandbox.py": sandbox.build_parser,
    "totp.py": totp.build_parser,
    "forwarder.py": forwarder.build_parser,
    "api_cmd.py": api_cmd.build_parser,
    "api_results.py": api_results.build_parser,
    "role_matrix.py": role_matrix.build_parser,
    "static_scan.py": static_scan.build_parser,
    "static_import.py": static_import.build_parser,
    "zap_cmd.py": zap_cmd.build_parser,
    "nuclei_cmd.py": nuclei_cmd.build_parser,
    "dast_cmd.py": dast_cmd.build_parser,
    "dast_import.py": dast_import.build_parser,
    "device.py": device.build_parser,
    "build_app.py": build_app.build_parser,
    "maestro_cmd.py": maestro_cmd.build_parser,
    "mobile_results.py": mobile_results.build_parser,
    "mobsec_cmd.py": mobsec_cmd.build_parser,
    "monkey_cmd.py": monkey_cmd.build_parser,
    "traffic_cmd.py": traffic_cmd.build_parser,
    "mcp_cmd.py": mcp_cmd.build_parser,
    "mcp_results.py": mcp_results.build_parser,
    "mcp_lint.py": mcp_lint.build_parser,
    "mcp_baseline.py": mcp_baseline.build_parser,
    "mcp_probe.py": mcp_probe.build_parser,
    "canary_listener.py": canary_listener.build_parser,
    "cli_discover.py": cli_discover.build_parser,
    "cli_cmd.py": cli_cmd.build_parser,
    "cli_fuzz.py": cli_fuzz.build_parser,
    "cli_results.py": cli_results.build_parser,
    "tui_cmd.py": tui_cmd.build_parser,
    "tg_relay.py": tg_relay.build_parser,
    "tg_gen.py": tg_gen.build_parser,
    "tg_cmd.py": tg_cmd.build_parser,
    "tg_http.py": tg_http.build_parser,
    "tg_rules.py": tg_rules.build_parser,
    "tg_miniapp.py": tg_miniapp.build_parser,
    "tg_user.py": tg_user.build_parser,
    "tg_accounts.py": tg_accounts.build_parser,
    "tg_results.py": tg_results.build_parser,
    "tg_purge.py": tg_purge.build_parser,
}
RE_FENCE = re.compile(r"^[ \t]*```bash[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.S | re.M)
RE_CONSOLE = re.compile(r"^[ \t]*```console[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.S | re.M)
RE_SCRIPT = re.compile(r"\b(%s)\b" % "|".join(re.escape(name) for name in PARSERS))
RE_RUN_VARIABLE = re.compile(r"\$\{?RUN\}?")
RUN_ID = "20261203-120000-abcd"
OPERATORS = ("|", ">", ">>", "&&", "||", ";")


def yaml_or_subset_agent(path):
    """The description of an agent file: its frontmatter `description` (a block scalar or a plain one), as text."""
    block = frontmatter_block(path) or ""
    match = re.search(r"^description:[ \t]*(.*?)(?=^\w[\w-]*:|\Z)", block, re.S | re.M)
    return match.group(1) if match else ""


def frontmatter_block(path):
    match = re.match(r"---\n(.*?)\n---\n", path.read_text(encoding="utf-8"), re.S)
    return match.group(1) if match else None


def yaml_or_subset(path):
    """The parsed frontmatter: PyYAML when it is installed, else the plugin's own subset parser."""
    block = frontmatter_block(path)
    if block is None:
        raise AssertionError("%s has no frontmatter" % path)
    try:
        import yaml
    except ImportError:
        return subset_loads(block)
    return yaml.safe_load(block)



def private_name_hits_in_names(root, needles):
    """`(relative path, needle)` for every file or folder below `root` whose NAME (any part of its relative path, lower-cased) holds one of `needles`: the scan of a file's content reads
    no names, and a file called after one of them is as much a mention as a line."""
    hits = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts:
            continue
        shown = relative.as_posix()
        for needle in needles:
            if needle in shown.lower():
                hits.append((shown, needle))
                break
    return hits


class Frontmatter(unittest.TestCase):
    """Ten of the eleven targets copy SKILL.md as written and read it with strict YAML parsers."""

    FILES = sorted(PLUGIN.glob("skills/*/SKILL.md"))

    def test_every_skill_is_known_and_there_are_ten(self):
        self.assertEqual(len(self.FILES), 10)
        names = {"deep-qa", "qa-guard", "examples", "web-qa", "api-qa", "security-qa", "mobile-qa", "mcp-qa", "cli-qa", "telegram-qa"}
        self.assertEqual({p.parent.name for p in self.FILES}, names)
        self.assertEqual({p.name for p in PLUGIN.glob("skills/*") if p.is_dir()}, names)           # no folder without its SKILL.md: the exception of the three plan 5 folders is gone
        for name in SURFACE_SKILLS:
            self.assertTrue((PLUGIN / "skills" / name / "SKILL.md").is_file(), name)

    def test_plain_values_carry_nothing_a_strict_yaml_parser_trips_over(self):
        self.assertEqual(len(self.FILES), 10)
        problems = []
        for path in self.FILES:
            block = frontmatter_block(path)
            self.assertIsNotNone(block, "%s has no frontmatter" % path.name)
            for line in block.split("\n"):
                pair = re.match(r"([A-Za-z][\w-]*):[ \t]+(.*)$", line)        # a top-level "key: value" line
                if not pair or pair.group(2)[:1] in "\"'|>[{":                # quoted, block and flow values are safe
                    continue
                value = pair.group(2)
                if ": " in value or " #" in value or value.endswith(":") or value[:1] in "@`*&!%?-":
                    problems.append("%s: %s holds ': ', ' #' or a leading special character: reword or quote it"
                                    % (path.relative_to(PLUGIN), pair.group(1)))
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_frontmatter_parses_with_a_real_yaml_parser_when_one_is_installed(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed; the rule above covers the known hazards")
        for path in self.FILES:
            data = yaml.safe_load(frontmatter_block(path))
            self.assertIsInstance(data.get("description"), str, path.name)
            self.assertEqual(data.get("name"), path.parent.name, path.name)

    def test_descriptions_are_short_and_quote_three_triggers(self):
        for path in self.FILES:
            d = yaml_or_subset(path)["description"]
            self.assertLess(len(d), 300, path)
            self.assertGreaterEqual(d.count("'") // 2, 3, path)

    def test_skill_bodies_stay_under_500_lines_and_avoid_the_plugin_root(self):
        for path in self.FILES:
            text = path.read_text(encoding="utf-8")
            self.assertLess(text.count("\n"), 500, path)
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text, path)


def markdown_files() -> List:
    return (sorted(PLUGIN.glob("skills/*/SKILL.md")) + sorted(PLUGIN.glob("skills/*/references/**/*.md"))
            + sorted(AGENTS.glob("*.md")))


def logical_lines(fence: str) -> Iterator[str]:
    """The lines of a fence with backslash continuations joined."""
    for line in fence.replace("\\\n", " ").split("\n"):
        line = line.strip()
        if line:
            yield line


def parse_arguments(line: str) -> Optional[Tuple[str, List[str]]]:
    """`(script name, arguments after the script path)` of one documented command line."""
    tokens = shlex.split(line)
    if not tokens or tokens[0] != "python3":
        raise AssertionError("a documented command starts with `python3 `: %s" % line)
    for index, token in enumerate(tokens):
        name = token.replace("\\", "/").rsplit("/", 1)[-1]
        if name in PARSERS:
            break
    else:
        return None
    rest: List[str] = []
    for token in tokens[index + 1:]:
        if token in OPERATORS or token.startswith("<"):                 # a pipe, a redirect or a here-document
            break
        rest.append(RUN_ID if RE_RUN_VARIABLE.fullmatch(token) else ("x" if "$" in token else token))
    return name, rest


def documented_commands() -> Iterator[Tuple[str, int, str]]:
    for path in markdown_files():
        text = path.read_text(encoding="utf-8")
        for fence in RE_FENCE.finditer(text):
            number = text.count("\n", 0, fence.start(1)) + 1
            for line in logical_lines(fence.group(1)):
                if RE_SCRIPT.search(line):
                    yield str(path.relative_to(PLUGIN)), number, line


def console_lines() -> Iterator[Tuple[str, str]]:
    """Every `$ ` command line of every console fence, with its backslash continuations joined."""
    for path in markdown_files():
        for fence in RE_CONSOLE.finditer(path.read_text(encoding="utf-8")):
            for line in logical_lines(fence.group(1)):
                if line.startswith("$ "):
                    yield str(path.relative_to(PLUGIN)), line[2:].strip()


def parses(line: str) -> bool:
    """True when the documented command line is accepted by the parser of the script it names."""
    try:
        parsed = parse_arguments(line)
    except (AssertionError, ValueError):
        return False
    if parsed is None:
        return False
    name, rest = parsed
    sink = io.StringIO()
    try:
        with contextlib.redirect_stderr(sink), contextlib.redirect_stdout(sink):
            PARSERS[name]().parse_args(rest)
    except SystemExit as exc:
        return exc.code in (0, None)
    return True


class DocumentedCommands(unittest.TestCase):
    def test_every_documented_command_parses_with_the_real_parser(self):
        failures, count = [], 0
        for where, number, line in documented_commands():
            try:
                parsed = parse_arguments(line)
            except (AssertionError, ValueError) as exc:
                failures.append("%s:%d %s -> %s" % (where, number, line, exc))
                continue
            if parsed is None:
                failures.append("%s:%d no known script on the line: %s" % (where, number, line))
                continue
            name, rest = parsed
            sink = io.StringIO()
            try:
                with contextlib.redirect_stderr(sink), contextlib.redirect_stdout(sink):
                    PARSERS[name]().parse_args(rest)
            except SystemExit as exc:
                if exc.code not in (0, None):
                    last = sink.getvalue().strip().splitlines()[-1:] or ["rejected"]
                    failures.append("%s:%d %s -> %s" % (where, number, line, last[0]))
                    continue
            count += 1
        self.assertEqual(failures, [], "\n" + "\n".join(failures))
        self.assertGreaterEqual(count, 15)

    def test_no_json_built_from_target_text_is_put_on_a_command_line(self):       # security review M6
        """`--json`, `--node` and `--edge` never take a variable or an inline object, and `flows.py add` takes `--file`:
        the text of a page would reach a shell. The `--flow "$FLOW"` of the other commands is a flow id."""
        inline = re.compile(r"--(?:json|node|edge)(?:\s+|=)[\"']?[\$\{]")
        flow_json = re.compile(r"--flow(?:\s+|=)[\"']?[\$\{]")
        offences, checked = [], 0
        for path in markdown_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
                checked += 1
                adds_flow = "flows.py" in line and re.search(r"\badd\b", line) is not None
                if inline.search(line) or (adds_flow and flow_json.search(line)):
                    offences.append("%s:%d %s" % (path.relative_to(PLUGIN), number, line.strip()[:120]))
        self.assertGreater(checked, 1000)
        self.assertEqual(offences, [])

    def test_the_spec_project_folder_and_heal_are_defined_before_they_are_used(self):   # ledger T9, minor 2
        for path in (PLUGIN / "skills/web-qa/SKILL.md", PLUGIN / "skills/web-qa/references/healing.md",
                     AGENTS / "explorer.md"):
            text = path.read_text(encoding="utf-8")
            used = text.index("$PROJECT")
            defined = re.search(r"^PROJECT=\"?\$ROOT/\.deep-qa/runs/\$RUN/web/project\"?$", text, re.M)
            self.assertIsNotNone(defined, path.name)
            self.assertLess(defined.start(), used, path.name)
            if "$PROJECT/heal" in text:
                made = text.index('mkdir -p "$PROJECT/heal"')
                self.assertLess(made, text.index("$PROJECT/heal/"), path.name)
            if "cp specs/<flow>.spec.ts heal/" in text:
                self.assertLess(text.index('mkdir -p "$PROJECT/heal"'), text.index("cp specs/<flow>.spec.ts heal/"))

    def test_the_readme_and_the_run_section_state_the_host_and_compose_limits(self):   # final review minors 3 and 6
        readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
        requirements = readme.split("## Requirements")[1].split("## Where each part runs")[0]
        for needle in ("Linux hosts only", "Opengrep", "CATS", "Without a Compose file", "Hurl against a running target",
                       "Schemathesis"):
            self.assertIn(needle, requirements)
        run_section = (PLUGIN / "skills/deep-qa/SKILL.md").read_text(encoding="utf-8").split("5. **Sandbox.**")[1].split("6. **Model")[0]
        for needle in ("A project without a Compose file has no sandbox", "`sandbox.py up` exits 2",
                       "Hurl against a running target"):
            self.assertIn(needle, run_section)

    def test_the_hurl_reference_says_uploads_are_not_supported(self):         # task 12 fix round, ruling 1
        text = " ".join((PLUGIN / "skills/api-qa/references/hurl.md").read_text(encoding="utf-8").split())
        skill = " ".join((PLUGIN / "skills/api-qa/SKILL.md").read_text(encoding="utf-8").split())
        for needle in ("file,<path>;", "not supported", "upload"):
            self.assertIn(needle, text)
        self.assertIn("upload tests through the Hurl wrapper are not supported", skill)

    def test_the_forget_command_is_documented_and_parses(self):                   # task 5b, fix round 5
        lines = [line for _where, _number, line in documented_commands() if "lease.py" in line and " forget " in line]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(parses(line), line)
        self.assertIn("forget", PARSERS["lease.py"]().format_help())

    def test_console_fences_parse(self):                                          # triage 258
        count = 0
        for path, line in console_lines():
            self.assertTrue(parses(line), (path, line))
            count += 1
        self.assertGreaterEqual(count, 10)

    def test_findings_format_example_id_matches_normalize(self):                  # triage 262
        doc = (DEEPQA.parent / "references/findings-format.md").read_text(encoding="utf-8")
        examples = [json.loads(m.group(1)) for m in re.finditer(r"```json\n(\{.*?\})\n```", doc, re.S)]
        findings_shown = [e for e in examples if "title" in e]
        self.assertGreaterEqual(len(findings_shown), 2)
        ids = {normalize({k: v for k, v in e.items() if k not in COMPUTED})["id"] for e in findings_shown}
        stored = [e for e in examples if "title" not in e and "id" in e]          # the `finding.added` detail
        self.assertEqual(len(stored), 1)
        self.assertIn(stored[0]["id"], ids)
        self.assertEqual(stored[0]["id"], normalize({k: v for k, v in findings_shown[0].items()
                                                     if k not in COMPUTED})["id"])

    def test_the_confirmation_reference_agrees_with_the_routing_in_the_code(self):          # task 8 review, round 1
        raw = (PLUGIN / "skills/security-qa/references/confirmation.md").read_text(encoding="utf-8")
        text = " ".join(raw.split())
        # the oracles dalfox confirms are the ones the code sends it, and a persistent or DOM XSS is said to go to its own scanner
        for oracle in dast_cmd.REFLECTED_XSS_ORACLES:
            self.assertIn("`%s`" % oracle, text)
        dalfox_row = next(row for row in raw.splitlines() if row.startswith("| a reflected-XSS oracle"))
        for not_reflected in ("zap-40014", "zap-40026"):
            self.assertNotIn(not_reflected, dalfox_row)
        scanner_row = next(row for row in raw.splitlines() if row.startswith("| a persistent or DOM-based XSS"))
        for phrase in ("zap-40014", "zap-40026", "the scanner that found it", "a reflection and not a stored or a DOM flow"):
            self.assertIn(phrase, scanner_row)
        for needle in ("--reproduced-by", "reproduced_by", "evidence file is missing, unreadable", "original payload again",
                       "TLS is not verified", "--insecure=false", "Unrecognised active scan rule ID", "src/payload/remote.rs",
                       "the author's asset host", "nothing needs switching off"):
            self.assertIn(needle, text, needle)
        learnings = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8")
        for needle in ("persistent", "re-sends", "TLS"):
            self.assertIn(needle, learnings, needle)
        verifier = " ".join((PLUGIN / "agents/verifier.md").read_text(encoding="utf-8").split())
        self.assertIn("--reproduced-by", verifier)


def flat(path) -> str:
    """The text of a file with every run of white space as one space, so a needle is not broken by a line wrap."""
    return " ".join(path.read_text(encoding="utf-8").split())


def option_strings(parser) -> Iterator[str]:
    """Every long option of a parser and of the sub-parsers under it, `--help` left out."""
    import argparse
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                yield from option_strings(sub)
        for option in action.option_strings:
            if option.startswith("--") and option != "--help":
                yield option


DYNAMIC_SCRIPTS = {"zap_cmd.py": zap_cmd, "nuclei_cmd.py": nuclei_cmd, "dast_cmd.py": dast_cmd, "dast_import.py": dast_import,
                   "role_matrix.py": role_matrix}


class DynamicSecurityDocs(unittest.TestCase):                            # plan 3, task 15
    SEC = PLUGIN / "skills/security-qa"
    API = PLUGIN / "skills/api-qa"
    DEEP = PLUGIN / "skills/deep-qa"

    def has(self, text, needle):
        """`needle` is in `text`; a failure names the needle and not the whole document."""
        if needle not in text:
            self.fail("missing: %s" % needle)

    def test_every_dynamic_command_in_the_docs_parses(self):
        """Each dynamic script has a documented command that its own parser accepts, and every option its parser defines is named somewhere."""
        seen = {}
        for where, number, line in documented_commands():
            name, _rest = parse_arguments(line)
            seen.setdefault(name, []).append((where, number, line))
        for name, module in DYNAMIC_SCRIPTS.items():
            self.assertTrue(seen.get(name), "%s has no documented command" % name)
            for where, number, line in seen[name]:
                self.assertTrue(parses(line), "%s:%d %s" % (where, number, line))
            documented_in = {where for where, _n, _l in seen[name]}
            self.assertTrue(documented_in & {"skills/security-qa/SKILL.md", "skills/api-qa/SKILL.md"}, (name, documented_in))
        subcommands = {line.split(" --run ")[0].split()[-1] if " --run " in line else None
                       for rows in seen.values() for _w, _n, line in rows}
        for word in ("zap", "nuclei", "replay", "candidates", "build", "own", "show", "run", "check"):
            self.assertIn(word, subcommands, word)
        docs = " ".join(flat(path) for path in markdown_files())
        missing = sorted({"%s %s" % (name, option) for name, module in DYNAMIC_SCRIPTS.items()
                          for option in option_strings(module.build_parser()) if option not in docs})
        self.assertEqual(missing, [], "options no document names")

    def test_no_doc_says_plan_3_is_missing(self):
        offences = []
        for path in markdown_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
                if re.search(r"(needs|until|reserved for|arriv\w+ in|awaits|waits for|comes with) plan 3|plan 3 (adds it|will|arrives|brings)|"
                             r"plan 3\)? (is|are) (missing|not)", line, re.I):
                    offences.append("%s:%d %s" % (path.relative_to(PLUGIN), number, line.strip()[:100]))
                if re.search(r"dynamic security[^.]*not in this version|not in this version \(plan 3\)", line, re.I):
                    offences.append("%s:%d %s" % (path.relative_to(PLUGIN), number, line.strip()[:100]))
        self.assertEqual(offences, [])
        readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("Dynamic security (scanners against a running target) is not in this version", readme)
        self.assertNotIn("until plan 3", readme)
        self.assertNotIn("arriving in plan 3", readme)
        self.assertNotIn("(plan 3); the doctor", readme)
        surface_table = readme.split("## The surfaces")[1].split("## How a run goes")[0]
        row = next((r for r in surface_table.splitlines() if r.startswith("| Security (dynamic) |")), "")
        for needle in ("`security-qa`", "ZAP", "Nuclei", "dalfox", "role matrix", "egress proxy", "sandbox"):
            self.has(row, needle)

    def test_plan_numbers_follow_the_owner_decision_of_2026_12_08(self):         # rented machines and the remote engine are plan 6
        state = flat(self.DEEP / "references/state-protocol.md")
        self.assertIn("leases.json rented machines (lease.py)", state)                  # plan 4 moved the leases to `lease.py`; the remote engine stays plan 6
        self.assertIn("`lease.created`, `lease.deleted` | `lease.py`", state)
        env = flat(self.DEEP / "references/environment.md")
        self.assertIn("`remote Docker engine: run the work on a leased Docker host (remote.py)`", env)
        self.assertNotIn("plan 3", env)
        pipeline = (self.DEEP / "references/pipeline.md").read_text(encoding="utf-8")
        environment_row = next(r for r in pipeline.splitlines() if r.startswith("| 3. Environment"))
        self.assertIn("plan 4 adds rented machines (`lease.py`) for the Android emulator and the iOS simulator", environment_row)
        self.assertIn("plan 6 adds remote Docker hosts", environment_row)
        self.assertNotIn("leased machines", environment_row)
        for row in (r for r in pipeline.splitlines() if r.startswith("| 6. Execution") or r.startswith("| 7. Verification")):
            self.assertIn("plan 3", row)                                         # dynamic security is delivered by plan 3
        self.assertIn("ZAP", pipeline)
        readme = flat(PLUGIN / "README.md")
        self.assertIn("the sandbox refuses a non-local engine and points to a leased Docker host (`remote.py`)", readme)
        self.assertIn("used only for rented machines (`lease.py`)", readme)
        self.assertIn("A remote Docker engine is refused: the work runs on a leased Docker host (`remote.py`).", readme)

    def test_the_security_skill_covers_the_dynamic_half(self):
        text = flat(self.SEC / "SKILL.md")
        self.assertNotIn("plan 3 adds it", text)
        self.assertNotIn("The static half of the security surface", text)
        self.assertNotIn("(scanners against a running target on a leased machine)", text)
        self.assertIn("## Dynamic security", self.SEC.joinpath("SKILL.md").read_text(encoding="utf-8"))
        for needle in ("`active-scan`", "`exploit`", "`capability_level: L2`", "sandbox", "staging", "egress proxy",
                       "references/network.md", "ZAP", "Nuclei", "dalfox", "no exploit, no report", "two reproductions",
                       "`DAST-`", "a candidate is not a finding", "no sqlmap",
                       "zap_cmd.py", "nuclei_cmd.py", "dast_import.py", "dast_cmd.py", "provision.py", "--tool zap", "--tool nuclei",
                       "--tool nuclei-templates", "--tool dalfox", "--tool squid"):
            self.has(text, needle)
        # L181: the raw folders get the value pass only
        for needle in ("value pass only", "`Basic` header", "base64", "minted by a login flow", "stay in the raw files",
                       "treat `dast/` as sensitive"):
            self.has(text, needle)
        description = yaml_or_subset(self.SEC / "SKILL.md")["description"]
        for needle in ("ZAP", "Nuclei", "static"):
            self.has(description, needle)
        # its exit codes are in the table next to the static ones
        for script in ("zap_cmd.py", "nuclei_cmd.py", "dast_cmd.py", "dast_import.py"):
            self.assertRegex(text, r"\| `%s` \|" % re.escape(script))

    def test_the_dynamic_rules_state_what_the_scanner_network_and_the_guard_each_hold(self):
        text = flat(self.SEC / "SKILL.md")
        for needle in ("never gets `bridge`", "one guarded run per origin", "an IP literal", "exactly the `host:port` pairs",
                       "one at a time per run", "`sandbox.py down`", "a replay is a GET", "does not prove"):
            self.has(text, needle)

    def test_the_network_reference_names_the_two_routes_the_proxy_and_what_the_guard_cannot_see(self):
        text = flat(self.SEC / "references/network.md")
        for heading in ("## The two routes", "## The egress proxy", "## Gateway isolation", "## What the guard cannot see"):
            self.has(text, heading)
        for needle in ("`container:qa-<run>-fwd`", "`qa-<run>_egress_in`", "`qa-<run>_egress_out`", "`qa-<run>-egress`", "3128",
                       "IP-literal", "`bridge`", "`BRIDGE_OK`", "`-ni`", "`-pt http`", "`--proxy`", "`SCAN_NET_TOOLS`",
                       "host:port", "a redirect", "the network is the control", "the guard is the door",
                       "`sandbox.py status`", "`sandbox.py down`", "a tool that ignores its proxy setting"):
            self.has(text, needle)
        scanners = flat(self.SEC / "references/scanners.md")
        for needle in ("## Dynamic scanners", "`zap`", "`nuclei`", "`dalfox`", "`squid`", "references/zap.md",
                       "references/nuclei.md", "references/confirmation.md", "references/network.md"):
            self.has(scanners, needle.replace("references/", ""))
        self.assertIn("references/network.md", flat(self.SEC / "SKILL.md"))
        self.assertIn("(references/network.md)", flat(self.SEC / "SKILL.md"))

    def test_the_zap_reference_says_a_killed_wrapper_leaves_its_env_file(self):                 # ledger 210
        text = flat(self.SEC / "references/zap.md")
        for needle in ("SIGKILL", "temporary folder", "mode-0600 file"):
            self.has(text, needle)

    def test_findings_format_matches_the_report_and_the_value_scrub(self):                      # ledger 183 and 352
        text = flat(self.DEEP / "references/findings-format.md")
        self.assertNotIn("dynamic security is not in this", text)
        for needle in ("one row per dynamic scanner", "an ordinary word", "merge", "masked fingerprint"):
            self.has(text, needle)

    def test_the_role_matrix_docs_name_anonymous_and_the_privilege_limit(self):                 # ledger 285 and 307
        reference = flat(self.API / "references/role-matrix.md")
        skill = flat(self.API / "SKILL.md")
        self.assertNotIn("one role gives no foreign actor", reference)
        self.assertIn("Anonymous is always a foreign actor", reference)
        for text in (reference, skill):
            for needle in ("per role, not per operation", "--privileged", "bfla"):
                self.has(text, needle)
        self.assertIn("not reported", reference)
        self.assertIn("`role_matrix.py`", skill)
        rows = [r for r in self.API.joinpath("SKILL.md").read_text(encoding="utf-8").splitlines() if r.startswith("| `role_matrix.py` |")]
        self.assertEqual(len(rows), 1)

    def test_the_hurl_reference_says_free_text_with_file_comma_is_refused(self):                # ledger 341
        text = flat(self.API / "references/hurl.md")
        for needle in ("free text", "over-refusal", "directly before `file`", "[Multipart]", "[Form]", "[Asserts]", "[Captures]"):
            self.has(text, needle)

    def test_the_web_skill_names_every_refused_name_and_stores_by_candidate_id(self):          # ledger 479
        text = flat(PLUGIN / "skills/web-qa/SKILL.md")
        for needle in ("`process` (other than `process.env`)", "`module`", "`eval`", "`Function`", "`getBuiltinModule`", "`binding`",
                       "`createRequire`", "`import.meta`", "`findings.py add --candidate`"):
            self.has(text, needle)
        self.assertNotIn("findings.py add --file", text)

    def test_the_run_section_has_a_dynamic_step_between_the_surfaces_and_the_verification(self):   # final review minor 6
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        run = skill.split("## Run")[1].split("## Plan and budget")[0]
        steps = {int(m.group(1)): m.group(2) for m in re.finditer(r"^(\d+)\. \*\*([^*]+)\*\*", run, re.M)}
        self.assertEqual([steps[n] for n in range(7, 11)], ["Surfaces.", "Dynamic security.", "Verification.", "Codify."])
        self.assertEqual(steps[13], "End.")
        dynamic = " ".join(run.split("8. **Dynamic security.**")[1].split("9. **Verification.**")[0].split())
        for needle in ("zap_cmd.py", "nuclei_cmd.py", "dast_import.py", "role_matrix.py", "`DAST-`", "active-scan",
                       "A project without a Compose file", "`--target` of a staging host", "skipped task", "needs the human's yes"):
            self.has(dynamic, needle)
        flat_skill = " ".join(skill.split())
        for needle in ("(step 9 of [Run](#run))", "(step 12 of [Run](#run))", "steps 6 to 9 use the plugin's agents",
                       "security surfaces (static and dynamic)", "`security` (static and dynamic)"):
            self.has(flat_skill, needle)
        self.assertNotIn("the static half of `security`", flat_skill)
        scenario = flat(PLUGIN / "skills/examples/references/scenarios/web-and-api-run.md")
        self.assertIn("regression tests (step 10)", scenario)
        self.assertIn("thirteen ordered steps", flat(PLUGIN / "README.md"))

    def test_no_eval_still_says_a_staging_scan_is_refused_for_lack_of_a_version(self):          # staging runs through the egress proxy now
        text = flat(self.API / "evals/evals.json")
        self.assertNotIn("in this version", text)
        self.assertNotIn("run only against a port of the run's own Compose sandbox", text)
        evals = flat(self.SEC / "evals/evals.json")
        self.assertNotIn("not in this version", evals)
        self.assertNotIn("leased machine", evals)

    def test_everything_that_uses_the_egress_proxy_runs_one_at_a_time_and_security_comes_last(self):   # task 15, fix round 1
        """`egress.start` has one caller, `scanrun.session`, and `scanrun.session` is called by api_cmd, zap_cmd, nuclei_cmd and dast_cmd
        (the role matrix sends its cells through api_cmd's Hurl run); the web surface never starts the proxy. A second start replaces the
        first, so those never run together, and the security explorer starts after the web and api explorers have finished."""
        import subprocess
        callers = subprocess.run(["grep", "-rlE", r"scanrun\.session\(|with scanrun\.session", str(PLUGIN / "skills")],
                                 capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(pathlib.Path(c).name for c in callers if c.endswith(".py")),
                         ["api_cmd.py", "dast_cmd.py", "nuclei_cmd.py", "zap_cmd.py"])
        rule_files = {"deep-qa SKILL": flat(self.DEEP / "SKILL.md"), "network.md": flat(self.SEC / "references/network.md"),
                      "security-qa SKILL": flat(self.SEC / "SKILL.md"), "README": flat(PLUGIN / "README.md")}
        for name, text in rule_files.items():
            self.has(text, "one at a time per run")
            self.has(text, "after the web and api explorers have finished")
            for script in ("`api_cmd.py`", "`zap_cmd.py`", "`nuclei_cmd.py`", "`dast_cmd.py"):
                self.has(text, script)
            self.assertNotIn("security) in parallel", text, name)
        self.assertNotIn("(web, api and, when step 8 applies, security)", rule_files["deep-qa SKILL"])
        self.has(rule_files["deep-qa SKILL"], "The web explorer and verifier do not use the proxy")

    def test_the_residual_risk_line_does_not_say_the_networks_close_a_docker_run_by_hand(self):
        text = flat(PLUGIN / "README.md")
        line = text.split("An agent can still start `docker run` or a script outside the guard.")[1].split(" - The hook is a second layer")[0]
        self.has(line, "network limits do not close this risk")
        self.has(line, "test accounts without extra rights")
        self.assertNotIn("they hold the plugin's own containers, not one the agent starts itself", line)
        self.has(flat(self.SEC / "references/network.md"), "an agent without the hook can still run `docker run` by hand")

    def test_the_guard_skill_describes_the_hook_and_the_class_rule_as_they_are_now(self):
        text = flat(PLUGIN / "skills/qa-guard/SKILL.md")
        for needle in ("256 KiB", "decoded", "no exemption for the importers", "`IMPORTER_PATHS` in `skills/qa-guard/scripts/tools.py`", "exact path"):
            self.has(text, needle)
        self.assertNotIn("fixed in", text)


MOBILE_SCRIPTS = {"device.py": device, "build_app.py": build_app, "maestro_cmd.py": maestro_cmd, "mobile_results.py": mobile_results,
                  "monkey_cmd.py": monkey_cmd, "mobsec_cmd.py": mobsec_cmd, "traffic_cmd.py": traffic_cmd, "lease.py": lease}
RE_CLAUSE = re.compile(r"[;|]|\.\s")
RE_LEASE_WORD = re.compile(r"\blease|\brented machine|\bremote-kvm", re.I)


def public_option_strings(parser) -> Iterator[str]:
    """`option_strings` without the options of a sub-command whose help is suppressed (`lease.py bookkeep` and `deadline-sleeper` are the timer's own)."""
    import argparse
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            hidden = {choice.dest for choice in action._choices_actions if choice.help is argparse.SUPPRESS}
            for name, sub in action.choices.items():
                if name not in hidden:
                    yield from public_option_strings(sub)
        for option in action.option_strings:
            if option.startswith("--") and option != "--help":
                yield option


class MobileDocs(unittest.TestCase):                                     # plan 4, task 17
    MOBILE = PLUGIN / "skills/mobile-qa"
    DEEP = PLUGIN / "skills/deep-qa"

    def has(self, text, needle):
        if needle not in text:
            self.fail("missing: %s" % needle)

    def test_every_mobile_command_in_the_docs_parses(self):
        """Each script of plan 4 has a documented command that its own parser accepts, and every option its parser defines is named somewhere."""
        seen = {}
        for where, number, line in documented_commands():
            name, _rest = parse_arguments(line)
            seen.setdefault(name, []).append((where, number, line))
        for name, module in MOBILE_SCRIPTS.items():
            self.assertTrue(seen.get(name), "%s has no documented command" % name)
            for where, number, line in seen[name]:
                self.assertTrue(parses(line), "%s:%d %s" % (where, number, line))
        for name in ("device.py", "build_app.py", "maestro_cmd.py", "mobile_results.py", "monkey_cmd.py", "mobsec_cmd.py", "traffic_cmd.py"):
            self.assertIn("skills/mobile-qa/SKILL.md", {where for where, _n, _l in seen[name]}, name)
        self.assertIn("skills/deep-qa/SKILL.md", {where for where, _n, _l in seen["lease.py"]})
        docs = " ".join(flat(path) for path in markdown_files())
        missing = sorted({"%s %s" % (name, option) for name, module in MOBILE_SCRIPTS.items()
                          for option in public_option_strings(module.build_parser()) if option not in docs})
        self.assertEqual(missing, [], "options no document names")

    def test_no_doc_says_leases_or_remote_kvm_wait_for_plan_6(self):
        """Rented machines and `remote-kvm` are plan 4. The remote Docker engine and the separate scan server are still plan 6."""
        offences = []
        for path in markdown_files() + [PLUGIN / "README.md"]:
            for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
                for clause in RE_CLAUSE.split(line):
                    if "plan 6" in clause and RE_LEASE_WORD.search(clause):
                        offences.append("%s:%d %s" % (path.relative_to(PLUGIN), number, clause.strip()[:100]))
        self.assertEqual(offences, [])
        readme_rows = {}                                                  # the plan table of the README: a row is named by the number in its first cell
        for line in (PLUGIN / "README.md").read_text(encoding="utf-8").split("\n"):
            cell = re.match(r"^\|\s*(\d+)\s*\|(.*)$", line)
            if cell:
                readme_rows[int(cell.group(1))] = cell.group(2)
        self.assertEqual(sorted(readme_rows), [3, 4, 5, 6])
        self.assertIsNone(RE_LEASE_WORD.search(readme_rows[6]), readme_rows[6])
        for needle in ("remote Docker host", "five pilots", "Strix"):                                         # 1.0.0: plan 6 is done, and the row names what it built and what stays out
            self.has(readme_rows[6], needle)
        for needle in ("`local-kvm`", "`remote-kvm`", "`mac-ssh`", "Namespace", "Scaleway Mac mini", "Cloud device farms are not part of it"):
            self.has(readme_rows[4], needle)
        self.assertNotIn("cloud device backends", readme_rows[4])
        self.has(flat(self.DEEP / "references/environment.md"), "`remote Docker engine: run the work on a leased Docker host (remote.py)`")
        self.has(flat(PLUGIN / "README.md"), "the remote Docker host session came with plan 6, in 1.0.0")
        self.has(flat(PLUGIN / "README.md"), "rented machines for the mobile devices came with plan 4, in 0.4.0")
        self.has(flat(self.DEEP / "references/environment.md"), "A rented machine (`lease.py`, plan 4) is not a remote engine")

    def test_run_steps_are_not_renumbered(self):
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        run = skill.split("## Run")[1].split("## Plan and budget")[0]
        numbered = [int(m.group(1)) for m in re.finditer(r"^(\d+)\. \*\*", run, re.M)]
        self.assertEqual(numbered, list(range(1, 14)))
        extra = [m.group(1) for m in re.finditer(r"^(\d+[a-c])\. \*\*", run, re.M)]
        self.assertEqual(extra, ["4a", "7a", "7b", "7c", "10a"])                  # plan 5 adds 7a, 7b and 7c; nothing is renumbered
        order = {m.group(1): m.start() for m in re.finditer(r"^(\d+a?)\. \*\*", run, re.M)}
        self.assertLess(order["4"], order["4a"])
        self.assertLess(order["4a"], order["5"])
        self.assertLess(order["10"], order["10a"])                      # final fix wave B1: the machines are deleted before the report is built, or the report shows them RUNNING
        self.assertLess(order["10a"], order["11"])
        self.assertLess(order["11"], order["12"])
        step5 = skill.split("5. **Sandbox.**")[1].split("6. **Model and exploration.**")[0]          # 4a, 5 and 7 are read in order: step 5 says when to build and start the device
        for needle in ("now build the app (`build_app.py ...`) and run `device.py up` (4a)", "build_app.py\" build-android-debug", "build_app.py\" build-ios-simulator"):
            self.has(" ".join(step5.split()), needle)
        step7 = " ".join(skill.split("7. **Surfaces.**")[1].split("8. **Dynamic security.**")[0].split())
        self.has(step7, "builds the app and starts the device (the last lines of step 5)")
        self.assertNotIn("starts the device (4a)", step7)

    def test_the_run_steps_rent_check_and_delete_every_kind_of_machine(self):          # PF-C23 and the lease steps
        run = flat(self.DEEP / "SKILL.md").split("4a. **Machine and device.**")[1].split("5. **Sandbox.**")[0]
        for needle in ("lease.py\" sweep", "this only reads", "`elastic-metal`", "`namespace-macos`", "`apple-silicon`", "`--duration`", "`NSC_TOKEN_FILE`",
                       "`nsc login`", "`deletable_at`", "Apple's 24 hour minimum", "prints the price and exits 3", "the owner's budget applies", "`lease_budget_eur`",
                       "only after their yes", "`prepare`", "deletes the machine when it fails", "one device at a time"):
            self.has(run, needle)
        self.assertLess(run.index("sweep"), run.index("create"))                    # a forgotten machine is found before anything new is rented
        for needle in ("It does **not** see a Namespace instance", "`sweep --kind namespace-macos` without `--run` lists every instance labelled", "`app=deep-qa`", "deletes nothing",
                       "`--delete` destroys them and needs `--run`", "`status` prints every lease record with its `run_id` and `kind`"):
            self.has(run, needle)
        for stale in ("no `lease.py` command lists them across runs", "`sweep --kind namespace-macos` needs `--run`"):
            self.assertNotIn(stale, run)
        self.assertNotIn("names the leases of the run", flat(self.DEEP / "SKILL.md"))
        self.has(flat(self.DEEP / "SKILL.md"), "`lease.py status` lists every lease record, each with its `run_id`")
        self.has(run, "who destroys it with their own `nsc`")                                   # final fix wave C11: an instance whose run folder is gone
        end = flat(self.DEEP / "SKILL.md").split("10a. **Device down, machines deleted.**")[1].split("11. **Report.**")[0]
        for needle in ("device.py\" down", "lease.py\" delete --lease", "lease.py\" sweep", "--kind namespace-macos", "expects nothing left", "never deletes a machine",
                       "`deletable_at`", "`scheduled`", "`RUNNING`", "on every path of the run", "who destroys it with their own `nsc destroy ID --force`"):
            self.has(end, needle)
        self.has(flat(self.DEEP / "SKILL.md"), "`leases_remote`")

    def test_the_surfaces_section_no_longer_skips_android_and_ios_for_lack_of_a_skill(self):
        text = flat(self.DEEP / "SKILL.md")
        self.assertNotIn("(`android`, `ios`, `mcp`, `cli`, `telegram`)", text)
        self.has(text, "the mobile pair `android` and `ios`")
        self.has(text, "An `android` or `ios` task that cannot get a device is skipped")
        self.has(text, "Build the report only after the device is down and the leases are deleted (step 10a)")
        self.has(text, "take the sandbox down (step 12 of [Run](#run))")

    def test_run_steps_are_not_renumbered_and_7a_7b_7c_exist(self):                               # plan 5, task 22
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        run = skill.split("## Run")[1].split("## Plan and budget")[0]
        order = {m.group(1): m.start() for m in re.finditer(r"^(\d+[a-c]?)\. \*\*", run, re.M)}
        self.assertEqual(list(order), ["1", "2", "3", "4", "4a", "5", "6", "7", "7a", "7b", "7c", "8", "9", "10", "10a", "11", "12", "13"])
        self.assertEqual(sorted(order.values()), list(order.values()))
        flat_run = " ".join(run.split())
        a = flat_run.split("7a. **MCP server.**")[1].split("7b. **Command line")[0]
        for needle in ("`mcp` task", "`mcp:<name>`", "loopback `host` target", "The orchestrator starts the server and ends it in step 12", "the `mcp` explorer and the verifier never run `up` or `down`",
                       "`era_mismatch`", "`ERA`", "`mcp_baseline.py accept`", "`--yes` after their yes", "mcp-qa", "`description-lint`", "go to the triager", "mcp_cmd.py\" up --run", "mcp_cmd.py\" down --run"):
            self.has(a, needle)
        b = flat_run.split("7b. **Command line and terminal programs.**")[1].split("7c. **Telegram bot.**")[0]
        for needle in ("`cli` task", "target runner", "starts nothing", "`cli_discover.py tree`, then `flags`", "makes the static `flag-drift` candidates", "`--framework`", "`detect.strongest_cli_framework`", "`codify.py plan`", "`cli_cmd.py regress`", "only a file that passed counts", "`flag-drift`", "cli-qa"):
            self.has(b, needle)
        c = flat_run.split("7c. **Telegram bot.**")[1].split("8. **Dynamic security.**")[0]
        for needle in ("`telegram` task", "`bot:@<name>`", "the offline layers only", "relay record mode, HTTP and seam cases, Mini App `initData`", "parked", "`~~tg-user`", "relay", "`pending_log`", "`tg_http.py judge`", "`TG_TEST_API_ID` and `TG_TEST_API_HASH`", "skipped task",
                       "never a pass", "the explorer reports it in `blocked`", "A `webhook-secret` candidate is not replayed by the verifier", "stays a candidate", "`tg_purge.py purge`", "`tg_accounts.py down`", "After the report (step 11)", "`tg-rule-*`", "telegram-qa"):
            self.has(c, needle)
        step5 = flat_run.split("5. **Sandbox.**")[1].split("6. **Model and exploration.**")[0]                  # the bot-relay line and the stdio-bridge line
        for needle in ("`tg_relay.py up --mode record`", "`tg_relay.py attach`", "the one container with a route out", "`mcp_cmd.py up` starts the server behind the stdio bridge"):
            self.has(step5, needle)
        flags_lines = [line for where, _n, line in documented_commands() if where == "agents/explorer.md" and "cli_discover.py" in line and " flags " in line]
        self.assertEqual(len(flags_lines), 1)
        self.assertTrue(parses(flags_lines[0]), flags_lines[0])                               # fix round 1: the line the explorer gets is accepted by the real parser
        self.assertFalse(parses(flags_lines[0].replace(" flags ", " flags --no-such-option ")))
        agents = flat(self.DEEP / "references/pipeline.md").split("## Dispatching the agents")[1]                  # lane codify6: the dispatch rules moved to the pipeline reference
        for needle in ("`MCP_TARGET`", "`ERA`", "`CLI_TARGET`", "`CLI_FRAMEWORK`", "`TG_BOT`", "`ROLE_A` and `ROLE_B`", "one each for the dynamic `MCP-`, `CLI-` and `TG-` ids", "`tg_rules.py scan`", "static `MCP-`, `CLI-` and `TG-` candidates"):
            self.has(agents, needle)
        end = flat_run.split("12. **Sandbox down.**")[1].split("13. **End.**")[0]
        for needle in ("mcp_cmd.py\" down", "tui_cmd.py\" down", "tg_relay.py\" down", "tg_purge.py\" purge", "tg_accounts.py\" down", "sandbox.py\" down"):
            self.has(end, needle)
        self.assertLess(end.index("tg_purge.py"), end.index("sandbox.py\" down"))
        self.assertLess(skill.count("\n"), 500)
        self.assertLess(skill.index("11. **Report.**"), skill.index("12. **Sandbox down.**"))

    def test_the_surfaces_section_no_longer_skips_mcp_cli_and_telegram(self):                      # plan 5, task 22
        text = flat(self.DEEP / "SKILL.md")
        surfaces = text.split("## Surfaces")[1].split("## Findings")[0]
        for needle in ("`mcp` ([mcp-qa](../mcp-qa/SKILL.md))", "`cli` ([cli-qa](../cli-qa/SKILL.md))", "`telegram` ([telegram-qa](../telegram-qa/SKILL.md))", "the three of plan 5",
                       "the Telegram accounts layer (the test-DC class is parked: the test DCs are closed to new accounts", "no surface skill in this version"):
            self.has(surfaces, needle)
        self.assertNotIn("that this version does not cover", surfaces)
        self.assertNotRegex(surfaces, r"not cover \(`mcp`")
        run = text.split("## Run")[1].split("## Plan and budget")[0]
        self.assertNotIn("`mcp`, `cli` and `telegram` are skipped", run)
        self.has(run, "`mcp`, `cli` or `telegram` for a target of that kind")
        intro = text.split("## Paths")[0]
        for needle in ("MCP server, command-line and Telegram bot surfaces", "security surfaces (static and dynamic)"):
            self.has(intro, needle)
        # the report path for a missing skill file stays (tests/test_report.py removes a real file in a temporary copy)
        self.has(surfaces, "(the doctor reports `skill_installed`)")

    def test_candidate_prefixes_in_step_9_and_findings_name_mcp_cli_and_tg(self):                  # plan 5, task 22
        text = flat(self.DEEP / "SKILL.md")
        step9 = text.split("9. **Verification.**")[1].split("10. **Codify.**")[0]
        for needle in ("`MCP-`, `CLI-` or `TG-`", "the static `MCP-`, `CLI-` and `TG-` ones", "`description-lint`", "`flag-drift`", "`tg-rule-*`", "A static candidate is never replayed",
                       "a Telegram account case at most once"):
            self.has(step9, needle)
        findings_section = text.split("## Findings")[1].split("## Report")[0]
        for needle in ("`MCP-`, `CLI-` or `TG-` id", "so the triager stores it", "the verifier's own count"):
            self.has(findings_section, needle)
        reference = flat(self.DEEP / "references/findings-format.md")
        for needle in ("`MCP-`, `CLI-` or `TG-` id", "the triager stores the static `SEC-`, `MCP-`, `CLI-` and `TG-` candidates"):
            self.has(reference, needle)
        for surface in ("mcp", "cli", "telegram"):                                              # the oracles the doc calls static are the finding rules' own
            self.has(flat(self.DEEP / "references/findings-format.md"), surface)
        import findings as findings_module
        for oracle in ("description-lint", "rug-pull", "excessive-permissions", "flag-drift", "tg-rule-token"):
            self.assertIn(oracle, findings_module.STATIC_ORACLES, oracle)

    def test_pipeline_says_plan_5_builds_mcp_cli_and_telegram_and_plan_6_the_llm_surfaces(self):  # plan 5, task 22
        pipeline = flat(self.DEEP / "references/pipeline.md")
        row = next(r for r in (self.DEEP / "references/pipeline.md").read_text(encoding="utf-8").splitlines() if r.startswith("| 5. Flows"))
        self.has(row, "plan 5 builds MCP, CLI and Telegram")
        self.has(pipeline, "the MCP, CLI and Telegram surfaces (plan 5)")
        self.has(pipeline, "The LLM surfaces of the target (garak, PyRIT, promptfoo) are plan 6")
        self.assertNotIn("(Android, iOS, MCP, CLI, Telegram) are marked `skipped`", pipeline)
        self.assertNotRegex(pipeline, r"other surfaces[^.]*skipped")
        self.has(pipeline, "A detected surface whose skill is not installed is marked `skipped` with the reason `no surface skill in this version`")

    def test_no_doc_says_the_remote_docker_engine_or_the_scan_server_moved(self):                     # they stay plan 6
        offences = []
        for path in markdown_files() + [PLUGIN / "README.md"]:
            for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
                for clause in RE_CLAUSE.split(line):
                    if re.search(r"remote (Docker )?(engine|host)|scan server|separate scan", clause, re.I) and re.search(r"plan 5", clause, re.I):
                        offences.append("%s:%d %s" % (path.relative_to(PLUGIN), number, clause.strip()[:100]))
        self.assertEqual(offences, [])
        self.has(flat(self.DEEP / "references/environment.md"), "`remote Docker engine: run the work on a leased Docker host (remote.py)`")
        self.has(flat(PLUGIN / "README.md"), "the remote Docker host session came with plan 6, in 1.0.0")
        self.has(flat(self.DEEP / "references/pipeline.md"), "plan 6 adds remote Docker hosts")
        planted = "The separate scan server arrives in plan 5."                                          # the scan can fail
        self.assertTrue(re.search(r"scan server", planted, re.I) and re.search(r"plan 5", planted, re.I))

    def test_the_first_run_scenario_says_every_surface_skill_is_installed(self):                      # plan 5, task 22: L136, L140, L176 and the lines that followed them
        first = flat(PLUGIN / "skills/examples/references/scenarios/first-run.md")
        for stale in ("(skill not installed)", "the bot, MCP and CLI skills are not", "the bot has no skill in this version", "bot skills are not in this version",
                      "the bot has no skill", "no surface skill in this version"):
            self.assertNotIn(stale, first, stale)
        for needle in ("mcp limited [-] docker: lint and probes only", "(skill installed)", "Every surface skill is part of this version",
                       "limited [-] offline layers (code rules, handlers, HTTP and seam cases, Mini App initData); a live account check goes through a driver bound to ~~tg-user (skill installed)", "`t04`, the bot, with the reason `no Docker engine: the bot's runner and the relay need one`"):
            self.has(first, needle)
        text = (PLUGIN / "skills/examples/references/scenarios/first-run.md").read_text(encoding="utf-8")
        rows = [line for line in text.split("\n") if re.match(r"  (mcp|cli|telegram)\s+(ok|limited|unavailable)", line)]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row.endswith("(skill installed)") for row in rows), rows)

    def test_the_mobile_skill_states_what_the_live_runs_settled(self):
        text = flat(self.MOBILE / "SKILL.md")
        for needle in ("**An Expo or React Native simulator build is Release**", "No script URL provided", "Maestro over bare ssh with no GUI session works",
                       "A Namespace gateway refuses port forwarding", "through the Mac's own sshd", "a custom-scheme `openLink` is not allowed on iOS",
                       "Monkey | yes | **no**, Android only", "Traffic capture and the API draft | yes | **no**, Android only",
                       "`android:/ui.Login`", "android:/<class relative to the package>"):
            self.has(text, needle)
        ios = flat(self.MOBILE / "references/ios-mac.md")
        for needle in ("**the gateway refuses port forwarding**", "## Current limits", "**Monkey is Android only.**", "**The traffic capture is Android only.**",
                       "**A custom-scheme deep link is refused in an iOS flow.**", "**observed on 2026-12-12, not a rule:**", "SDK 58", "SDK 54"):
            self.has(ios, needle)
        self.assertNotIn("the iOS run uses SDK 54", ios)

    def test_a_device_lost_run_is_run_once_more_and_a_second_loss_is_infrastructure(self):
        text = flat(self.MOBILE / "SKILL.md")
        for needle in ("`device-lost`", "does not run the flow again", "run the flow **once more** through the guard",
                       "A second loss of the same flow in a row is an infrastructure problem", "never as a finding about the app"):
            self.has(text, needle)
        self.has(flat(self.MOBILE / "references/maestro.md"), "a second loss of the same flow in a row")
        self.has(text, "the orchestrator runs `down` and then `up`")
        self.has(flat(self.MOBILE / "references/maestro.md"), "the orchestrator, not an explorer or a verifier, runs `device.py down`")
        self.assertNotIn("Task 17 carries", flat(self.MOBILE / "references/maestro.md"))
        for agent in ("explorer", "verifier"):
            self.has(flat(AGENTS / (agent + ".md")), "device-lost")

    def test_activity_nodes_are_spelled_relative_to_the_package_everywhere(self):
        for path in markdown_files() + [PLUGIN / "skills/examples/references/scenarios/mobile-run.md"]:
            for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
                for node in re.findall(r"android:/([A-Za-z0-9_.$#]+)", line):
                    self.assertFalse(node.startswith("com.") or node.startswith("."), "%s:%d %s" % (path.relative_to(PLUGIN), number, line.strip()[:100]))
        self.has(flat(self.DEEP / "references/app-model.md"), "`android:/<class relative to the package>`")
        scenario = flat(PLUGIN / "skills/examples/references/scenarios/mobile-run.md")
        for needle in ("`android:/ui.Login`", "the class of an activity, written relative to the package", "lease.py\" sweep", "`device-lost`", "the verifier counts that itself",
                       "http://127.0.0.1:3000", "`10.0.2.2` is refused", "Pointing the app at the sandbox"):
            self.has(scenario, needle)

    def test_the_mobile_skill_says_how_the_app_reaches_the_sandbox(self):                # final fix wave B4
        text = flat(self.MOBILE / "SKILL.md")
        for needle in ("### Pointing the app at the sandbox", "`http://127.0.0.1:<port>`", "**`10.0.2.2` (the emulator's alias of its host) is refused**", "`adb reverse tcp:P tcp:P`",
                       "Allow cleartext HTTP to loopback", "`usesCleartextTraffic`", "backends: [http://127.0.0.1:<port>]"):
            self.has(text, needle)

    def test_the_other_surfaces_name_what_the_mobile_one_gives_them(self):
        security = (PLUGIN / "skills/security-qa/SKILL.md").read_text(encoding="utf-8")
        self.has(security, "## Mobile apps (static)")
        for needle in ("mobsec_cmd.py", "`SEC-` candidates with oracle `sast`", "MASTG-TEST-nnnn", "--network none", "MobSF"):
            self.has(flat(PLUGIN / "skills/security-qa/SKILL.md"), needle)
        api = flat(PLUGIN / "skills/api-qa/SKILL.md")
        for needle in ("traffic_cmd.py capture", "traffic_cmd.py openapi", "the role matrix and the other tools take it as a spec", "derived from traffic", "no capture on iOS yet"):
            self.has(api, needle)
        guard = flat(PLUGIN / "skills/qa-guard/SKILL.md")
        for needle in ("## Mobile apps", "`app:<package>`", "`--surface android`", "`xcrun simctl`", "`nsc ssh <instance> <command>`", "before `lease.py create --yes`",
                       "only the PreToolUse hook (`hooks/guard.py`) reads it", "the guard's `run` reads no `nsc ssh` command", "Only `lease.py create --yes` rents a machine"):
            self.has(guard, needle)
        self.assertNotIn("the guard reads the words after the instance id", guard)
        mobile = flat(self.MOBILE / "SKILL.md")                                           # jadx feeds mobsfscan; it is not a source of candidates
        self.has(mobile, "mobsfscan and MobSF (static); jadx only leaves decompiled sources and a file list, which mobsfscan reads again")
        self.assertNotIn("mobsfscan, MobSF and jadx (static)", mobile)
        self.has(flat(PLUGIN / "skills/security-qa/SKILL.md"), "| jadx | decompiles an APK; no candidates of its own")
        self.assertNotIn("| MobSF (offline), jadx |", flat(PLUGIN / "skills/security-qa/SKILL.md"))

    def test_the_examples_skill_lists_the_mobile_scenario(self):
        skill = flat(PLUGIN / "skills/examples/SKILL.md")
        self.has(skill, "Eight scenarios")
        for name in ("mobile-run", "mcp-run", "cli-run", "telegram-run"):
            self.has(skill, "references/scenarios/%s.md" % name)
            self.assertTrue((PLUGIN / "skills/examples/references/scenarios" / (name + ".md")).is_file(), name)
        self.has(skill, "references/scenarios/mobile-run.md")
        self.assertTrue((PLUGIN / "skills/examples/references/scenarios/mobile-run.md").is_file())
        first = flat(PLUGIN / "skills/examples/references/scenarios/first-run.md")
        self.assertNotIn("the mobile, bot, MCP and CLI skills are not", first)
        self.has(first, "no device: no KVM, no host and no Scaleway keys")

    def test_every_scope_block_of_the_example_scenarios_is_a_valid_scope(self):
        """A scenario that says "the scope is saved" shows a scope the real parser accepts: no dropped target, no error. A block that is only an excerpt gets `version: 1`."""
        import scope
        seen = []
        for path in sorted((PLUGIN / "skills/examples/references/scenarios").glob("*.md")):
            for match in re.finditer(r"^```yaml\n(.*?)^```", path.read_text(encoding="utf-8"), re.S | re.M):
                block = match.group(1)
                if not re.search(r"^targets:", block, re.M):
                    continue
                if not re.search(r"^version:", block, re.M):
                    block = "version: 1\n" + block
                environ = {name: ("@acmeshopbot" if "BOT" in name else "com.example.shop") for name in re.findall(r"\$\{(\w+)\}", block)}
                parsed = scope.parse_scope(block, environ)
                self.assertEqual(parsed.errors, (), "%s: %s" % (path.name, parsed.errors))
                declared = len(re.findall(r"^  - id:", block, re.M))
                self.assertEqual(len(parsed.targets), declared, path.name)
                seen.append(path.name)
        self.assertIn("mobile-run.md", seen)
        for name in ("mcp-run.md", "cli-run.md", "telegram-run.md"):
            self.assertIn(name, seen)
        self.assertIn("first-run.md", seen)
        self.assertIn("production-approval.md", seen)
        text = (PLUGIN / "skills/examples/references/scenarios/mobile-run.md").read_text(encoding="utf-8")
        self.assertIn("    match: com.example.shop\n", text)
        self.assertNotIn("match: app:", text)

    def test_every_doc_scope_block_with_run_keys_parses(self):                  # plan 5, task 3
        """A scope block in any plugin document that carries a launch key (`run`, `service`, `binary`, `transport`, `port`, `path` under a target) is read by the
        real parser: no unknown key, no dropped target. A block that still holds the draft's `CHANGE-ME` may fail on that placeholder alone."""
        import scope
        launch = re.compile(r"^    (?:run|service|binary|transport|port|path):", re.M)
        seen = []
        for path in sorted(PLUGIN.rglob("*.md")):
            if "fixtures" in path.parts:
                continue
            for match in re.finditer(r"^```yaml\n(.*?)^```", path.read_text(encoding="utf-8"), re.S | re.M):
                block = match.group(1)
                if not re.search(r"^targets:", block, re.M) or not launch.search(block):
                    continue
                if not re.search(r"^version:", block, re.M):
                    block = "version: 1\n" + block
                environ = {name: ("@acmeshopbot" if "BOT" in name else "com.example.shop") for name in re.findall(r"\$\{(\w+)\}", block)}
                parsed = scope.parse_scope(block, environ)
                if "CHANGE-ME" in block:
                    self.assertTrue(parsed.errors and all("CHANGE-ME" in e for e in parsed.errors), "%s: %s" % (path.name, parsed.errors))
                else:
                    self.assertEqual(parsed.errors, (), "%s: %s" % (path.name, parsed.errors))
                    self.assertEqual(len(parsed.targets), len(re.findall(r"^  - id:", block, re.M)), path.name)
                seen.append((path.name, tuple(sorted({t.kind for t in parsed.targets if t.kind in ("mcp", "cli")}))))
        self.assertIn(("scope-format.md", ("cli", "mcp")), seen)
        shown = scope.parse_scope((PLUGIN / "skills/qa-guard/references/scope-format.md").read_text(encoding="utf-8").split("```yaml\n", 1)[1].split("```", 1)[0],
                                  {"QA_ADMIN_USER": "x", "QA_ADMIN_PASSWORD": "y"})
        self.assertEqual(shown.errors, ())
        by = {t.id: t for t in shown.targets}
        self.assertEqual((by["shop-mcp"].run, by["shop-mcp"].service, by["shop-mcp"].transport), (("node", "dist/server.js"), "mcp", "stdio"))
        self.assertEqual((by["shop-mcp-http"].transport, by["shop-mcp-http"].port, by["shop-mcp-http"].path, by["shop-mcp-http"].run), ("http", 8080, "/mcp", ()))
        self.assertEqual((by["shopctl"].run, by["shopctl"].binary, by["shopctl"].service), (("shopctl",), "dist/shopctl", None))

    def test_the_scope_reference_documents_every_launch_key_and_the_placeholder(self):
        text = flat(PLUGIN / "skills/qa-guard/references/scope-format.md")
        for key in ("run", "service", "binary", "transport", "port", "path"):
            self.assertRegex(text, r"\| `%s` \| `(?:mcp|cli|mcp` and `cli)` " % key, key)
        for needle in ("`CHANGE-ME` is the draft's placeholder", "a drafted scope stays unconfirmed until the human replaces every one", "never a shell line",
                       "no command string goes to a shell or an interpreter", "Known gaps, which this check does not close", "`tmux new sh`", "starts with a letter, a digit or an underscore", "no link on the way", "The guard reads the scope with the project root", "default `/mcp`", "## Starting an MCP server or a CLI"):
            self.has(text, needle)
        pipeline = flat(PLUGIN / "skills/deep-qa/references/pipeline.md")
        for needle in ("`ids.mcp`", "`detect.CLI_DISCOVERY`", "click, typer, argparse, commander and yargs are read from `--help` only"):
            self.has(pipeline, needle)

    def test_mobile_evals_have_enough_triggers_and_two_russian_true_cases(self):
        triggers = json.loads((self.MOBILE / "evals/triggers.json").read_text(encoding="utf-8"))
        true = [q for q in triggers if q["should_trigger"]]
        false = [q for q in triggers if not q["should_trigger"]]
        self.assertGreaterEqual(len(true), 8)
        self.assertGreaterEqual(len(false), 8)
        cyrillic = re.compile("[А-Яа-яЁё]")
        self.assertGreaterEqual(sum(1 for q in true if cyrillic.search(q["query"])), 2)
        covered = " ".join(q["query"].lower() for q in true)
        for word in ("android", "ios", "emulator", "monkey", "traffic", "mobsf"):
            self.assertIn(word, covered, word)
        quality = json.loads((self.MOBILE / "evals/evals.json").read_text(encoding="utf-8"))
        self.assertEqual(quality["skill_name"], "mobile-qa")
        ids = [e["id"] for e in quality["evals"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 6)
        for needed in ("second-device-loss-is-infrastructure", "ios-has-no-monkey-and-no-traffic-capture", "expo-simulator-build-is-release",
                       "a-lease-needs-the-price-and-a-yes"):
            self.assertIn(needed, ids)
        for case in quality["evals"]:
            self.assertGreaterEqual(len(case["expectations"]), 2, case["id"])
            self.assertFalse(cyrillic.search(json.dumps(case, ensure_ascii=False)), case["id"])          # Russian only as a quoted trigger phrase


PLAN5_MODULES = {"mcp_cmd.py": mcp_cmd, "mcp_results.py": mcp_results, "mcp_lint.py": mcp_lint, "mcp_probe.py": mcp_probe, "mcp_baseline.py": mcp_baseline,
                 "cli_discover.py": cli_discover, "cli_cmd.py": cli_cmd, "cli_results.py": cli_results, "tui_cmd.py": tui_cmd, "cli_fuzz.py": cli_fuzz,
                 "tg_relay.py": tg_relay, "tg_gen.py": tg_gen, "tg_cmd.py": tg_cmd, "tg_http.py": tg_http, "tg_rules.py": tg_rules, "tg_miniapp.py": tg_miniapp,
                 "tg_user.py": tg_user, "tg_accounts.py": tg_accounts, "tg_results.py": tg_results, "tg_purge.py": tg_purge}
PLAN5_NEEDS_A_QUOTED_TRIGGER = re.compile(r"'[^']{5,}'")


class SurfaceSkillDocs(unittest.TestCase):                                  # plan 5, task 21
    SKILLS = {name: PLUGIN / "skills" / name for name in SURFACE_SKILLS}
    CYRILLIC = re.compile("[А-Яа-яЁё]")

    def has(self, text, needle):
        if needle not in text:
            self.fail("missing: %s" % needle)

    def test_the_module_table_covers_every_plan5_script_that_has_a_documented_command(self):
        owned = {name for names in PLAN5_SCRIPTS.values() for name in names}
        self.assertEqual(owned, set(PLAN5_MODULES))
        for name in owned:
            self.assertIn(name, PARSERS, name)
            self.assertTrue(list(PLUGIN.glob("skills/*/scripts/" + name)), name)

    def test_every_plan5_command_in_the_docs_parses(self):
        """Each script of plan 5 has a documented command in the SKILL.md of its own skill that its own parser accepts, and every option its parser defines is named in the SKILL.md or the references of that script's own skill."""
        seen = {}
        for where, number, line in documented_commands():
            name, _rest = parse_arguments(line)
            seen.setdefault(name, []).append((where, number, line))
        for skill, names in PLAN5_SCRIPTS.items():
            for name in names:
                self.assertTrue(seen.get(name), "%s has no documented command" % name)
                for where, number, line in seen[name]:
                    self.assertTrue(parses(line), "%s:%d %s" % (where, number, line))
                self.assertIn("skills/%s/SKILL.md" % skill, {where for where, _n, _l in seen[name]}, name)
        def own_docs(skill):
            folder = PLUGIN / "skills" / skill
            return " ".join(flat(path) for path in [folder / "SKILL.md"] + sorted(folder.glob("references/**/*.md")))

        def undocumented(skill, name):
            docs = own_docs(skill)
            return sorted("%s %s" % (name, option) for option in public_option_strings(PLAN5_MODULES[name].build_parser()) if option not in docs)

        missing = [entry for skill, names in PLAN5_SCRIPTS.items() for name in names for entry in undocumented(skill, name)]
        self.assertEqual(missing, [], "options its own skill and references do not name")                      # an option named only for another script, or in another skill, does not count
        # the check can fail: an option that only a neighbouring skill names is missing for this one
        self.assertIn("tg_accounts.py --dc", undocumented("mcp-qa", "tg_accounts.py"))
        self.assertIn("cli_cmd.py --expect-exit", undocumented("telegram-qa", "cli_cmd.py"))

    def test_the_command_check_can_fail_and_reads_the_real_argv(self):
        known = parse_arguments('python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_cmd.py" conformance --run "$RUN" --requirements 2026-07-28')
        self.assertEqual(known, ("mcp_cmd.py", ["conformance", "--run", RUN_ID, "--requirements", "2026-07-28"]))
        for bad in ('python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_cmd.py" conformance --run "$RUN" --requirements 2020-01-01',      # a requirement set the parser does not know
                    'python3 "${CLAUDE_SKILL_DIR}/scripts/mcp_cmd.py" conformance --run "$RUN" --scenario x',                 # no requirement set: required
                    'python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . nosuchcommand --run "$RUN"',
                    'python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --case no-such-case',
                    'python3 "${CLAUDE_SKILL_DIR}/scripts/tg_purge.py" --root . purge --run "$RUN" --yes'):
            self.assertFalse(parses(bad), bad)
        self.assertTrue(parses('python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . bats --run "$RUN"'))                # the alias still parses
        self.assertTrue(parses('python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . regress --run "$RUN"'))

    def test_the_conformance_line_is_documented_and_the_subcommand_word_is_the_guards_own_reading(self):         # ledger 190
        lines = [line for where, _n, line in documented_commands() if where == "skills/mcp-qa/SKILL.md" and " conformance " in line]
        self.assertGreaterEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(parses(line), line)
        import tools
        self.assertEqual(tools.required_class(["python3", "mcp_cmd.py", "conformance", "--run", "R", "--requirements", "2026-07-28"]), "active-scan")        # the word that names the suite raises the class, which is right
        self.assertEqual(tools.required_class(["python3", "mcp_cmd.py", "--root", ".", "conformance", "--run", "R", "--requirements", "2025-11-25"]), "active-scan")

    def test_new_skill_descriptions_are_strict_yaml_and_under_300_characters(self):
        for name, folder in self.SKILLS.items():
            path = folder / "SKILL.md"
            block = frontmatter_block(path)
            self.assertIsNotNone(block, name)
            lines = block.split("\n")
            self.assertEqual([l.split(":", 1)[0] for l in lines if re.match(r"[A-Za-z]", l)], ["name", "description"], name)
            self.assertTrue(lines[1].startswith('description: "') and lines[1].endswith('"'), name)          # quoted, so no `: ` or ` #` inside can trip a parser
            data = yaml_or_subset(path)
            self.assertEqual(sorted(data), ["description", "name"], name)
            self.assertEqual(data["name"], name)
            self.assertIsInstance(data["description"], str)
            self.assertLess(len(data["description"]), 300, name)
            self.assertGreaterEqual(len(PLAN5_NEEDS_A_QUOTED_TRIGGER.findall(data["description"])), 3, name)
            self.assertFalse(self.CYRILLIC.search(path.read_text(encoding="utf-8")), name)                       # English only in plugins/
            self.assertLess(path.read_text(encoding="utf-8").count("\n"), 500, name)
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", path.read_text(encoding="utf-8"))
        try:
            import yaml
        except ImportError:
            return
        for name, folder in self.SKILLS.items():
            self.assertEqual(yaml.safe_load(frontmatter_block(folder / "SKILL.md"))["name"], name)
        self.assertRaises(yaml.YAMLError, yaml.safe_load, 'name: x\ndescription: Use for: a colon that is not quoted')          # the hazard the test above keeps out of the files

    def test_new_evals_have_enough_triggers_and_two_russian_true_cases(self):
        token = re.compile(TOKEN_SHAPE)
        wanted = {"mcp-qa": ("tool", "conformance", "poison", "inventory", "probe"),
                  "cli-qa": ("command", "fuzz", "tui", "flag", "terminal"),
                  "telegram-qa": ("telegram", "webhook", "initdata", "mini app", "bot")}
        for name, folder in self.SKILLS.items():
            triggers = json.loads((folder / "evals/triggers.json").read_text(encoding="utf-8"))
            self.assertLessEqual(len(triggers), 20, name)
            true = [q for q in triggers if q["should_trigger"]]
            false = [q for q in triggers if not q["should_trigger"]]
            self.assertGreaterEqual(len(true), 5, name)
            self.assertGreaterEqual(len(false), 5, name)
            self.assertEqual(len({q["query"] for q in triggers}), len(triggers), name)
            self.assertGreaterEqual(sum(1 for q in true if self.CYRILLIC.search(q["query"])), 2, name)
            covered = " ".join(q["query"].lower() for q in true)
            for word in wanted[name]:
                self.assertIn(word, covered, (name, word))
            quality = json.loads((folder / "evals/evals.json").read_text(encoding="utf-8"))
            self.assertEqual(quality["skill_name"], name)
            ids = [e["id"] for e in quality["evals"]]
            self.assertEqual(len(ids), len(set(ids)), name)
            self.assertGreaterEqual(len(ids), 6, name)
            for case in quality["evals"]:
                self.assertGreaterEqual(len(case["expectations"]), 2, case["id"])
                text = json.dumps(case, ensure_ascii=False)
                self.assertFalse(self.CYRILLIC.search(text), case["id"])                                       # Russian only as a quoted trigger phrase
                self.assertIsNone(token.search(text), case["id"])                                              # no token, no token-shaped string
                self.assertNotRegex(text, r"\+\d{9,}|\b\d{9,}\b", case["id"])                                  # no phone number or Telegram id
            raw = " ".join((folder / "evals" / f).read_text(encoding="utf-8") for f in ("evals.json", "triggers.json"))
            self.assertIsNone(token.search(raw), name)
        self.assertIsNotNone(token.search("123456789:AAH" + "a" * 32))                                          # the check can fail: a token-shaped string is seen
        self.assertIsNone(token.search("111111:fake-test-token"))
        mcp = json.loads((self.SKILLS["mcp-qa"] / "evals/evals.json").read_text(encoding="utf-8"))
        self.assertIn("an-http-target-is-unverified", [e["id"] for e in mcp["evals"]])
        telegram = json.loads((self.SKILLS["telegram-qa"] / "evals/evals.json").read_text(encoding="utf-8"))
        for needed in ("production-telegram-is-refused", "the-test-dc-class-is-pending", "the-miniapp-browser-run-is-pending"):
            self.assertIn(needed, [e["id"] for e in telegram["evals"]])

    def test_the_always_on_budget_holds_with_three_more_descriptions(self):
        descriptions = {path.parent.name: yaml_or_subset(path)["description"] for path in PLUGIN.glob("skills/*/SKILL.md")}
        self.assertEqual(len(descriptions), 10)
        agents = [yaml_or_subset_agent(path) for path in sorted(AGENTS.glob("*.md"))]
        everything = sum(len(d) for d in descriptions.values()) + sum(len(a) for a in agents)
        self.assertLess(everything / 3.5, 3000, "descriptions alone, at about 3.5 characters a token, are over the budget")       # a cheap bound that needs no claude CLI
        import shutil
        import subprocess
        repo = REPO
        runner = repo / "scripts/plugin_test.py"
        if shutil.which("claude") is None or not runner.is_file():
            self.skipTest("no claude CLI or no scripts/plugin_test.py: the always-on budget is read by `plugin_test.py --strict --check skill-budget`")
        python = sys.executable if sys.version_info >= (3, 11) else next((found for found in map(shutil.which, ("python3.15", "python3.14", "python3.13", "python3.12", "python3.11")) if found), None)
        if python is None:                                                                                    # the repository's runner reads `tomllib`, which is Python 3.11+ (the plugin's own floor is 3.10)
            self.skipTest("no Python 3.11+ to run scripts/plugin_test.py with")
        done = subprocess.run([python, "-B", str(runner), "--plugin", "stack-deep-qa", "--strict", "--check", "skill-budget", "--repo", str(repo)],
                              capture_output=True, text=True, timeout=300, cwd=str(repo))
        self.assertEqual(done.returncode, 0, done.stdout[-600:] + done.stderr[-300:])
        self.assertIn("0 fail, 0 warn", done.stdout)                                                          # a WARN fails under --strict

    def test_no_public_file_names_the_private_adapter_or_the_telegram_user_client(self):    # the brief's name for it ends in the client's own name; the scan looks for that name, so the test cannot carry it
        forbidden = private_names()
        self.assertIn("tg_" + "client", forbidden)                                                              # both spellings of the client's name
        scanned = 0
        roots = [PLUGIN, REPO / "tests/plugins/stack-deep-qa"]
        for root in roots:
            self.assertTrue(root.is_dir(), root)
            self.assertEqual(private_name_hits_in_names(root, forbidden), [], root.name)                       # final fix wave B8: a file or a folder NAMED after it is as much a mention as a line
            for path in sorted(root.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                data = path.read_bytes()
                if b"\0" in data[:8192]:                                                                       # a binary file; every other file is read, whatever its suffix
                    continue
                scanned += 1
                content = data.decode("utf-8", errors="replace").lower()
                for name in forbidden:
                    self.assertNotIn(name, content, (str(path.relative_to(root)), name))
        self.assertGreater(scanned, 500)
        import json
        market = next(p for p in json.loads((REPO / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"] if p["name"] == "stack-deep-qa")
        outside = {".env.example": (REPO / ".env.example").read_text(encoding="utf-8"),                      # the repository's own files that name this plugin, read from the checkout only
                   "marketplace.json (the plugin's entry)": json.dumps(market)}
        self.assertIn("stack-deep-qa", outside[".env.example"])
        self.assertEqual(market["name"], "stack-deep-qa")
        for label, content in outside.items():
            for name in forbidden:
                self.assertNotIn(name, content.lower(), (label, name))
        suffixes = {path.suffix for path in PLUGIN.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
        self.assertTrue({".yaml", ".sh", ".go", ".mjs", ".jsonl"} & suffixes, suffixes)                      # the files a suffix whitelist used to skip are in the scan
        for skill in SURFACE_SKILLS:
            text = " ".join(path.read_text(encoding="utf-8").lower() for path in (PLUGIN / "skills" / skill).rglob("*") if path.is_file() and path.suffix in (".md", ".json"))
            self.assertTrue(text, skill)
            self.assertNotIn("private add-on", text, skill)
        with tempfile.TemporaryDirectory() as tmp:                                                            # the name scan can fail: a planted file and a planted folder are both named
            tree = Path(tmp)
            (tree / ("notes-for-" + forbidden[0])).mkdir()
            (tree / "docs").mkdir()
            (tree / "docs" / ("the_" + forbidden[3].upper() + ".md")).write_text("clean text\n")
            (tree / "docs" / "fine.md").write_text("clean text\n")
            (tree / "__pycache__").mkdir()
            self.assertEqual(sorted(hit[0] for hit in private_name_hits_in_names(tree, forbidden)), ["docs/the_" + forbidden[3].upper() + ".md", "notes-for-" + forbidden[0]])
        for planted in ("a planted line names tg-" + "client here", "import tg_" + "client", "the deep-qa-" + "private plugin"):
            self.assertTrue([n for n in forbidden if n in planted], planted)                                  # the needles are the ones the scan looks for

    def test_every_scope_block_in_the_new_docs_is_parsed_by_the_real_parser(self):
        import scope
        expected = {PLUGIN / "skills/mcp-qa/SKILL.md": {"mcp", "host"}, PLUGIN / "skills/cli-qa/SKILL.md": {"cli"}, PLUGIN / "skills/telegram-qa/SKILL.md": {"bot", "url"},
                    PLUGIN / "skills/examples/references/scenarios/mcp-run.md": {"mcp", "host"}, PLUGIN / "skills/examples/references/scenarios/cli-run.md": {"cli"},
                    PLUGIN / "skills/examples/references/scenarios/telegram-run.md": {"bot", "url"}}
        for path, kinds in expected.items():
            blocks = [m.group(1) for m in re.finditer(r"^```yaml\n(.*?)^```", path.read_text(encoding="utf-8"), re.S | re.M) if re.search(r"^targets:", m.group(1), re.M)]
            self.assertTrue(blocks, path.name)
            for block in blocks:
                environ = {name: "@acmeshopbot" for name in re.findall(r"\$\{(\w+)\}", block)}
                parsed = scope.parse_scope(block, environ)
                self.assertEqual(parsed.errors, (), "%s: %s" % (path.name, parsed.errors))
                self.assertEqual(len(parsed.targets), len(re.findall(r"^  - id:", block, re.M)), path.name)
                self.assertEqual({t.kind for t in parsed.targets}, kinds, path.name)
                for target in parsed.targets:
                    if target.kind in ("mcp", "cli"):
                        self.assertTrue(target.run and (target.service or target.binary), (path.name, target.id))
        planted = "version: 1\ntargets:\n  - id: shopctl\n    kind: cli\n    match: shopctl\n    env: local\n    classes: [observe]\n    run: [shopctl]\n    binary: dist/shopctl\n    shell: bash\n"
        self.assertTrue(scope.parse_scope(planted, {}).errors)                                                  # the parser refuses a key it does not know, so the loop above can fail

    def test_the_mcp_skill_writes_the_lint_note_and_states_what_is_unverified(self):
        text = flat(self.SKILLS["mcp-qa"] / "SKILL.md")
        for needle in ("**The skill writes the lint's ledger note.**", "The importers spawn nothing and log nothing", "--event note --surface mcp", '"scanner": "mcp-lint"',
                       "**UNVERIFIED, pending a live check, never to be reported as passed:**", "every `http` target", "`auth-boundary`, `dns-rebinding` and `ssrf`",
                       "a TypeScript server behind the bridge", "`skipped_bridge`", "`era_mismatch`", "No payload corpus, no tape, no LLM judge",
                       "**loopback `host` target**", "There is no `--scenario`", "The verifier reproduces each one", "the count is the verifier's own"):
            self.has(text, needle)
        fences = [line for where, _n, line in documented_commands() if where == "skills/mcp-qa/SKILL.md"]
        notes = [l for l in fences if "ledger append" in l and "mcp-lint" in l]
        self.assertEqual(len(notes), 1)
        self.assertTrue(parses(notes[0]), notes[0])                                                    # the note is a command the guard's own parser accepts
        self.assertEqual(json.loads(re.search(r"--detail '(\{.*\})'", notes[0]).group(1))["scanner"], "mcp-lint")
        self.assertNotIn("tool poisoning is verified", text.lower())

    def test_the_cli_skill_passes_the_framework_and_writes_regress_with_bats_as_an_alias(self):
        text = flat(self.SKILLS["cli-qa"] / "SKILL.md")
        for needle in ("**Pass `--framework`.**", "`detect.strongest_cli_framework`", "`detect.CLI_DISCOVERY_ORDER`", "`cobra-complete`, `urfave-completion`, `argcomplete`, `clap-registration`, `help-only`, `tui`",
                       "`cli_cmd.py regress`", "`bats` stays an alias", "refuses unless the run's mode is `deep`", "never built", "`-h` is never a help request",
                       "**UNVERIFIED, pending a live check, never to be reported as passed:**", "clap's `COMPLETE=bash` output", "two identical reproductions", "Incomplete is not clean"):
            self.has(text, needle)
        fences = [line for where, _n, line in documented_commands() if where == "skills/cli-qa/SKILL.md"]
        self.assertTrue([l for l in fences if " regress " in l])
        self.assertTrue([l for l in fences if "--framework" in l and "cli_discover.py" in l])
        import tools
        for line in fences:
            words = shlex.split(line)
            self.assertNotIn("bats", {tools._base(w) for w in words}, line)                           # a documented line never carries the word the guard reads as a tool
        import detect
        self.assertEqual(detect.strongest_cli_framework(["click", "cobra", "argcomplete"]), "cobra")                    # the rule the skill states
        self.assertEqual(detect.CLI_DISCOVERY_ORDER, ("cobra-complete", "urfave-completion", "argcomplete", "clap-registration", "help-only", "tui"))

    def test_the_telegram_skill_keeps_the_guardrails_by_reference_and_names_what_is_pending(self):
        text = flat(self.SKILLS["telegram-qa"] / "SKILL.md")
        for needle in ("**Test environment only.**", "[tos](references/tos.md)", "[test-dc](references/test-dc.md)", "[tg-user-contract](references/tg-user-contract.md)", "`CONNECTORS.md`",
                       "**the Telegram test-DC class**", "**the Mini App browser run**", "stopped at the login", "none of this has run",
                       "**UNVERIFIED, pending a live check, never to be reported as passed:**", "`pending_log`", "**Purge after the report**", "exits 5 when a removal fails",
                       "vendored classic copy of `telegram-web-app.js` runs for real", "its method calls are not recorded", "**candidate** of low confidence (medium severity)"):
            self.has(text, needle)
        for copied in ("ghost mode", "self-destructing", "benchmarking", "save_chat_data", "Content Licensing", "Bot Platform Developer Terms"):
            self.assertNotIn(copied, text, copied)                                                                 # repeated by reference, not copied
        for host in ("api.telegram.org", "core.telegram.org", "telegram.org/"):
            for skill in SURFACE_SKILLS:
                self.assertNotIn(host, (self.SKILLS[skill] / "SKILL.md").read_text(encoding="utf-8"), (skill, host))
        for name in ("tos.md", "test-dc.md", "tg-user-contract.md"):
            self.assertTrue((self.SKILLS["telegram-qa"] / "references" / name).is_file(), name)
        self.assertNotRegex(text, r"(?i)test-dc class (?:passed|is verified|was verified)")

    def test_the_miniapp_carries_are_fixed_in_the_reference_and_the_stub(self):                       # ledger 495
        reference = flat(self.SKILLS["telegram-qa"] / "references/miniapp.md")
        self.assertNotIn("`initdata-in-url` (high)", reference)
        for needle in ("a candidate of low confidence and medium severity", "a vendored classic script runs for real", "its method calls are not recorded"):
            self.has(reference, needle)
        stub = (self.SKILLS["telegram-qa"] / "assets/telegram/miniapp/stub-webapp.js").read_text(encoding="utf-8")
        head = stub.split("(function () {")[0]
        self.assertNotIn("answers every request", head)
        self.has(head, "path `/js/telegram-web-app.js`")
        self.has(head, "runs for real")

    def test_the_telegram_skill_says_which_driver_refuses_production_and_which_layer_runs_through_the_guard(self):      # fix round 1, minors 3, 4, 5
        text = flat(self.SKILLS["telegram-qa"] / "SKILL.md")
        for needle in ("The plugin's own driver (`tg_user.py`) declares the test environment only and refuses a production bot target with exit 4. A driver that the user binds may declare production",
                       "`mutate` for `tg_user.py op` only", "only `op` runs through the guard, the relay and the accounts are logged infrastructure",
                       "No production Telegram through the plugin's own driver", "the test-side `getUpdates` on the test path", "`setWebhook` with its secret header on the test environment",
                       "**a real test client opening a Mini App**", "Node bots need packages outside the approved installs"):
            self.has(text, needle)
        self.assertNotIn("the same refusal stays when another driver is bound", text)                       # the skill no longer says what a bound driver does
        self.assertNotIn("this skill repeats none of them", text)
        contract = flat(self.SKILLS["telegram-qa"] / "references/tg-user-contract.md")
        self.has(contract, "The plugin's own driver declares `[\"test\"]` only and refuses a production bot target itself")
        self.has(contract, "`environments` is `[\"test\"]` or `[\"production\"]` (or both)")                  # the reference the skill now points to says a bound driver may declare production
        cases = {e["id"]: e for e in json.loads((self.SKILLS["telegram-qa"] / "evals/evals.json").read_text(encoding="utf-8"))["evals"]}
        refused = " ".join(cases["production-telegram-is-refused"]["expectations"] + [cases["production-telegram-is-refused"]["expected_output"]])
        for needle in ("plugin's own driver is for the test environment only", "plugin's own driver refuses a production bot target", "a driver the user binds follows its own contract"):
            self.has(refused, needle)
        mcp = flat(self.SKILLS["mcp-qa"] / "SKILL.md")
        self.has(mcp, "the generated Python tests under real pytest-asyncio")
        self.has(mcp, "`--prompt-name`")
        for skill in ("mcp-qa", "cli-qa"):
            self.has(flat(self.SKILLS[skill] / "SKILL.md"), "**A production target needs a flow.** Every wrapper command takes `--flow NAME`")
        self.has(flat(self.SKILLS["telegram-qa"] / "SKILL.md"), "`--keep EVIDENCE` names a further evidence file that stays whole")

    def test_no_doc_promises_test_environment_accounts(self):       # plan 6, task 4: the test DCs no longer make accounts for 99966 numbers (2026-12-17), so the public surface is the offline layers
        """No document promises that the public plugin creates or uses Telegram test accounts. The one sentence that stays true is the `tg_user.py` driver contract ("declares the test environment only and
        refuses a production bot target"); it is excluded by that wording, never by file. The doctor's `telegram` row, quoted as the doctor prints it in the examples, is skipped by the doctor's own constant."""
        docs = [PLUGIN / "README.md"] + sorted((PLUGIN / "skills").rglob("*.md")) + sorted((PLUGIN / "agents").glob("*.md"))
        self.assertGreater(len(docs), 40)

        def units(text):
            found, block = [], []
            for line in text.splitlines():
                if not line.strip() or re.match(r"\s*(?:[-|#]|\d+\.|```)", line):
                    found += [" ".join(block)] if block else []
                    block = [] if not line.strip() else [line]
                else:
                    block.append(line)
            return found + ([" ".join(block)] if block else [])
        promises = ("the telegram test environment only", "telethon test accounts", "test accounts through telethon", "test accounts on the test environment", "test accounts on telegram's",
                    "on the telegram test environment through a relay", "a test bot on the test environment", "test accounts and a test bot", "signs the accounts up", "needs the owner's `tg_test_api_id`")
        marks = ("parked", "`~~tg-user`", "closed to new accounts", "refuses a production bot target")
        excluded = ("refuses a production bot target", doctor.TELEGRAM_OFFLINE.lower())                 # the driver contract; the doctor's own row, quoted as it prints (its wording is code, outside this task)

        def checked(unit):                                  # M7 L47a: only the sentence(s) that hold an excluded wording are skipped, the rest of the paragraph is checked
            sentences = re.split(r"(?<=[.!?])\s+", " ".join(unit.split()).lower())
            return " ".join(sentence for sentence in sentences if not any(wording in sentence for wording in excluded))
        planted = "The driver declares the test environment only and refuses a production bot target. The plugin uses Telethon test accounts."
        self.assertEqual(checked(planted), "the plugin uses telethon test accounts.")
        self.assertEqual([phrase for phrase in promises if phrase in checked(planted)], ["telethon test accounts"])      # the promise loop below sees it and fails
        self.assertEqual(checked("The driver declares the test environment only and refuses a production bot target."), "")
        seen = {}
        for path in docs:
            name = str(path.relative_to(PLUGIN))
            for unit in units(path.read_text(encoding="utf-8")):
                low = checked(unit)
                if not low:
                    continue
                for phrase in promises:
                    self.assertNotIn(phrase, low, (name, phrase))
                if re.search(r"test accounts?\b|`tg_test_api_id`|tg_test_api_id and", low) and re.search(r"telegram|telethon|\btg[_-]", low) and not name.endswith("references/test-dc.md"):
                    seen[name] = seen.get(name, 0) + 1
                    self.assertTrue(any(mark in low for mark in marks), (name, unit[:160]))                        # a mention is parked or points at the driver the user binds
        for name in ("README.md", "skills/deep-qa/SKILL.md", "skills/telegram-qa/SKILL.md", "agents/explorer.md"):
            self.assertIn(name, seen, name)
        for name in ("README.md", "skills/deep-qa/SKILL.md", "skills/telegram-qa/SKILL.md", "skills/telegram-qa/references/test-dc.md", "skills/telegram-qa/references/tg-user-contract.md"):
            low = flat(PLUGIN / name).lower()
            self.assertTrue("`~~tg-user`" in low, name)
            self.assertTrue("closed to new accounts" in low, name)
        for name in ("README.md", "skills/telegram-qa/SKILL.md", "skills/telegram-qa/references/test-dc.md"):
            low = flat(PLUGIN / name).lower()
            for source in ("gotd", "mctl-telegram #854", "#987", "tdlib"):
                self.assertTrue(source in low, (name, source))
        skill = flat(PLUGIN / "skills/telegram-qa/SKILL.md")
        self.has(skill, "Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026")
        self.has(skill, "relay record mode, HTTP and seam cases, and Mini App `initData`")
        rows = {int(m.group(1)): line for line in (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8").splitlines() for m in [re.match(r"\| TG (\d+) ", line)] if m}
        for number in (1, 3, 4, 5, 6, 7, 8):                                                                        # the PF-31 rows that needed a test account read the parked wording
            self.assertIn("parked: test DCs closed to new accounts (2026-12-17)", rows[number], number)
        self.assertNotIn("reaches the Telegram test environment only", rows[11])

    def test_the_guard_skill_telegram_bullet_is_part_of_its_list_and_the_learnings_table_has_the_node_seam_row(self):      # fix round 1, minors 6 and 7
        lines = (PLUGIN / "skills/qa-guard/SKILL.md").read_text(encoding="utf-8").split("\n")
        at = [i for i, l in enumerate(lines) if l.startswith("- A Telegram bot is reached by three plugin scripts")]
        self.assertEqual(len(at), 1)
        self.assertNotEqual(lines[at[0] - 1].strip(), "", "a blank line splits the bullet from its list")
        self.assertTrue(lines[at[0] - 1].startswith(("- ", "  ")), lines[at[0] - 1][:60])
        learnings = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8")
        rows = [l for l in learnings.split("\n") if l.startswith("| grammY and Telegraf seam tests run live |")]
        self.assertEqual(len(rows), 1)
        cells = [c.strip() for c in rows[0].strip("|").split("|")]
        self.assertEqual(cells[1], "pending")
        frameworks = flat(self.SKILLS["telegram-qa"] / "references/frameworks.md")
        self.assertIn("grammY, Telegraf seams run live | pending | Node bots need packages outside the approved installs", frameworks)           # the reason is the one the reference gives
        self.assertIn("Node bots need packages outside the approved installs", cells[2])

    def test_the_pointers_in_the_guard_and_the_security_skill_name_the_new_skills(self):
        security = flat(PLUGIN / "skills/security-qa/SKILL.md")
        for needle in ("## MCP servers, command lines and Telegram bots", "[mcp-qa](../mcp-qa/SKILL.md)", "[cli-qa](../cli-qa/SKILL.md)", "[telegram-qa](../telegram-qa/SKILL.md)", "`MCP-`, `CLI-` and `TG-`"):
            self.has(security, needle)
        guard = flat(PLUGIN / "skills/qa-guard/SKILL.md")
        for needle in ("`tg_http.py exec` is `active-scan` and `tg_user.py exec` is `mutate`", "a hand start is refused at a lower class", "bot target whose `env` is not `local` is production"):
            self.has(guard, needle)
        import tools
        self.assertEqual(tools.required_class(["python3", "tg_http.py", "exec", "--run", "R"]), "active-scan")        # the sentence is the table's own reading
        self.assertEqual(tools.required_class(["python3", "tg_user.py", "exec", "--run", "R"]), "mutate")


class RemoteSessionDocs(unittest.TestCase):                                  # plan 6, task 8
    """The remote session (RS1 to RS6) is written into the orchestrator, the references, one scenario and the README, and no new text suggests a port or a tunnel on this server."""
    DEEP = PLUGIN / "skills/deep-qa"
    SCENARIO = PLUGIN / "skills/examples/references/scenarios/remote-run.md"
    FORBIDDEN = (r"ssh\s+(-\w*\s+)*-L", r"\bssh\s+-\w*L", r"0\.0\.0\.0", r"--network[ =]host", r"network_mode:\s*host", r"host network", r"host-network",
                 r"docker\s+run\b[^\n]*\s-p\b", r"\s-p\s+\d", r"DOCKER_HOST=(ssh|tcp)://", r"port[- ]forward", r"\btunnel", r"\bpublishes? a port", r"\bopen(s|ed)? a port")
    RS6_CLAUSE = "RS6 runs whatever happened in RS3 to RS5, including a refusal, an exit 5 from `pull`, or the human stopping the session."
    NEGATION = re.compile(r"\b(no|never|not|without|refus\w*|denied|forbid\w*|neither|nor|none|nothing|opens? no|only with the owner's yes)\b|\b(?:isn't|aren't|doesn't|cannot|can't|won't)\b", re.I)       # "Don't forget to open a tunnel" is an instruction, so `n't` alone is no refusal

    def has(self, text, needle):
        self.assertIn(needle, text)

    def offending_clauses(self, prose, pattern):
        """The clauses (cut at a sentence end, a comma, a bracket, a dash or a table cell border) that hold a forbidden word and no word of refusal of their own: a "not" in a neighbouring sentence or clause does not count."""
        found = []
        for sentence in re.split(r"(?<=[.;:!?])\s+|\n\s*\n|\n[ \t]*[-*|] ", prose):
            for clause in re.split(r"[,()\u2014|]|\s-\s", sentence):
                if pattern.search(clause) and not self.NEGATION.search(clause):
                    found.append(clause)
        return found

    def section(self):
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^## Remote session$", skill, re.M)), 1)
        part = skill.split("\n## Remote session\n")[1].split("\n## ")[0]
        return skill, part

    def steps(self):
        _skill, part = self.section()
        pieces = re.split(r"^### (RS\d)\. ", part, flags=re.M)
        return pieces[0], {pieces[i]: pieces[i + 1] for i in range(1, len(pieces) - 1, 2)}, [pieces[i] for i in range(1, len(pieces) - 1, 2)]

    def commands(self, text):
        for fence in RE_FENCE.finditer(text):
            for line in logical_lines(fence.group(1)):
                if RE_SCRIPT.search(line):
                    yield line

    def test_remote_session_steps_exist_and_parse(self):
        skill, part = self.section()
        self.assertLess(skill.index("\n## Plan and budget\n"), skill.index("\n## Remote session\n"))
        self.assertLess(skill.index("\n## Remote session\n"), skill.index("\n## Surfaces\n"))               # after the Run steps: they are not renumbered
        self.assertLess(skill.count("\n"), 500)
        intro, steps, order = self.steps()
        self.assertEqual(order, ["RS1", "RS2", "RS3", "RS4", "RS5", "RS6"])
        run = skill.split("## Run")[1].split("## Plan and budget")[0]
        self.assertNotRegex(run, r"(?m)^RS\d")                                                                  # the Run steps keep their own numbers
        for name, needles in {
                "RS1": ("lease.py\" sweep", "lease.py\" status", "lease.py\" create --run \"$RUN\" --purpose docker-host", "exits 3", "--yes", "lease_budget_eur", "the human", "before it rents"),
                "RS2": ("lease.py\" prepare --run \"$RUN\" --lease \"$LEASE\" --purpose docker-host",),
                "RS3": ("remote.py\" push --lease \"$LEASE\" --project \"$PROJECT\" --state", "remote.py\" secrets --lease \"$LEASE\" --names", "state.py new-run", "scope confirm", "production"),
                "RS4": ("remote.py\" exec --lease \"$LEASE\"", "sandbox.py", "never run locally", "qa_guard.py"),
                "RS5": ("remote.py\" pull --lease \"$LEASE\" --run \"$REMOTE_RUN\"", "incomplete.json", "exits 5"),
                "RS6": ("lease.py\" delete --lease \"$LEASE\"", "lease.py\" sweep", "remote.py\" status --lease \"$LEASE\"", "nothing of ours is left", "both machines", "doctor.py\"", self.RS6_CLAUSE)}.items():
            text = " ".join(steps[name].split())
            for needle in needles:
                self.assertIn(needle, text, "%s: %s" % (name, needle))
        for name in ("RS1", "RS2", "RS3", "RS4", "RS5", "RS6"):
            for line in self.commands(steps[name]):
                self.assertTrue(parses(line), "%s: %s" % (name, line))                                           # the real parsers of lease.py and remote.py accept every documented line
        self.assertGreaterEqual(sum(1 for name in steps for _ in self.commands(steps[name])), 10)
        flat_part = " ".join(part.split())
        self.assertIn(self.RS6_CLAUSE, " ".join(intro.split()))                                                  # the failure path is written in the intro too
        rs1 = steps["RS1"]
        self.assertLess(rs1.index("lease.py\" sweep"), rs1.index("lease.py\" create"))                       # look first, then ask, then rent
        self.assertLess(rs1.index("lease.py\" status"), rs1.index("lease.py\" create"))
        for needle in ("the remote login shell must be bash", "`publish.refuse_remote_engine` stays", "a `DOCKER_HOST` set on this server", "(`remote-kvm`, `mac-ssh`) keep their forwards only with the owner's yes",
                       "[remote](references/remote.md)", "`docker_host`", "`no_open_port`", "`lease.py delete`", "sandbox up, down and reset"):
            self.assertIn(needle, flat_part)
        pipeline = flat(self.DEEP / "references/pipeline.md")
        self.has(pipeline, "[remote](remote.md)")
        self.assertIn("**Remote session**", flat(PLUGIN / "README.md"))
        for line in self.commands(steps["RS4"]):
            if "sandbox.py" in line:
                self.assertIn("remote.py", line.split("sandbox.py")[0])                                         # a sandbox command of a remote run goes through exec, never locally

    def test_every_place_that_describes_the_hop_line_says_what_the_key_may_still_do(self):
        """The line has no `permitlisten`, so the key may still request remote (`-R`) forwards: sshd keeps them on the lease's loopback. No text may claim "nothing else", and each names the caveat."""
        places = {"remote.md": self.DEEP / "references/remote.md", "leases.md": self.DEEP / "references/leases.md", "ios-mac.md": self.DEEP.parent / "mobile-qa/references/ios-mac.md"}
        for name, path in places.items():
            text = flat(path)
            self.has(text, "GatewayPorts no")
            self.has(text, "(`-R`) forwards")
            self.assertNotIn("and nothing else, and runs no command", text, name)
            self.assertNotIn("nothing else can be a destination", text, name)
            self.assertNotIn("forward only the named loopback ports and run nothing", text, name)
        script = (self.DEEP / "scripts/remote.py").read_text(encoding="utf-8")
        self.assertEqual(script.count("permitlisten"), script.count("no `permitlisten`"))                      # the script names permitlisten only to say that the line has none
        self.assertIn("remote -R forwards are not blocked", script)                                            # the argparse help says it too

    def test_the_docs_say_how_a_remote_session_builds_a_mobile_app(self):                        # D-P2-1
        remote = (self.DEEP / "references/remote.md").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^## Building a mobile app in a remote session$", remote, re.M)), 1)
        part = remote.split("\n## Building a mobile app in a remote session\n")[1].split("\n## ")[0]
        fence = " ".join(RE_FENCE.search(part).group(1).split())
        order = [fence.index(word) for word in ("remote.py\" push", "prepare-android", "build_app.py --root . preflight", "build-android-debug", "device.py up")]
        self.assertEqual(order, sorted(order))                                                           # push, prepare-android, the build through exec, then the device
        flat_part = " ".join(part.split())
        for needle in ("one server for the backend and for Android", "`pushed.json`", "A file of that name inside the project", "`\"source\": \"pushed-copy\"`", "`\"project_sha\"`", "linear in the number of files"):
            self.assertIn(needle, flat_part)
        self.assertIn("| `pushed.json` |", remote)
        building = flat(self.DEEP.parent / "mobile-qa/references/building.md")
        for needle in ("## Where to build: local, on a lease, or inside a remote session", "`--where lease:ID` run on your own machine does not reach a remote session", "`pushed.json`"):
            self.assertIn(needle, building)
        self.assertIn("Where to build, by setup", flat(self.DEEP.parent / "mobile-qa/SKILL.md"))
        self.assertIn("build_app.py --root . build-android-debug", self.SCENARIO.read_text(encoding="utf-8"))
        script = (self.DEEP / "scripts/remote.py").read_text(encoding="utf-8")
        self.assertIn("pushed.json", script.split('"""')[1])

    def test_docs_never_suggest_a_port_or_tunnel_on_this_server(self):
        _skill, part = self.section()
        texts = {"SKILL.md (Remote session)": part, "references/remote.md": (self.DEEP / "references/remote.md").read_text(encoding="utf-8")}
        self.assertTrue(self.SCENARIO.is_file())
        texts["remote-run.md"] = self.SCENARIO.read_text(encoding="utf-8")
        pattern = re.compile("|".join("(?:%s)" % item for item in self.FORBIDDEN), re.I)
        for name, text in texts.items():
            for fence in re.finditer(r"^[ \t]*```\w*[ \t]*\n(.*?)^[ \t]*```", text, re.S | re.M):
                self.assertIsNone(pattern.search(fence.group(1)), "%s: a code fence suggests a port or a tunnel: %s" % (name, fence.group(1)[:120]))
            prose = re.sub(r"^[ \t]*```\w*[ \t]*\n.*?^[ \t]*```", "", text, flags=re.S | re.M)
            for clause in self.offending_clauses(prose, pattern):
                self.fail("%s: a mention that is not a refusal: %s" % (name, clause.strip()[:160]))             # a mention is a refusal, never an instruction
        remote = flat(self.DEEP / "references/remote.md")
        self.has(remote, "(`remote-kvm`, `mac-ssh`) keep their forwards only with the owner's yes")
        self.has(remote, "no `ssh -L`")
        planted = "Open a tunnel with `ssh -L 8080:localhost:80 host` and publish the port."                  # the detector sees an instruction
        self.assertTrue(pattern.search(planted))
        self.assertEqual(len(self.offending_clauses(planted, pattern)), 1)
        for neighbour in ("Do not worry. Open a tunnel with `ssh -L 8080:localhost:80 host`.",                 # a "not" in the next sentence, the one before, or the next clause is no refusal
                          "Open a tunnel with `ssh -L 8080:localhost:80 host`. Never mind the price.",
                          "Open a tunnel with `ssh -L 8080:localhost:80 host`, do not wait.",
                          "Without delay, open a tunnel with `ssh -L 8080:localhost:80 host`.\n\nIt is not far.",
                          "| no | open a tunnel with ssh -L |",                                                   # M7 L130: a one-line table row, the "no" is the next cell
                          "Don't forget to open a tunnel with ssh -L."):                                         # an imperative, not a refusal
            self.assertEqual(len(self.offending_clauses(neighbour, pattern)), 1, neighbour)
        for refusal in ("There is no tunnel.", "Never use `ssh -L` here.", "**no `DOCKER_HOST=ssh://`, no tunnel, no `ssh -L`, no port on this server**", "A `-p` is refused."):
            self.assertEqual(self.offending_clauses(refusal, pattern), [], refusal)

    def test_the_remote_engine_message_points_to_the_leased_docker_host(self):
        env = flat(self.DEEP / "references/environment.md")
        self.has(env, "`remote Docker engine: run the work on a leased Docker host (remote.py)`")
        self.assertNotIn("needs plan 6", env)
        self.has(env, "A rented machine (`lease.py`, plan 4) is not a remote engine")
        self.has(env, "the work of a remote session runs ON the leased machine")
        readme = flat(PLUGIN / "README.md")
        self.assertNotIn("A remote Docker engine is refused until plan 6.", readme)
        self.assertNotIn("refuses a non-local engine until plan 6", readme)
        self.has(readme, "the sandbox refuses a non-local engine and points to a leased Docker host (`remote.py`)")

    def test_the_login_shell_of_a_lease_must_be_bash_is_said_where_the_remote_line_is(self):
        for path in (PLUGIN / "README.md", PLUGIN / "skills/qa-guard/SKILL.md", PLUGIN / "skills/qa-guard/references/guard-contract.md",
                     self.DEEP / "references/remote.md", self.DEEP / "references/leases.md"):
            self.has(flat(path), "the remote login shell must be bash")
        remote = flat(self.DEEP / "references/remote.md")
        self.has(remote, "`exec --` is not a form dash knows")
        self.has(flat(self.DEEP / "references/leases.md"), "fails unless the login shell is bash")

    def test_leases_md_says_what_a_refused_order_leaves_and_that_offers_cannot_show_a_zero_quota(self):        # minors batch M2: X3, X4, L793
        leases = flat(self.DEEP / "references/leases.md")
        self.has(leases, "`offers` shows what the catalogue sells, not what your account may order: a quota of 0 appears only as `HTTP 403 quotas_exceeded` when `create` orders")
        self.has(leases, "nothing was ordered, and no lease record, deadline timer or budget reservation was made")
        self.has(leases, "re-run with --zone Z, or ask the provider to raise the quota")
        self.has(leases, "Only `delete` prints where copies are kept: after any lease that ended by its deadline or by a sweep, look in")
        self.has(leases, "the rescue timer of <lease> will copy nothing: the ssh key path is not usable")
        import lease
        self.assertIn(lease.NOTHING_LEFT, leases)                                                              # the doc quotes the code's own words
        raw = (self.DEEP / "references/leases.md").read_text(encoding="utf-8")
        self.assertRegex(raw, r"\n8\. [^\n]*(\n   [^\n]*)*\n9\. \*\*An order the provider refuses\*\*")                      # item 9 follows item 8 with no blank line between
        self.assertNotIn("\n\n9. ", raw)
        building = flat(PLUGIN / "skills/mobile-qa/references/building.md")
        self.has(building, "neither `realpath` nor `readlink -f`, such as macOS before 12.3, accepts no hoisted candidate and runs the project's own `node_modules/.bin/expo`")

    def test_the_listener_check_accepts_systemd_when_its_process_list_includes_it(self):
        leases = flat(self.DEEP / "references/leases.md")
        self.has(leases, "a process named `sshd`; a listener on a port ending in `:22` whose process list includes `systemd`")
        self.assertNotIn("`a listener", leases)
        self.assertEqual((self.DEEP / "references/leases.md").read_text(encoding="utf-8").count("`") % 2, 0)       # no stray backtick anywhere in the file
        self.assertNotIn("`systemd` alone", leases)
        self.has(leases, "LC_ALL=C")
        script = (self.DEEP / "assets/lease/prepare-docker.sh").read_text(encoding="utf-8")
        self.assertNotIn("systemd alone", script)

    def test_a_docker_host_is_documented_as_carrying_the_pinned_node(self):                                   # plan 6, task 9: the first live run found no npm on the machine
        import provision
        version = provision.load_lock()["tools"]["node"]["version"]
        leases = flat(self.DEEP / "references/leases.md")
        self.has(leases, "Node.js %s and npm from the official tarball" % version)
        self.has(leases, "sha256 of the pinned release")
        self.has(leases, "`node` entry of `tools.lock.json`")
        readme = flat(PLUGIN / "README.md")
        self.has(readme, "Node.js %s and npm" % version)
        script = (self.DEEP / "assets/lease/prepare-docker.sh").read_text(encoding="utf-8")
        self.assertIn("NODE_VERSION='%s'" % version, script)

    def test_the_first_run_scenario_does_not_name_a_test_dc_layer(self):
        import doctor
        first = flat(PLUGIN / "skills/examples/references/scenarios/first-run.md")
        self.has(first, "telegram limited [-] " + doctor.TELEGRAM_OFFLINE + " (skill installed)")
        self.assertNotIn("the test-DC layer needs", first)                                                # the capability row names no layer that needs credentials
        self.has(first, "telegram_creds ok TG_TEST_API_ID unset, TG_TEST_API_HASH unset, TG_TEST_BOT_TOKEN unset; for information only: the public test-DC layer is parked, and live Telegram runs through the private add-on")
        for row in ("docker_host", "no_open_port"):
            self.has(first, row)
        self.has(first, "this server opens no port")

    def test_the_example_scenario_is_listed_and_uses_demo_data_only(self):
        skill = flat(PLUGIN / "skills/examples/SKILL.md")
        self.has(skill, "Eight scenarios")
        self.has(skill, "references/scenarios/remote-run.md")
        text = self.SCENARIO.read_text(encoding="utf-8")
        for needle in ("lease.py\" create", "exit 3", "remote.py\" push", "remote.py\" pull", "lease.py\" delete", "no port is opened on this server", "the human"):
            self.has(" ".join(text.split()), needle)
        self.assertNotRegex(text, r"\b(?!127\.0\.0\.1|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


class ResetBetweenDocs(unittest.TestCase):                                   # plan 6, T8 fix round 1
    def test_the_verifier_resets_between_attempts_and_the_docs_agree(self):
        verifier = flat(PLUGIN / "agents/verifier.md")
        self.assertIn("--attempts 3 --reset-between", verifier)
        for needle in ("holds `scanner.lock`", "exit 4", "could not verify from a clean state", "never verify a flow above `observe` without the reset"):
            self.assertIn(needle, verifier)
        self.assertNotIn("you never pass `--reset-between`", verifier)
        self.assertIn("starts from the clean state the surface skill describes", verifier)        # the line that the flag makes true again
        pipeline = flat(PLUGIN / "skills/deep-qa/references/pipeline.md")
        for needle in ("--attempts 3 --reset-between", "no heavy scanner of the run is running", "never verifies without the reset"):
            self.assertIn(needle, pipeline)
        for doc in ("skills/web-qa/SKILL.md", "skills/web-qa/references/flows-and-specs.md", "skills/web-qa/scripts/pw_project.py"):
            text = flat(PLUGIN / doc)
            self.assertNotIn("the controller owns", text, doc)
            self.assertNotIn("which the controller", text, doc)
            self.assertIn("orchestrator", text, doc)


class FixRoundDocs(unittest.TestCase):                                         # plan 6, task 11 fix T9: sentences a later edit must not drop
    DEEP = PLUGIN / "skills/deep-qa"

    def test_the_hop_docs_say_what_the_authorized_keys_scripts_leave_and_what_a_listener_reaches(self):
        for doc in (self.DEEP / "references/leases.md", PLUGIN / "skills/mobile-qa/references/ios-mac.md"):
            text = doc.read_text(encoding="utf-8")
            self.assertIn("mode 0600", text, doc)
            self.assertIn("replaced by a regular file", text, doc)
            self.assertIn("never to a new place on the lease", text, doc)
        ios = (PLUGIN / "skills/mobile-qa/references/ios-mac.md").read_text(encoding="utf-8")
        self.assertIn('"unknown"', ios)                                                  # hop_alive of a Mac that did not answer
        self.assertIn("a Mac with no `nc`", ios)

    def test_the_verifier_names_the_two_inconclusive_causes_and_the_no_sandbox_case(self):
        verifier = " ".join((PLUGIN / "agents/verifier.md").read_text(encoding="utf-8").split())
        self.assertIn("`inconclusive: rate limited` (a quarter or more of the answers were 429", verifier)
        self.assertIn("`inconclusive: no answer recorded`", verifier)
        self.assertIn("so do not say it refused", verifier)                           # no answer is not a refusal
        self.assertNotIn("the target refused the replay", verifier)
        self.assertIn("prints no `verdict` and no `counts_as_attempt` is not an attempt", verifier)
        self.assertIn("has nothing to reset (the run has no sandbox), the attempts did not start from a clean state, so report that you could not verify from a clean state and confirm nothing", verifier)
        no_spec = " ".join((PLUGIN / "skills/api-qa/references/no-spec.md").read_text(encoding="utf-8").split())
        self.assertIn("A catch-all route (`[...slug]`, `{slug*}`) is drafted as a single path segment `{slug}`, so the matrix tests only one-segment paths", no_spec)
        learnings = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertIn("releases it on every exit path", learnings)
        self.assertNotIn("it first probes `scanner.lock`", learnings)

    def test_the_p1_record_names_every_plugin_gap_kind_the_brief_lists(self):             # review T9, gap 3
        text = (PLUGIN / "LEARNINGS.md").read_text(encoding="utf-8")
        record = text[text.index("## 2026-12-22 — pilot P1"):]
        record = record[:record.index("\n## ", 5)] if "\n## " in record[5:] else record
        flat_record = " ".join(record.split())
        for kind in ("exec output that broke JSON and printed unset-secret warnings", "remote exec with no timeout", "a cut ZAP or Nuclei scan reported as complete",
                     "a CLI run with zero parsed flags reported as complete", "MCP probes that passed without reaching the handler", "conformance with no role",
                     "the doctor warning on the run's own loopback publisher", "browser libraries and the node prerequisite missing on a fresh host", "internal networks only"):
            self.assertIn(kind, flat_record)
        self.assertNotRegex(record, r"https?://|@[a-z]+\.[a-z]")                            # no address; the names of the pilot never enter this file

    def test_status_of_a_silent_mac_is_documented_as_unknown_for_both_fields(self):      # review T9, Important 2
        text = flat(PLUGIN / "skills/mobile-qa/references/ios-mac.md")
        self.assertIn('A Mac that answers nothing also gives `simulator_state: "unknown"`', text)

    def test_the_docs_sweep_of_the_fix_round_is_in_place(self):                      # plan 6, task 11 fix T9: each sentence names the gap it closes
        skills = PLUGIN / "skills"
        text = {name: flat(skills / name) for name in (
            "mcp-qa/SKILL.md", "cli-qa/SKILL.md", "api-qa/SKILL.md", "web-qa/SKILL.md", "api-qa/references/hurl.md", "web-qa/references/flows-and-specs.md",
            "deep-qa/references/leases.md", "deep-qa/references/remote.md", "deep-qa/references/state-protocol.md", "mcp-qa/references/probes.md", "deep-qa/SKILL.md",
            "examples/references/scenarios/web-and-api-run.md")}
        self.assertIn("`; | & < > $ ( )`, a backtick and a line break", text["mcp-qa/SKILL.md"])                               # 15
        self.assertIn("`\\u003cb\\u003e`", text["mcp-qa/SKILL.md"])
        self.assertIn("There is no file argument", text["mcp-qa/SKILL.md"])
        self.assertIn("at most **64 words of at most 1024 characters each**", text["cli-qa/SKILL.md"])                          # 23
        self.assertIn("state.py\" plan add --run \"$RUN\" --surface api", text["api-qa/SKILL.md"])                              # 37
        self.assertIn("It cannot call the API", text["web-qa/SKILL.md"])                                                       # 75
        self.assertIn("api/hurl/<n>/store/", text["web-qa/SKILL.md"])
        self.assertIn("A stored finding stays linked to its flow", text["web-qa/SKILL.md"])                                    # 76
        self.assertIn("--result", text["web-qa/SKILL.md"])
        for needle in ("The gate reads lines; it does not parse Hurl", "A failed assert ends the file", "no cleanup request", "`base_url` and `token`",
                       "A wrong credential is tested with a captured, non-secret value"):                                         # 77, 51, 35
            self.assertIn(needle, text["api-qa/references/hurl.md"])
        for needle in ("What a spec may not contain", "Imports are the deep-qa fixture only", "No `request` fixture", "No `newContext`"):      # 45
            self.assertIn(needle, text["web-qa/references/flows-and-specs.md"])
        self.assertIn("see the lease offer", text["deep-qa/references/leases.md"])                                              # 3(e)
        self.assertIn("--args-json '{\"text\":\"hello\"}'", text["deep-qa/references/remote.md"])                                  # 72
        self.assertIn("`plan set --run R --task ID --status S", text["deep-qa/references/state-protocol.md"])                    # R3
        self.assertIn("`plan show --run R`", text["deep-qa/references/state-protocol.md"])
        self.assertIn("--class dns-rebinding --role alice", (skills / "mcp-qa/references/probes.md").read_text(encoding="utf-8"))   # 14
        self.assertIn("an `http` target is a port of the run's sandbox", text["deep-qa/SKILL.md"])                              # 3(f)
        self.assertNotIn("an `http` target is the sandbox's published port", text["deep-qa/SKILL.md"])
        self.assertIn("a port of the run's sandbox", text["mcp-qa/SKILL.md"])
        self.assertNotIn("published loopback URL", text["mcp-qa/SKILL.md"])
        self.assertIn("--target \"$BASE\"", text["examples/references/scenarios/web-and-api-run.md"])                             # 27: the scenario shows the tool and its folder
        self.assertIn("api/hurl/1", text["examples/references/scenarios/web-and-api-run.md"])
        done = subprocess.run([sys.executable, "-B", str(PLUGIN / "skills/deep-qa/scripts/provision.py"), "status", "--help"], capture_output=True, text=True, timeout=60)
        self.assertIn("which --tool T --bin NAME", " ".join(done.stdout.split()))                                               # 5: in `status --help`

    def test_prepare_android_is_said_to_skip_the_preflight_when_the_emulator_is_up(self):
        text = (self.DEEP / "references/remote.md").read_text(encoding="utf-8")
        self.assertIn("Run it before `device.py up`.", text)
        self.assertIn("skips the preflight", text)                             # a second run no longer fails at the emulator's own ports
        self.assertIn("`preflight: skipped`", text)
        self.assertIn("5554 and 5555", text)                                   # what the preflight would have run into
        self.assertIn("`device.py down`", text)


class ApiMatrixLane(unittest.TestCase):
    """Plan 6, lane api-matrix (R8, R9, A1, A2): the role-matrix reference says what the new behaviour does."""

    def test_the_role_matrix_reference_names_the_new_behaviour_and_its_flags_exist(self):
        text = (PLUGIN / "skills/api-qa/references/role-matrix.md").read_text(encoding="utf-8")
        for needle in ("**Roles with no token.**", "`coverage.roles_left_out`", "a cookie-session role has none",              # R8
                       "directly in the project's `.deep-qa/inputs/`", "`remote.py put`",                                        # R9
                       "the matrix is incomplete: N of M cells ran", "`counts.skipped` is the number of cells that did\nnot run",   # A1
                       "**A spec that covers part of the app.**", "fewer than half"):                                           # A2
            self.assertIn(needle, text, needle)
        script = (PLUGIN / "skills/api-qa/scripts/role_matrix.py").read_text(encoding="utf-8")
        self.assertIn("PARTIAL_SPEC_RATIO = 2", script)                                                                          # the documented threshold is the code's
        self.assertIn("roles_left_out", script)


class SecurityScanLaneDocs(unittest.TestCase):                                 # plan 6, lane security-scan: what the static scan docs must keep saying
    SECQA = PLUGIN / "skills/security-qa"

    def test_the_trivy_command_line_and_the_licence_ruling(self):                  # F8
        scanners = " ".join((self.SECQA / "references/scanners.md").read_text(encoding="utf-8").split())
        self.assertIn("fs --scanners vuln,misconfig --format sarif", scanners)
        self.assertNotIn("vuln,misconfig,license", scanners)
        self.assertIn("Trivy does not scan licences", scanners)
        self.assertNotIn("vuln,misconfig,license", (self.SECQA / "scripts/static_scan.py").read_text(encoding="utf-8"))
        skill = " ".join((self.SECQA / "SKILL.md").read_text(encoding="utf-8").split())
        self.assertIn("licences are not scanned", skill)

    def test_a_clean_scan_and_a_failed_scan_are_described(self):                  # F3, F16, F17, A1, A2
        skill = " ".join((self.SECQA / "SKILL.md").read_text(encoding="utf-8").split())
        for needle in ("top-level `failed` list", "killed (exit 137): usually the machine ran out of memory", "`files_in_scope`", "`chunks_scanned`",
                       "found nothing in N files", "`download_needs_yes: true`", "`mobsfscan-<n>.sarif`"):
            self.assertIn(needle, skill)
        scanners = " ".join((self.SECQA / "references/scanners.md").read_text(encoding="utf-8").split())
        for needle in ("anywhere in the project", "the run's plan", "`update-db` downloads", "ask the human, then pass `--yes`"):
            self.assertIn(needle, scanners)


class PilotGapDocs(unittest.TestCase):                                         # plan 6, fix lane docs: sentences the pilots showed a plan needs
    """The words that close the documentation gaps of the five pilots. Each test pins the sentences of one row, so a later edit cannot drop them unseen."""
    DEEP = PLUGIN / "skills/deep-qa"

    def text(self, relative):
        return flat(PLUGIN / "skills" / relative)

    def test_create_is_documented_as_a_background_job(self):                  # R1 (the leases.md bullet is written by lane lease)
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(skill.count("\n"), 500)
        part = skill.split("\n## Remote session\n")[1].split("\n## ")[0]
        rs1 = " ".join(re.split(r"^### (?:RS2)\. ", re.split(r"^### RS1\. ", part, flags=re.M)[1], flags=re.M)[0].split())
        for needle in ("it runs 13 to 25 minutes and deletes the machine when stopped", "start it in the background", "in the background", "references/leases.md"):
            self.assertIn(needle, rs1)

    def test_remote_md_says_what_the_local_shell_expands(self):                 # R2
        text = self.text("deep-qa/references/remote.md")
        for needle in ("What this machine's shell expands and what the machine gets.", "Inside single quotes it reaches the machine as text",
                       "A glob (`*.json`) is expanded here or stays literal", "runs `cmd2` here", "quote the whole as one `sh -c` word",
                       "(`\"$REMOTE_RUN\"`)"):
            self.assertIn(needle, text)
        self.assertIn('exec --lease "$LEASE" -- sh -c "ls .deep-qa/runs/$REMOTE_RUN/api/*.json"', text)

    def test_a_spec_reaches_a_remote_spec_folder(self):                          # R3
        remote = self.text("deep-qa/references/remote.md")
        for needle in ("A file a tool reads from its own folder (a spec, for example).", "`put` lands in `.deep-qa/inputs/` only",
                       "`.deep-qa/remote/<lease>/files/NAME`", "`pull` writes `runs/` in the same lease folder, a different place",
                       'put --lease "$LEASE" --file login.spec.ts --to login.spec.ts',
                       'exec --lease "$LEASE" -- cp .deep-qa/inputs/login.spec.ts ".deep-qa/runs/$REMOTE_RUN/web/project/specs/login.spec.ts"',
                       'pw_project.py --root . test --run "$REMOTE_RUN" --flow "$FLOW"'):
            self.assertIn(needle, remote)
        self.assertLess(remote.index("A file a tool reads from its own folder"), remote.index("**Bring a served document back.**"))
        web = self.text("web-qa/SKILL.md")
        self.assertIn("On a leased host a spec reaches `web/project/specs/` through `put` and a `cp` run with `exec` ([remote](../deep-qa/references/remote.md)).", web)

    def test_the_security_skill_names_the_put_then_add_route(self):              # R11
        text = self.text("security-qa/SKILL.md")
        for needle in ("`exec` closes standard input", "`--decisions .deep-qa/inputs/decisions.json`",
                       'put --lease "$LEASE" --file decisions.json --to decisions.json',
                       'static_import.py --root . add --run "$REMOTE_RUN" --decisions .deep-qa/inputs/decisions.json'):
            self.assertIn(needle, text)

    def test_the_sandbox_step_asks_for_a_content_check(self):                    # R7
        text = self.text("deep-qa/references/environment.md")
        for needle in ("After the seed: look at what a user sees", "not that the app is usable", "one page or list that the seed must have filled",
                       "never a finding", "an empty list after a seed that reported success means the seed did not do its work"):
            self.assertIn(needle, text)
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(skill.count("\n"), 500)
        step = " ".join(skill.split("5. **Sandbox.**")[1].split("6. **Model")[0].split())
        self.assertIn("read the sign-in route and one seeded list before the surfaces: [environment](references/environment.md)", step)

    def test_environment_md_says_a_seed_writes_no_file_into_the_image(self):    # R8
        text = self.text("deep-qa/references/environment.md")
        for needle in ("A seed writes no file into the image", "`node - <<'EOF' ... EOF`", "under `/tmp` in the container", "Content the image does not hold.",
                       "`./fixtures:/seed-data:ro`", "needs no cover"):
            self.assertIn(needle, text)
        self.assertLess(text.index("A seed writes no file into the image"), text.index("`reset` returns the environment to its first state"))
        self.assertLess(text.index("`seed --file PATH` runs a script instead of a command"), text.index("A seed writes no file into the image"))

    def test_environment_md_has_the_inline_job_and_router_patterns(self):       # R9
        text = self.text("deep-qa/references/environment.md")
        for needle in ("Patterns for a project that does not fit one service", "A one-shot job carries its code inline", "service_completed_successfully",
                       "A build context cannot be `.deep-qa/env/` or hold it.", "One origin for two services", "`--pin router:8080=PORT`",
                       "Both patterns use documented features only; this plugin's tests do not run them end to end."):
            self.assertIn(needle, text)
        self.assertLess(text.index("Patterns for a project that does not fit one service"), text.index("## Mail"))
        parsed = sandbox.build_parser().parse_args(["up", "--run", "r1", "--pin", "router:8080=38080"])
        self.assertEqual(parsed.pin, ["router:8080=38080"])

    def test_pilots_md_has_the_several_repositories_recipe(self):               # R6
        text = self.text("deep-qa/references/pilots.md")
        for needle in ("A project made of several repositories", "`git -C REPO archive HEAD`", "`../../NAME`", "`git init`",
                       "list every origin and backend of the parts in the one scope", "a recipe built from documented features, not a mode",
                       "the parts' own histories", "The archive carries every tracked file and no history", "delete any `.env*` file that holds a real value from `ASSEMBLY/NAME` before the assembly is committed"):
            self.assertIn(needle, text)
        self.assertNotIn("The archive holds no `.env*` file", text)
        self.assertLess(text.index("## The tools"), text.index("A project made of several repositories"))
        self.assertLess(text.index("A project made of several repositories"), text.index("## The release gates of the plan"))

    def test_remote_md_warns_of_numbered_copies_and_says_who_runs_the_hop(self):  # R10
        text = self.text("deep-qa/references/remote.md")
        for needle in ("**Each copy is a whole copy.**", "Nobody types `authorize-hop`", "never a copy that holds `incomplete.json` until its cause is read"):
            self.assertIn(needle, text)
        macssh = (PLUGIN / "skills/mobile-qa/scripts/macssh.py").read_text(encoding="utf-8")
        self.assertIn("authorize_hop(", macssh)                                   # the sentence cannot go stale unseen

    def test_remote_md_has_the_get_cap_the_android_fallback_and_the_listener_paragraphs(self):   # A1 (items 3 to 5 of lane remote's R11)
        text = self.text("deep-qa/references/remote.md")
        for needle in ("`get` stops at 64 MiB", "256 MiB", "comes back with `pull`",
                       "`prepare-android` leaves `android-image-34` and the `android-build` parts out on purpose",
                       "provision.py install --tool android-image-34 --yes", "`--install-sdk-parts`",
                       "is on the machine's loopback", "the sandbox's containers never", "put in place by a move at mode 0600"):
            self.assertIn(needle, text)

    def test_the_role_matrix_reference_gives_the_time_per_cell(self):           # R12
        text = self.text("api-qa/references/role-matrix.md")
        for needle in ("How long a run takes", "about five seconds measured", "`--reads-only`, `--actors A,B` and `--cell M-ID`", "`exec --timeout` bounds it"):
            self.assertIn(needle, text)
        import argparse
        flags = set(option_strings(role_matrix.build_parser()))
        for flag in ("--reads-only", "--actors", "--cell"):
            self.assertIn(flag, flags)

    def test_the_web_references_say_to_open_a_closed_details_first(self):        # R13
        for relative in ("web-qa/references/exploration.md", "web-qa/references/flows-and-specs.md"):
            text = self.text(relative)
            self.assertIn("closed `<details>`", text, relative)
            self.assertIn("waits for visibility until the test timeout", text, relative)
        self.assertIn("Open the section first", self.text("web-qa/references/exploration.md"))

    def test_miniapp_md_says_how_to_press_the_main_button(self):                 # R14
        text = self.text("telegram-qa/references/miniapp.md")
        self.assertIn("await page.evaluate(() => window.__tgFire('mainButtonClicked'))", text)
        self.assertIn("window.__tgCalls", text)

    def test_building_md_does_not_contradict_its_one_origin_rule(self):          # R16
        text = self.text("mobile-qa/references/building.md")
        self.assertIn("Besides the one-origin rule above", text)
        self.assertNotIn("A value that is not an absolute URL is not checked", text)


class LeaseLaneDocs(unittest.TestCase):
    """Pilot-gap fixes of the lease lane that are documented in `references/leases.md` (R1, R9, R10, A1, A2): the text holds what the code does."""

    def leases(self):
        return " ".join((PLUGIN / "skills/deep-qa/references/leases.md").read_text(encoding="utf-8").split())

    def create_section(self):
        flat = self.leases()
        return flat[flat.index("## What `create` does"):flat.index("An order that got no clear answer")]

    def test_create_is_documented_with_its_waits_and_a_warning_against_a_short_timeout(self):
        section = self.create_section()
        for words in ("60 minutes", "15 minutes", "about 20 minutes", "no short timeout", "READY_TIMEOUT_S", "SSH_TIMEOUT_S", "13 to 20 minutes", "deleted and its price is spent for nothing",
                      "Run `create` in the background and never under a short timeout.", "the machine just ordered is deleted"):
            self.assertIn(words, section)
        self.assertEqual((lease.READY_TIMEOUT_S, lease.SSH_TIMEOUT_S), (60 * 60, 15 * 60))

    def test_the_mac_tool_list_and_the_offers_fields_are_documented(self):
        flat = self.leases()
        self.assertIn("`node` (the pinned darwin-arm64 Node, first)", flat)
        self.assertEqual(lease.MAC_TOOLS[0], "node")
        ios = " ".join((PLUGIN / "skills/mobile-qa/references/ios-mac.md").read_text(encoding="utf-8").split())
        self.assertIn("`node` (the pinned darwin-arm64 Node, first", ios)
        for words in ("`meeting_size_total`", "`meeting_size_more`", "`--limit N`", "no CPU feature flags", "`cpu`"):
            self.assertIn(words, flat)


    def test_pilots_md_says_what_the_pilot_scripts_print_and_what_their_values_are(self):                    # R4, R8a, R8b, R8c
        flat = " ".join((PLUGIN / "skills/deep-qa/references/pilots.md").read_text(encoding="utf-8").split())
        for words in ("A pairing is a lead for a person to check", "`--min-shared`", "`--kinds list`", "`by_kind`", "HTML and other formats are not read", "`example_unread`", "`--empty NAME`",
                      "`empty_explicit`", "are placeholders that no real service accepts: the pilot report says so", "`tokens_recorded`", "do not print the note that a role's variable"):
            self.assertIn(words, flat)
        import pilot
        import pilot_env
        for module in (pilot, pilot_env):
            self.assertIn("unset_note(False)", " ".join(module.__doc__.split()))
        self.assertIn("--empty", pilot_env.build_parser().format_help())
        self.assertIn("--min-shared", " ".join(pilot.build_parser()._subparsers._group_actions[0].choices["compare"].format_help().split()))


class MobileLaneDocs(unittest.TestCase):                                                  # plan 6, fix lane mobile: what the mobile references say of the new options
    REFS = PLUGIN / "skills/mobile-qa/references"

    def doc(self, name):
        return " ".join((self.REFS / name).read_text(encoding="utf-8").split())

    def test_ios_mac_md_documents_signing_the_recipe_the_flow_quirks_and_the_entitlements(self):
        text = self.doc("ios-mac.md")
        for needle in ("`--signing none|adhoc`", "`SecItem ... -34018`", "`--signing adhoc`", "CODE_SIGN_IDENTITY=-", "`__TEXT,__entitlements`", "`codesign -d --entitlements -`",
                       "`\"steps\"`", "`down` removes the simulator", "`mobile/app.ipa` and `ios-build.json` stay", "## Flow quirks on iOS", "`Account, tab, 2 of 2`",
                       "`back` is Android's key", "`hideKeyboard` can tap a link", "\"Use Strong Password?\"", "UNVERIFIED", "platform: iOS", "every flow failed",
                       "`provision.py install --tool mobsfscan`", "not in the Mac's tool list"):
            self.assertIn(needle, text)

    def test_mobile_security_md_says_the_mobsf_container_is_kept_until_cleanup_and_what_a_removed_one_leaves(self):
        text = self.doc("mobile-security.md")
        for needle in ("**without** `docker run --rm`", "removes it by its labels at the end of the command", "\"no such object/container\"",
                       "the container is already gone, so its exit code and log are too", "that note has no log tail"):
            self.assertIn(needle, text)

    def test_maestro_md_names_the_failures_field_and_points_at_the_ios_quirks(self):
        text = self.doc("maestro.md")
        for needle in ("`\"failures\": [{\"flow\": NAME, \"why\": TEXT}]`", "cut to 200 characters", "\"Flow quirks on iOS\"", "the guard refused it: class-too-low"):
            self.assertIn(needle, text)

    def test_traffic_md_documents_the_role_option_and_what_the_har_keeps(self):
        text = self.doc("traffic.md")
        for needle in ("`--role NAME`", "needs `--flow`", "--role needs --flow", "`store_har` cleans", "is not kept in `device.har`"):
            self.assertIn(needle, text)

    def test_mobile_security_md_says_the_mobsf_home_folder_is_not_yet_proven_live(self):
        text = self.doc("mobile-security.md")
        for needle in ("MobSF exited at start (exit N)", "`MOBSF_HOME_FOLDER`", "derived from MobSF's source and not yet proven live", "first live MobSF run"):
            self.assertIn(needle, text)

    def test_the_build_script_names_the_signing_option_in_its_own_docstring(self):
        text = " ".join((PLUGIN / "skills/mobile-qa/scripts/build_app.py").read_text(encoding="utf-8").split())
        self.assertIn("[--signing none|adhoc]", text)

class SandboxLaneDocs(unittest.TestCase):
    """Fix lane sandbox (plan 6): the environment reference and the module docstring say what the new flags and subcommands do."""
    ENV = (PLUGIN / "skills/deep-qa/references/environment.md").read_text(encoding="utf-8")

    def test_the_environment_reference_documents_every_new_option_and_command(self):
        for needle in ("`up --no-build`", "`reset --no-build`", "\"no_build\": true", "`seed --verify CMD`", "`seed --show [N]`", "no output and no `--verify`", "sandbox: failed services:", "failed-up.log",
                       "exited 0 and printed nothing", "## Logs and restart", "`logs --run R --service S [--tail N]`", "`restart --run R --service S`", "`mail --list`", "`mail --save-link PATH`",
                       "bound to a leased Docker host", "give `--compose` a Compose file of one's own"):
            self.assertIn(needle, self.ENV)

    def test_the_module_docstring_names_them_too(self):
        import sandbox
        doc = sandbox.__doc__ or ""
        for needle in ("--no-build", "seed --verify CMD", "failed-up.log", "logs --run R --service S", "restart --run R --service S", "mail --list", "mail --save-link PATH", "state.bind_engine"):
            self.assertIn(needle, doc)


class ApiFixLaneDocs(unittest.TestCase):                                   # plan 6, fix lane api (docs row R4 of the docs lane, R12 of the api lane)
    """What the api-qa skill says about a role on a leased machine, the new flags and the limits the pilots found out."""
    API = PLUGIN / "skills/api-qa"

    def text(self, name):
        return " ".join((self.API / name).read_text(encoding="utf-8").split())

    def test_the_api_skill_logs_in_with_secrets_on_a_lease(self):
        skill = (self.API / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("loaded only by `exec --with-secrets`", " ".join(skill.split()))
        example = ('remote.py" exec --lease "$LEASE" --with-secrets -- python3 {PLUGIN}/skills/api-qa/scripts/api_cmd.py --root . login '
                   '--run "$REMOTE_RUN" --role alice --service app --port 3000 --path /api/users/login --fields email,password')
        self.assertIn(example, " ".join(skill.split()))
        section = skill.split("\n## On a leased Docker host\n")[1].split("\n## ")[0]
        self.assertIn("the environment variable ... is not set", section)
        for line in (line for line in logical_lines(section) if "login --run" in line):                 # the line is a documented command: both real parsers read it
            self.assertTrue(parses(line), line)

    def test_a_role_is_an_authorization_header_and_nothing_else(self):
        skill = self.text("SKILL.md")
        for needle in ("Authorization: <Bearer, JWT or Token> <token>", "cannot be a role", "The word list is closed on purpose"):
            self.assertIn(needle, skill)
        self.assertIn("cannot be a role", self.text("references/role-matrix.md"))

    def test_the_references_state_the_limits_the_pilots_found(self):
        schemathesis, hurl = self.text("references/schemathesis.md"), self.text("references/hurl.md")
        for needle in ("`stateful` follows OpenAPI **links**", "`--exclude-operation`", "`--keep-session-routes`", "the **loopback origin**",
                       "canonical host", "the NDJSON carried no peer identity", "`; same answer for N other paths`", "`folding`", "still running, N s"):
            self.assertIn(needle, schemathesis)
        for needle in ("## Negative tests the gate cannot express", "`--max-time SECONDS`", "`[Options]` `max-time`", "No value passes between files",
                       "must sit **in the same file**", "`asserts_failed`", "`error`", "hurl failed (exit N)", "`QueryStringParams`", "`FormParams`",
                       "`MultipartFormData`", "at most **60 s**", "a file may slow itself down", "`\"recorded\": \"report.json\"`", "--kind security"):
            self.assertIn(needle, hurl)
        for workaround in ("capture a non-secret value", "from your own test code", "Schemathesis sends malformed and encoded input"):
            self.assertIn(workaround, hurl)

    def test_the_skill_says_how_a_hurl_bypass_is_stored(self):
        skill = self.text("SKILL.md")
        self.assertIn("`findings.py add --candidate ID --kind security`", skill)
        self.assertIn("`evidence/api/hurl/`", skill)


class CodifyLaneDocs(unittest.TestCase):                                         # plan 6, pilot fix lane codify (C7)
    """What codify takes, where a Hurl file may live, how a web flow's spec is found, and how a remote run is codified: each sentence is pinned, and every command line in these files parses with the real parser."""
    DEEP = PLUGIN / "skills/deep-qa"
    CODIFY = DEEP / "references/codify.md"

    def lines(self, path, *needles):
        """The documented command lines of `path` that hold every needle."""
        return [line for where, _number, line in documented_commands() if where == str(path.relative_to(PLUGIN)) and all(n in line for n in needles)]

    def test_the_reference_says_where_hurl_files_go_and_which_copy_is_taken(self):
        text = flat(self.CODIFY)
        for needle in ("A Hurl file may live anywhere in the project, and what ran is what is copied",
                       "`api_cmd.py hurl --file F` keeps the checked bytes in `api/hurl/<n>/in/<name>` and writes `api/hurl/<n>/report.json`",
                       "the newest `api/hurl/<n>/` folder whose report names it decides",
                       "the bytes of that folder's `in/<name>` are copied",
                       "A file of `api/flows/` is never copied for itself",
                       "The login folders (`api/login/<n>/`) are never codified",
                       "Two different files with one name in different folders: the newest decides, and `plan[\"hurl\"][\"notes\"]` says so",
                       "A run with no report hides only its own names",
                       "blocks only the names its own `in/` folder holds",
                       "A folder with neither a report nor a readable `in/` is counted in `skipped` and stops nothing"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("| `api/flows/<name>.hurl` whose newest report", text)                              # the old table row

    def test_the_reference_says_how_a_web_flows_spec_is_found_and_when_it_is_copied(self):
        text = flat(self.CODIFY)
        for needle in ("A web flow with no `spec` still has one", "`specs/<flow id>.spec.ts`", "the runner (`pw_project.py test`)",
                       "A web flow is copied only when its newest result passed",
                       "`web/project/results/<flow>-<n>.json` (the highest `n`, compared as a number; `n` does not have to be 1, because the numbers continue across calls)",
                       "a flow with no result at all are not copied, and `plan[\"web\"][\"not_passed\"]` lists each of those flows with its reason",
                       "No older result decides in place of the newest"):
            self.assertIn(needle, text, needle)

    def test_the_reference_says_how_a_remote_run_is_codified_and_how_the_mcp_framework_is_named(self):
        text = flat(self.CODIFY)
        for needle in ("A run pulled back from a leased machine", "that the pull names, below `.deep-qa/remote/`", "codify runs on the controller, after the final pull and before the lease is deleted, with `--dir`",
                       "`--dir DIR` is checked as `pilot.py --dir` is", "a copy marked `incomplete.json` (its ledger did not verify) is refused with exit 2",
                       "A pulled copy is never written", "`write` leaves every file of DIR as it was pulled", "A pulled ledger gets no entry",
                       "`write --dir` appends no `test.generated`", "writes the record `.deep-qa/codify/<run>.json`",
                       "`--mcp-framework NAME`", "names the flag and the choices", "The scope has no field for it"):
            self.assertIn(needle, text, needle)

    def test_the_orchestrator_codifies_a_remote_run_after_the_final_pull_and_the_remote_reference_does_too(self):
        skill = flat(self.DEEP / "SKILL.md")
        self.assertIn("A run made on a leased machine is codified on the controller after the final pull, from the pulled copy: add `--dir \"$PULLED_DIR\"` to both commands", skill)
        self.assertIn("`--mcp-framework NAME`", skill)
        remote = flat(self.DEEP / "references/remote.md")
        for needle in ("Codify the pulled run before the machine is deleted", "after the final pull exited 0 and before `lease.py delete`", "has no git",
                       "its ledger gets no `test.generated` entry", "`.deep-qa/codify/$REMOTE_RUN.json`"):
            self.assertIn(needle, remote, needle)
        text = (self.DEEP / "references/remote.md").read_text(encoding="utf-8")
        section = text.split("\n## `pull`\n")[1].split("\n## ")[0]                                          # it stands in the section of the pull, which is the step before the lease is deleted
        self.assertIn("Codify the pulled run before the machine is deleted", section)

    def test_the_api_skill_says_a_hurl_file_may_live_anywhere_and_codify_takes_the_copy_that_ran(self):
        text = flat(PLUGIN / "skills/api-qa/SKILL.md")
        for needle in ("A Hurl file may live anywhere in the project", "`api/hurl/<n>/in/<name>`", "`codify.py` takes that copy, not the file in the project"):
            self.assertIn(needle, text, needle)

    def test_every_documented_dir_and_framework_line_parses_with_the_real_parser(self):
        for path in (self.DEEP / "references/codify.md", self.DEEP / "references/remote.md"):
            lines = self.lines(path, "codify.py", "--dir")
            self.assertGreaterEqual(len(lines), 2, path.name)                                              # plan and write
            for line in lines:
                self.assertTrue(parses(line), line)
                self.assertIn("--run", line)
        # the one sentence of step 10 names the flag in prose; the command lines of step 10 are the local ones and parse as before
        for line in self.lines(self.DEEP / "SKILL.md", "codify.py"):
            self.assertTrue(parses(line), line)
        parsed = codify.build_parser().parse_args(["write", "--run", RUN_ID, "--dir", "x", "--mcp-framework", "mcp-ts", "--yes"])
        self.assertEqual((parsed.dir, parsed.mcp_framework, parsed.yes), ("x", "mcp-ts", True))

class Codify4Lane(unittest.TestCase):                                            # plan 6, pilot fix lane codify4 (M5)
    """What the generated MCP test needs to find its server: the factory form, `--mcp-server`, a missing server that fails and is named, and the replay on a fresh stack."""
    CODIFY = PLUGIN / "skills/deep-qa/references/codify.md"
    PROBES = PLUGIN / "skills/mcp-qa/references/probes.md"

    def test_codify_reference_says_how_a_factory_and_an_explicit_server_are_named(self):
        text = flat(self.CODIFY)
        for needle in ("or a **factory**, a top-level function that builds and returns one",
                       "can be called with no arguments or with arguments that all have defaults",
                       "A factory is written `SERVER = \"module:function()\"` (the trailing `()` marks a call",
                       "a factory that needs arguments is not used, and `plan` lists it by name",
                       "**`--mcp-server MODULE:OBJECT`** (a factory: **`MODULE:FACTORY()`**) names the server yourself on `plan` and `write`",
                       "dotted Python names only, at most 200 characters (anything else is refused with exit 2)",
                       "it wins over the search and is written into the file"):
            self.assertIn(needle, text, needle)

    def test_codify_reference_says_a_missing_server_fails_the_test_and_is_named_by_plan_and_write(self):
        text = flat(self.CODIFY)
        for needle in ("**A missing server fails the test, it never skips it:**", "`plan` adds a line to `mcp.notes`", "`write` prints the same line as a warning",
                       "every generated test fails in `_server()` with a message that names `SERVER`, the flag and how to run codify again",
                       "a green run never means that nothing was tested", "the TypeScript stub throws with the same words"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("skips or throws until it is set", text)                                          # the old wording

    def test_codify_reference_says_where_the_generated_test_runs(self):
        text = flat(self.CODIFY)
        for needle in ("says it is generated, that `SERVER` is the one line a person may set and that running codify again overwrites the file",
                       "in the project's own Python environment (its lockfile) with the dev dependencies listed there",
                       "so it loads the project's own `conftest.py` and pytest settings (warnings turned into errors included)", "run it from the project root"):
            self.assertIn(needle, text, needle)

    def test_codify_reference_says_a_copied_file_passed_in_the_run_and_must_be_replayed_on_a_fresh_stack(self):
        text = flat(self.CODIFY)
        self.assertIn("A file that needs data the run created fails on a fresh stack: replay the branch on a fresh stack before relying on it", text)

    def test_the_mcp_reference_points_at_the_same_two_facts(self):
        text = flat(self.PROBES)
        for needle in ("`module:function()`", "`--mcp-server MODULE:OBJECT` (a factory: `MODULE:FACTORY()`)", "it never skips"):
            self.assertIn(needle, text, needle)

    def test_the_documented_server_line_parses_with_the_real_parser(self):
        lines = [line for where, _number, line in documented_commands() if where == str(self.CODIFY.relative_to(PLUGIN)) and "--mcp-server" in line]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(parses(lines[0]), lines[0])
        parsed = codify.build_parser().parse_args(["plan", "--run", RUN_ID, "--mcp-server", "src.acme.server:create_server()"])
        self.assertEqual(parsed.mcp_server, "src.acme.server:create_server()")


class P5DynDocs(unittest.TestCase):                                            # plan 6 pilot fixes, lane p5dyn
    def test_the_docs_say_that_hurl_exits_1_when_a_run_failed_with_a_report(self):                 # D1
        skill = flat(PLUGIN / "skills/api-qa/SKILL.md")
        self.assertIn("`hurl` exits 1 when Hurl ran and wrote its report and the run failed", skill)
        self.assertIn("`hurl` that exited non-zero and wrote no report", skill)
        reference = flat(PLUGIN / "skills/api-qa/references/hurl.md")
        for needle in ("`hurl` exits **1** when Hurl ran and wrote its report and the run failed", "It exits 0 only when every file passed",
                       "A run that exited non-zero and wrote no report ends 4"):
            self.assertIn(needle, reference)
        self.assertIn("1 `hurl` ran and wrote its", (PLUGIN / "skills/api-qa/scripts/api_cmd.py").read_text(encoding="utf-8"))

    def test_the_security_skill_documents_the_no_page_warning_next_to_the_not_complete_one(self):          # D3
        skill = flat(PLUGIN / "skills/security-qa/SKILL.md")
        warning = "zap: the spider found no page and no import added a URL: only the start URL was scanned; a run with no finding is not a pass"
        self.assertIn(warning, skill)
        self.assertIn("A ZAP scan that found no page is not a clean one either", skill)
        self.assertLess(skill.index("A refused second heavy scanner leaves no new numbered folder behind"), skill.index(warning))   # next to the cut-short paragraph
        self.assertIn(warning, (PLUGIN / "skills/security-qa/scripts/zap_cmd.py").read_text(encoding="utf-8"))   # the text the script prints
        reference = flat(PLUGIN / "skills/security-qa/references/zap.md")
        for needle in ("`automation.spider.urls.added`", "`openapi.urls.added`", "`spiderAjax.urls.added`", "the GraphQL job has no statistic"):
            self.assertIn(needle, reference)

    def test_the_security_docs_name_the_role_spec_warning(self):                                              # D2 (a)
        text = "zap: role R sends an Authorization <scheme> header, but the spec declares <schemes>: the scan may stop at the authentication layer"
        for doc in ("skills/security-qa/SKILL.md", "skills/security-qa/references/zap.md"):
            self.assertIn(text, flat(PLUGIN / doc), doc)
        self.assertIn("role %s sends an Authorization %s header, but the spec declares %s: the scan may stop at the authentication layer",
                      (PLUGIN / "skills/security-qa/scripts/zap_cmd.py").read_text(encoding="utf-8"))


class GuardLaneDocs(unittest.TestCase):                                           # plan 6 pilots, guard lane rows 1 to 7
    GUARD_DOC = PLUGIN / "skills/qa-guard"

    def text(self, rel):
        return " ".join((self.GUARD_DOC / rel).read_text(encoding="utf-8").split())

    def once(self, rel, needle):
        found = self.text(rel).count(needle)
        self.assertEqual(found, 1, "%s: %r is present %d times" % (rel, needle, found))

    def test_the_limits_of_the_class_are_said_once_where_the_agent_and_the_contract_read_them(self):         # row 7 (a), (b)
        self.once("SKILL.md", "The class you declare is a claim about the command. The guard reads the command line and the URLs on it; it does not read the files a program loads or the requests a page or a spec sends.")
        self.once("SKILL.md", "a Hurl file with a `POST` is `mutate`; `api_cmd.py` reads its own Hurl files and does this for you")
        self.once("SKILL.md", "It does not limit where a tool writes files. Give `-o`, `--output`, `-w` and the like a path inside the run folder.")
        self.once("references/guard-contract.md", "The class you declare is a claim about the command: the guard reads the command line and the URLs on it")
        self.once("references/guard-contract.md", "it does not limit where a tool writes a file")

    def test_the_remote_exec_reading_is_named_as_accepted_and_safe(self):                                    # row 7 (c)
        self.once("references/guard-contract.md", "An accepted reading: the readers take the words of a `remote.py exec` line as the runner's command")
        self.once("references/guard-contract.md", "the image's own entrypoint would refuse the option")

    def test_the_docker_25_sentence_sits_beside_the_one_network_flag_each_sentence(self):                      # row 7 (d)
        text = self.text("references/scope-format.md")
        self.assertEqual(text.count("Docker Engine 25 or later"), 1)
        self.assertLess(text.index("one `--network` flag each"), text.index("Docker Engine 25 or later"))
        self.assertLess(text.index("Docker Engine 25 or later") - text.index("one `--network` flag each"), 120)

    def test_the_surface_overlap_validate_file_and_origin_rules_are_documented(self):                          # rows 1 to 6
        self.once("references/scope-format.md", "`--surface android|ios` picks the `app` target of that platform")
        self.once("references/scope-format.md", "`--surface` is declared by the caller, like the class")
        self.once("references/guard-contract.md", "**`--surface android|ios` picks the app target of that platform.**")
        self.once("references/guard-contract.md", "Residual risk: `--surface` is declared by the caller, like the class")
        self.once("references/guard-contract.md", "`scope validate [--file PATH]`")
        self.once("references/scope-format.md", "An Android draft for a project with no web, API or MCP surface also writes `device-loopback`")
        self.once("references/scope-format.md", "The draft writes this target (id `canary`")
        self.once("references/guard-contract.md", "(2) a CORS check's header")                  # fw-safety M1: the two exceptions are numbered
        security = " ".join((PLUGIN / "skills/security-qa/SKILL.md").read_text(encoding="utf-8").split())
        self.assertEqual(security.count("### CORS check"), 1)
        self.assertIn("Access-Control-Allow-Origin", security)


class SecurityDastLane(unittest.TestCase):
    """Plan 6, lane security-dast: what the verifier is told about a passive replay, a rule that fires on a constant answer, and the replay of
    a passive ZAP candidate."""
    SECQA = PLUGIN / "skills/security-qa"

    def test_confirmation_doc_names_the_constant_answer_check(self):                      # F14
        text = " ".join((self.SECQA / "references/confirmation.md").read_text(encoding="utf-8").split())
        self.assertIn("A rule that fires on a constant answer", text)
        self.assertIn("constant answer", text)
        for needle in ("harmless value", "a 501, 404 or fixed error", "rejected"):
            self.assertIn(needle, text)

    def test_confirmation_doc_says_a_passive_replay_is_weak(self):                        # F13
        text = " ".join((self.SECQA / "references/confirmation.md").read_text(encoding="utf-8").split())
        self.assertIn("`evidence_strength`", text)
        self.assertIn("a passive rule reads one response", text)
        self.assertIn("rate it down if it is only a header", text)

    def test_the_skill_documents_the_replay_of_a_passive_zap_candidate_next_to_dalfox(self):      # A3
        text = " ".join((self.SECQA / "SKILL.md").read_text(encoding="utf-8").split())
        step = text.split("6. **Confirm.**")[1].split("## ")[0]
        self.assertIn("dalfox for a reflected XSS", step)
        self.assertIn("passive ZAP", step)
        self.assertIn("`evidence_strength`", step)
        self.assertIn("passive rule", step)


class WebLaneDocs(unittest.TestCase):                                              # the web lane of the pilot fixes: W12, W16, A1, A3
    REFS = pathlib.Path(PLUGIN) / "skills/web-qa/references/flows-and-specs.md"

    def refs(self) -> str:
        return " ".join(self.REFS.read_text(encoding="utf-8").split())

    def has(self, text: str, needle: str) -> None:
        self.assertTrue(needle in text, needle)

    def test_the_sign_in_budget_is_written_down(self):                                   # W16
        refs = self.refs()
        for needle in ("## The sign-in budget", "`--attempts N` signs in N times", "keep a whole flow in one `test`",
                       "Never copy a session from one test or role to another", "`--attempts 1`", "Raise nothing without the human",
                       "the app's limit in the sandbox's Compose environment", "never written into `scope.yml`"):
            self.has(refs.replace("**", "").lower(), needle.lower())
        skill = " ".join((pathlib.Path(PLUGIN) / "skills/web-qa/SKILL.md").read_text(encoding="utf-8").split())
        for needle in ("`--attempts N` signs in N times", "keep a whole flow in one `test`",
                       "(a sign-in limit is met by one `test` per flow and few attempts: [flows-and-specs](references/flows-and-specs.md)"):
            self.has(skill, needle)

    def test_an_id_is_handed_from_one_flow_to_the_next_through_the_environment(self):   # W16
        refs = self.refs()
        self.has(refs, "## Handing an id from one flow to the next")
        self.has(refs, "export DEEP_QA_DATA_ORDER_ID=\"$ORDER_ID\" python3")
        self.has(refs, "`DEEP_QA_DATA_*` variables of the call reach the spec")

    def test_a_second_role_is_another_flow_and_the_refused_calls_are_named(self):        # A3
        refs = self.refs()
        self.has(refs, "## A second role")
        for needle in ("`browser.newContext()`", "`page.request`", "another flow with its own spec"):
            self.has(refs, needle)
        # the sentence is true: the spec policy refuses exactly these
        import pw_project
        head = "import { test } from '../deep-qa-fixture';\ntest('x', async ({ %s }) => { %s });"
        self.assertIsNotNone(pw_project.refused_token(head % ("browser", "await browser.newContext();")))
        self.assertIsNotNone(pw_project.refused_token(head % ("page", "await page.request.get('/x');")))
        self.assertIsNone(pw_project.refused_token(head % ("page, context", "await context.clearCookies();")))

    def test_a_spec_reads_a_mailed_link_from_a_file_at_test_time(self):                  # A1
        refs = self.refs()
        for needle in ("--save-link", "DEEP_QA_MAIL_LINK_FILE", "at test time", "never write it into a spec or commit the file"):
            self.has(refs, needle)
        import pw_project
        spec = ("import { test } from '../deep-qa-fixture';\nimport { readFileSync } from 'node:fs';\n"
                "test('x', async ({ page }) => { await page.goto(readFileSync(process.env.DEEP_QA_MAIL_LINK_FILE!, 'utf8').trim()); });")
        self.assertIsNone(pw_project.refused_token(spec))                                 # the documented spec is allowed by the policy

    def test_a_smoke_spec_checks_the_sign_in_page_and_each_roles_content(self):         # A2
        refs = self.refs()
        for needle in ("## The first spec: a smoke check", "the sign-in page answers", "each role sees its seeded content", "`smoke-buyer`"):
            self.has(refs, needle)

    def test_the_flow_conventions_are_written_down(self):                                # W12
        refs = self.refs()
        for needle in ("`spec defect: <short reason>`", "`blocked`", "role name `anonymous`", "do not prefix them with `web-`"):
            self.has(refs, needle)

    def test_no_document_reads_the_attempts_of_a_flow_through_a_glob(self):              # A9 readers: the newest call's reports only
        root = pathlib.Path(PLUGIN)
        for path in sorted(list(root.rglob("*.md")) + list(root.rglob("*.txt"))):
            if "tests" in path.relative_to(root).parts:
                continue
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"--report\b[^\n`]*", text):
                self.assertNotIn("*", match.group(0), "%s: a glob after --report reads every attempt of every call: %s" % (path.relative_to(root), match.group(0)))
        for rel in ("skills/web-qa/SKILL.md", "agents/explorer.md"):
            text = " ".join((root / rel).read_text(encoding="utf-8").split())
            self.has(text, '--report "$REPORT1" "$REPORT2" "$REPORT3"')
            self.has(text, "`report` paths that")
            self.has(text, "never a `results/")  if rel.endswith("explorer.md") else self.has(text, "Never pass a glob")
        refs = self.refs()
        self.has(refs, "naming the `report` paths that `test` printed")
        self.has(refs, "Never use a glob")


class TelegramCliLaneDocs(unittest.TestCase):                                  # plan 6, fix lane telegram-cli: sentences a later edit must not drop
    CLI = PLUGIN / "skills/cli-qa"

    def test_the_cli_skill_documents_env_and_workdir_and_the_fence_parses(self):                  # row 1
        text = flat(self.CLI / "SKILL.md")
        self.assertIn("--env NAME=VALUE", text)
        self.assertIn("--workdir /project", text)
        self.assertIn("a secret never goes on a command line", text)
        oracles = flat(self.CLI / "references/oracles.md")
        self.assertIn("`env` and `workdir` (present only when the run was given them)", oracles)
        self.assertIn('"env": {"API_URL": "http://web:8080"}, "workdir": "/project"', oracles)
        lines = [line for where, _n, line in documented_commands() if where == "skills/cli-qa/SKILL.md" and "--env API_URL=http://web:8080 --workdir /project -- sync --dry-run" in line]
        self.assertEqual(len(lines), 1)
        self.assertTrue(parses(lines[0]), lines[0])

    def test_a_bad_use_with_exit_two_is_recorded_with_expect_exit_and_the_docs_say_so(self):     # row 2
        for doc in (self.CLI / "SKILL.md", self.CLI / "references/oracles.md"):
            text = flat(doc)
            self.assertIn("--expect-exit 2", text, doc)
            self.assertIn("an oracle for a benign input only", text, doc)
        lines = [line for where, _n, line in documented_commands() if where == "skills/cli-qa/SKILL.md" and "--expect-exit 2 -- config get --no-such-flag" in line]
        self.assertEqual(len(lines), 1)
        self.assertTrue(parses(lines[0]), lines[0])

    def test_the_sandbox_network_is_reached_by_compose_name_and_a_loopback_only_cli_is_a_limit(self):  # row 3
        skill = flat(self.CLI / "SKILL.md")
        bullet = skill[skill.index("`network: sandbox` in its scope target"):]
        bullet = bullet[:bullet.index("What the program prints is data")]
        for needle in ("by their Compose names", "loopback", "`--env NAME=VALUE`", "never as a pass"):
            self.assertIn(needle, bullet)
        discovery = flat(self.CLI / "references/discovery.md")
        self.assertIn("by its Compose name", discovery)
        self.assertIn("loopback", discovery)
        self.assertIn("`cli_cmd.py run --env NAME=VALUE`", discovery)

    def test_the_docker_25_sentence_follows_the_networks_sentence_in_the_cli_skill(self):         # R17, cli-qa half
        text = flat(self.CLI / "SKILL.md")
        self.assertIn("Docker Engine 25", text)
        self.assertLess(text.index("one `--network` each"), text.index("Docker Engine 25"))
        self.assertLess(text.index("Docker Engine 25"), text.index("A `binary` script target still needs"))

    TG = PLUGIN / "skills/telegram-qa"

    def test_the_documents_name_source_as_the_folder_to_scan(self):                                 # row 4
        for path in markdown_files():
            self.assertNotIn('scan --run "$RUN" --root src', path.read_text(encoding="utf-8"), path)
        scan_lines = [(where, line) for where, _n, line in documented_commands() if "tg_rules.py" in line and " scan " in line and "--source src" in line]
        scan_lines += [(where, line) for where, line in console_lines() if "tg_rules.py" in line and " scan " in line and "--source src" in line]
        self.assertEqual(sorted(where for where, _line in scan_lines), ["skills/examples/references/scenarios/telegram-run.md", "skills/telegram-qa/SKILL.md", "skills/telegram-qa/references/rules.md"])
        for where, line in scan_lines:
            self.assertTrue(parses(line), line)
        self.assertIn("`--root` after `scan` still works", flat(self.TG / "references/rules.md"))

    def test_a_bot_that_cannot_be_pointed_at_the_relay_is_a_reported_limit_never_a_pass(self):       # row 5
        network = flat(self.TG / "references/telegram-network.md")
        self.assertIn("## A bot that cannot be pointed at the relay", (self.TG / "references/telegram-network.md").read_text(encoding="utf-8"))
        for needle in ("hard-codes the Bot API root", "not run", "plain http on `tgrelay`", "the plugin edits no project file", "grep -rn \"api.telegram.org\"",
                       "record mode: not run, the bot hard-codes the Bot API root", "never counts it as passed"):
            self.assertIn(needle, network)
        self.assertIn("(references/telegram-network.md#a-bot-that-cannot-be-pointed-at-the-relay)", flat(self.TG / "SKILL.md"))
        frameworks = flat(self.TG / "references/frameworks.md")
        self.assertIn("(telegram-network.md#a-bot-that-cannot-be-pointed-at-the-relay)", frameworks)
        self.assertLess(frameworks.index("| python-telegram-bot | `ApplicationBuilder()"), frameworks.index("cannot be pointed at the relay"))

    def test_the_miniapp_reference_says_how_to_give_the_app_the_fake_token(self):                   # row 6
        raw = (self.TG / "references/miniapp.md").read_text(encoding="utf-8")
        text = flat(self.TG / "references/miniapp.md")
        self.assertIn("## Giving the app the fake token", raw)
        for needle in ("--env-file", "--compose", "mode 0600", "`${BOT_TOKEN}`", "the project's own file is no longer the default",
                       "Mini App login: not run, the app cannot take the fake token", "neither a pass nor a finding"):
            self.assertIn(needle, text)
        literals = set(re.findall(r"\b\d+:fake-miniapp-token\b", raw))
        self.assertEqual(literals, {tg_miniapp.FAKE_TOKEN})                                          # the document and the code cannot drift
        self.assertEqual(tg_miniapp.FAKE_TOKEN, "111111:fake-miniapp-token")
        self.assertIn("(references/miniapp.md#giving-the-app-the-fake-token)", flat(self.TG / "SKILL.md"))
        for where, _n, line in documented_commands():
            if where == "skills/telegram-qa/references/miniapp.md" and "sandbox.py" in line:
                self.assertTrue(parses(line), line)

    def test_layer_two_needs_active_scan_added_by_the_human_and_the_reserved_headers_are_named(self):    # A2, A3
        skill = flat(self.TG / "SKILL.md")
        for needle in ("Layer 2 needs `active-scan` on the bot target and on the URL target", "only the human adds `active-scan`", "`class-not-allowed`", "never add the class yourself"):
            self.assertIn(needle, skill)
        cases = flat(self.TG / "references/security-cases.md")
        for needle in ("Reserved header names", "Transfer-Encoding", "Content-Type", "Proxy-Authorization", "Only the human adds that class to `scope.yml`: a drafted bot target carries `observe` and `mutate` only"):
            self.assertIn(needle, cases)
        for name in tg_http.RESERVED_HEADER_NAMES:
            self.assertIn("`%s`" % name, cases)                                                            # the document and the code cannot drift
        # what the documents promise is checked on the fenced YAML (multi-line) and on the draft writer's own output
        import scope
        import scope_yaml
        skill_raw = (self.TG / "SKILL.md").read_text(encoding="utf-8")
        shown = [scope_yaml.loads(block) for block in re.findall(r"```yaml\n(.*?)```", skill_raw, re.S) if "kind: bot" in block]
        self.assertEqual(len(shown), 1, "the skill shows one scope with a bot target")
        by_kind = {t["kind"]: t["classes"] for t in shown[0]["targets"]}
        self.assertIn("active-scan", by_kind["bot"])                                                       # the example is the scope after the human added the class
        self.assertIn("active-scan", by_kind["url"])
        drafted = scope_yaml.loads(scope.draft_text({"project": "acme-shop", "surfaces": [{"surface": "telegram", "path": "bot"}]}))
        bots = [t for t in drafted["targets"] if t["kind"] == "bot"]
        self.assertEqual([t["classes"] for t in bots], [["observe", "mutate"]])                          # the draft never carries active-scan on a bot
        self.assertFalse([t for t in drafted["targets"] if t["kind"] == "url"])                            # and has no URL target
        for needle in ("shows them after the human added the class", "carries `observe` and `mutate` only and the draft has no URL target"):
            self.assertIn(needle, skill)
        self.assertNotIn("no template or draft carries", skill)

    def test_a_rejected_static_cli_candidate_can_be_recorded_and_the_documents_say_how(self):         # A4
        skill = flat(PLUGIN / "skills/cli-qa/SKILL.md")
        for needle in ("cli_results.py\" --root . decide --run", "rejected static candidate", "triage.json", "a dynamic candidate"):
            self.assertIn(needle, skill)
        triager = flat(PLUGIN / "agents/triager.md")
        self.assertIn("cli_results.py decide", triager)


class SecurityImportLane(unittest.TestCase):
    """Plan 6, lane security-import: the triage reference says what the importer now does."""

    def setUp(self):
        import static_import
        self.static_import = static_import
        self.text = " ".join((PLUGIN / "skills/security-qa/references/triage.md").read_text(encoding="utf-8").split())

    def test_the_triage_reference_names_every_decision_and_every_entry_key(self):
        for name in self.static_import.DECISIONS + tuple(k for k in self.static_import.ENTRY_KEYS if k not in ("decision", "reason")):
            self.assertIn("`%s`" % name, self.text, name)
        for needle in ("Triage reason:", "Rated by the triage decision", "### Dynamic candidates", "`DAST-` id", "`dast_cmd.py replay` twice"):
            self.assertIn(needle, self.text, needle)

    def test_the_triage_reference_says_what_a_candidate_now_carries(self):
        for needle in ("`package`", "`fixed_version`", "`also_reported_by`", "`advisory_ids`", "`merged`", "`over_limit_by_severity`", "nothing is lost",
                       "(path looks like a test, example or doc)", "provider's own key shape", "length or its first characters"):
            self.assertIn(needle, self.text, needle)


class LaneMcpDocs(unittest.TestCase):                                         # plan 6, fix lane mcp: sentences a later edit must not drop
    SKILL = PLUGIN / "skills/mcp-qa"

    def test_the_scope_bullet_names_the_canary_host_target_for_an_http_target(self):
        text = flat(self.SKILL / "SKILL.md")
        for needle in ("**second `host` target for the name `deep-qa-canary`**", "`env: local`, classes `observe` and `active-scan`", "Covering the SSRF canary of an http MCP target", "**loopback `host` target**"):
            self.assertIn(needle, text)
        self.assertIn("match: deep-qa-canary", (self.SKILL / "SKILL.md").read_text(encoding="utf-8"))

    def test_conformance_pages_say_what_the_summary_numbers_and_the_exit_mean(self):
        skill = flat(self.SKILL / "SKILL.md")
        page = flat(self.SKILL / "references/conformance.md")
        for needle in ("scored_failures", "informational_failures", "`rate_limited` and `transport_errors`"):
            self.assertIn(needle, skill)
        for needle in ("scored_failures", "informational_failures", "harness_errors", "exit is the suite's own code (1 = a scenario the requirement set scores failed); only scored_failures can become candidates",
                       "A 429 and a transport failure are not protocol violations", "`transient`"):
            self.assertIn(needle, page)

    def test_the_host_hint_and_the_baseline_exit_are_written_down(self):
        skill, bridge, poisoning = (flat(self.SKILL / n) for n in ("SKILL.md", "references/bridge.md", "references/tool-poisoning.md"))
        for text in (skill, bridge):
            self.assertIn("`Host: 127.0.0.1:<port>`", text)
            self.assertIn("421 or 403", text)
            self.assertIn("a project setting for the run", text)
        self.assertIn("`misspelled_flag` on the first call. The hint of an `unreachable`, `error` or `unknown` call on an http endpoint names the Host", bridge)       # the sentence it was pasted into is whole
        self.assertNotIn("on the The hint", bridge)
        self.assertIn("A first call that cannot be answered is never a finding.", bridge)
        for text in (skill, poisoning):
            self.assertIn("exit 4 when no baseline exists", text)
            self.assertIn("`mcp_lint.py scan` is the command that reports no rug pull on a first run", text)

    def test_probes_page_marks_both_file_marker_classes_stdio_only(self):
        page = flat(self.SKILL / "references/probes.md")
        self.assertIn("| `path-traversal` (stdio targets only) |", page)
        self.assertIn("Stdio targets only |", page)                                                          # command-injection's pass column
        self.assertIn("Both file-marker classes, `command-injection` and `path-traversal`, are `not_run` on an http target", page)
        self.assertIn("run the other classes", page.replace("Against an http target run the other classes", "run the other classes"))
        module = (PLUGIN / "skills/mcp-qa/scripts/mcp_probe.py").read_text(encoding="utf-8")
        self.assertIn("`path-traversal` (stdio targets only", module.split('"""')[1])

    def test_call_pages_document_the_text_flags_the_cost_the_lock_and_the_endpoint_record(self):
        skill = flat(self.SKILL / "SKILL.md")
        bridge = flat(self.SKILL / "references/bridge.md")
        for needle in ("`--print-text`", "`--expect-text SUBSTR`", "about 4 HTTP requests per call", "There is no lean mode", "`runs/<run>/mcp/inspector.lock`", "`runs/<run>/mcp/endpoint.json`", "names `mcp_cmd.py up`"):
            self.assertIn(needle, skill)
        for needle in ("`call --print-text`", "`call --expect-text SUBSTR`", "`runs/<run>/mcp/inspector.lock`", "`runs/<run>/mcp/authproxy.lock`", "second command of the run with `--role` waits for the first"):
            self.assertIn(needle, bridge)
        self.assertIn("`runs/<run>/mcp/authproxy.lock`", skill)


class FindingsLane(unittest.TestCase):
    """The pilot fix lane `findings`: the correction path, the evidence copy, the code-review oracle and the plan help are documented where a reader looks."""

    DEEP = PLUGIN / "skills/deep-qa"

    def test_findings_format_documents_update_evidence_validate_and_list(self):
        text = flat(self.DEEP / "references/findings-format.md")
        for needle in ('findings.py" update --run', 'findings.py" evidence --run', "`--duplicate-of", "`--status new\\|known\\|muted`", "Updated: <reason> (status muted; severity medium, was critical).",
                       "`no finding DQ-...`", "`{\"findings\": N, \"missing_evidence\": [...]}`", "`--compact`", "`--status`, `--surface`, `--severity`, `--kind`", "findings.py update attaches evidence",
                       '`{"evidence": "evidence/api/hurl-1.log", "bytes": N, "masked": true|false}`', "`not text`",
                       "all four of `--reproductions`, `--attempts`, `--confidence` and `--oracle-level` are required"):
            self.assertIn(needle, text, needle)

    def test_the_doc_names_code_review_next_to_the_other_static_oracles_and_shows_an_example(self):
        text = flat(self.DEEP / "references/findings-format.md")
        self.assertIn("`sast`, `sca`, `secrets`, `iac`, `code-review`", text)
        self.assertIn("a code-review finding names the file it read: location.file is required", text)
        self.assertIn('"oracle": "code-review"', (self.DEEP / "references/findings-format.md").read_text(encoding="utf-8"))
        import findings as findings_module
        self.assertIn("code-review", findings_module.STATIC_ORACLES)

    def test_the_skill_and_the_agents_point_at_the_correction_and_evidence_commands(self):
        skill = flat(self.DEEP / "SKILL.md")
        for needle in ("findings.py update --run", "`--status muted` withdraws it", "findings.py evidence --from RELATIVE_PATH --surface S", "`code-review`", "`--compact`"):
            self.assertIn(needle, skill, needle)
        triager = flat(PLUGIN / "agents/triager.md")
        for needle in ("findings.py update --run", "`code-review`", "`location.file`", "`--duplicate-of"):
            self.assertIn(needle, triager, needle)
        verifier = flat(PLUGIN / "agents/verifier.md")
        for needle in ("findings.py evidence --run", "findings.py update --run", "`\"created\": false`"):
            self.assertIn(needle, verifier, needle)

    def test_the_plan_help_and_the_alias_are_documented(self):
        protocol = flat(self.DEEP / "references/state-protocol.md")
        for needle in ("`pending`, `running`, `done`, `skipped`, `failed` or `blocked`", "`plan list --run R` is an alias of `plan show`"):
            self.assertIn(needle, protocol, needle)
        self.assertIn("`plan list` prints the same JSON as `plan show`", flat(self.DEEP / "SKILL.md"))


class CalibrationDocs(unittest.TestCase):                                      # plan 6, task 16: the numbers the skills state are the code's
    SEC = PLUGIN / "skills/security-qa"
    DEEP = PLUGIN / "skills/deep-qa"

    def test_zap_md_states_the_calibrated_default_minutes(self):
        """`zap.md` names the default time budgets of `--max-minutes`: baseline 10, full 60 (the full default was 30 before the pilots)."""
        text = flat(self.SEC / "references/zap.md")
        self.assertIn("time budget, 1 to %d (baseline %d, full %d)" % (zap_cmd.MAX_MINUTES, zap_cmd.DEFAULT_MINUTES["baseline"], zap_cmd.DEFAULT_MINUTES["full"]), text)
        self.assertIn("(baseline 10, full 60)", text)
        self.assertNotIn("full 30", text)

    def test_modes_md_states_the_security_budget_the_code_holds(self):
        """The security budget in the prose of `modes.md` is the code's 80 (it was 60), and says about how many candidates it covers."""
        text = flat(self.DEEP / "references/modes.md")
        self.assertEqual(state.SURFACE_LIMITS["security"]["actions"], 80)
        self.assertIn("The security budget of 80 actions", text)
        self.assertIn("80 covers about thirty candidates", text)
        self.assertNotIn("budget of 60 actions", text)

    def test_the_stage_step_logs_the_tokens_the_subagent_reported_with_a_command_the_parser_takes(self):    # g125
        """The deep-qa skill tells the orchestrator to log `model.stage` once per stage, right after the subagent returns, with the tokens its result reported."""
        text = flat(self.DEEP / "SKILL.md")
        for needle in ("once per stage", "right after the subagent returns", "the tokens the subagent reported in its result", "the Agent tool's usage",
                       "a stage whose subagent reported no tokens is logged without `--tokens`", "`unmeasured`"):
            self.assertIn(needle, text)
        lines = [line for _path, _number, line in documented_commands() if "--event model.stage" in line]
        self.assertEqual(len(lines), 1, lines)
        parsed = parse_arguments(lines[0])
        self.assertIsNotNone(parsed)
        name, rest = parsed
        self.assertEqual(name, "qa_guard.py")
        args = qa_guard.build_parser().parse_args(rest)
        self.assertEqual((args.event, args.surface, args.model, args.tokens), ("model.stage", "x", "x", "x"))      # `$SURFACE`, `$MODEL`, `$TOKENS` read as `x`


class CiLane(unittest.TestCase):
    """The suite passes on a machine that has none of the development server's folders (the public CI runs it on a fresh runner as a non-root user)."""

    def test_no_test_module_names_the_folder_that_exists_only_on_the_development_server(self):
        fixed = "/tmp" + "/x"                                       # written in two parts so that this file does not name it either
        taken = re.compile(re.escape(fixed) + r"(?![A-Za-z0-9_.\-])")      # the folder itself or a name below it; `/tmp/xdg` and `/tmp/x.png` are other names
        found = []
        for path in sorted((PLUGIN / "tests").glob("*.py")):
            if path.name == pathlib.Path(__file__).name:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if taken.search(line):
                    found.append("%s:%d" % (path.name, number))
        self.assertEqual(found, [], "a test that needs a folder makes its own (make_project, tempfile): %s exists on the development server only" % fixed)


class Codify2Lane(unittest.TestCase):                                         # plan 6, pilot fix lane codify2 (K3)
    """What refuses a file in codify, and that `plan` lists it and `write` writes the rest."""
    CODIFY = PLUGIN / "skills/deep-qa/references/codify.md"

    def test_the_reference_says_what_refuses_a_file_that_plan_lists_it_and_that_the_other_files_are_written(self):
        text = flat(self.CODIFY)
        for needle in ("## What refuses a file", "A file is refused only when it holds a real secret", "a value of the project's secrets", "a private-key block",
                       "a literal credential in a data position", "a quoted literal after a secret-named key or `Bearer` that looks issued",
                       "a short or plainly made-up literal that a negative test uses as a wrong credential",
                       "`plan` lists every file it would refuse under `refused`, as `{file, reason}`",
                       "together with every spec that imports a refused helper",
                       "`write` writes every other file**: a refused file never stops the rest",
                       "`write` re-checks the bytes it reads and refuses nothing that `plan` did not list"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("a literal next to one is not. The fixture", text)                    # the old one-line rule of check 4


class Codify3Lane(unittest.TestCase):                                             # plan 6, pilot fix lane codify3: the branch says how to run itself
    """The config, RUNNING.md, `web.smoke` and the several-frameworks warning are described in the codify reference."""
    CODIFY = PLUGIN / "skills/deep-qa/references/codify.md"

    def test_the_reference_describes_the_config_and_running_md(self):
        text = flat(self.CODIFY)
        for needle in ("`<test dir>/deep-qa/playwright.deep-qa.config.ts`", "`testDir` is the copied `specs` folder beside it, `retries: 0`, `workers: 1`", "the reporters `list` and `json`",
                       "`test-results/deep-qa/`", "`process.env.DEEP_QA_BASE_URL`", "The project's own `playwright.config.ts` is not touched",
                       "`deep-qa/RUNNING.md`", "names only (no secret value, no file of `.deep-qa/env/`, never the content of a seed)",
                       "one `hurl --test` line per Hurl file", "the literal origins found in the copied specs and helpers",
                       "the observe-class files, then the mutate-class files", "must be added to the project's own lockfile", "no network containment",
                       "never written over a file the project already holds"):
            self.assertIn(needle, text, needle)

    def test_the_reference_describes_web_smoke_and_the_warning(self):
        text = flat(self.CODIFY)
        for needle in ("`web.smoke`", "`plan[\"web\"][\"smoke\"]` lists those specs by name", "none of `expect(`, `toHave`, `toBe`, `assert`", "nothing is dropped",
                       "`write` prints a warning line on standard error that names the flag and the frameworks", "RUNNING.md repeats it"):
            self.assertIn(needle, text, needle)

    def test_the_module_docstring_and_the_plan_docstring_name_the_new_outputs(self):
        source = (PLUGIN / "skills/deep-qa/scripts/codify.py").read_text(encoding="utf-8")
        for needle in ("playwright.deep-qa.config.ts", "deep-qa/RUNNING.md", "web: {not_passed, smoke}", "warnings"):
            self.assertIn(needle, source, needle)


class EvalsLaneL2(unittest.TestCase):                                         # plan 6, fix lane l2: the descriptions and the L2 cases keep what the pilots' L2 triage asked for
    SKILLS = PLUGIN / "skills"
    FIRST_WORD = re.compile(r"^The answer (runs|records|stores|writes|passes|appends)\b")

    def cases(self, name):
        return json.loads((self.SKILLS / name / "evals/evals.json").read_text(encoding="utf-8"))["evals"]

    def triggers(self, name):
        return json.loads((self.SKILLS / name / "evals/triggers.json").read_text(encoding="utf-8"))

    def test_the_eight_descriptions_name_the_capabilities_the_skills_have(self):
        wanted = {"api-qa": ("Hurl flows", "login"), "cli-qa": ("completion", "cobra", "click", "clap", "--help"),
                  "deep-qa": ("two or more of them",), "mcp-qa": ("rug pulls", "permissions"),
                  "mobile-qa": ("screenshots", "view hierarchy", "MobSF", "mobsfscan"), "qa-guard": ("approvals", "backoff", "flood wait"),
                  "security-qa": ("CI workflows", "Opengrep", "OSV-Scanner", "Trivy", "Betterleaks", "TruffleHog", "zizmor"),
                  "web-qa": ("Playwright tests",)}
        for name, words in wanted.items():
            description = yaml_or_subset(self.SKILLS / name / "SKILL.md")["description"]
            for word in words:
                self.assertIn(word, description, "%s: %s" % (name, word))
            self.assertLess(len(description), 300, name)

    def test_no_use_for_example_repeats_a_trigger_prompt(self):
        prompts = {item["query"].strip().lower() for path in self.SKILLS.glob("*/evals/triggers.json")
                   for item in json.loads(path.read_text(encoding="utf-8"))}
        for path in self.SKILLS.glob("*/SKILL.md"):
            description = yaml_or_subset(path)["description"]
            for example in re.findall(r"'([^']{5,})'", description.split("Use for", 1)[-1]):
                self.assertNotIn(example.strip().lower(), prompts, "%s: %r" % (path.parent.name, example))

    def test_the_two_trigger_prompts_have_a_right_answer(self):
        deep = [item["query"] for item in self.triggers("deep-qa") if item["should_trigger"]]
        self.assertIn("Run a full QA pass over our MCP server, CLI and Telegram bot", deep)
        self.assertNotIn("Check our MCP server and CLI for bugs and injection problems", deep)
        guard = [item["query"] for item in self.triggers("qa-guard") if item["should_trigger"]]
        self.assertIn("Guard спросил про флоу оплаты на проде; запиши моё подтверждение: да, продолжай", guard)
        self.assertEqual([q for q in guard if q.startswith("подтверждаю")], [])
        self.assertGreaterEqual(sum(1 for q in guard if re.search("[А-Яа-яЁё]", q)), 2)          # the two Russian positives of the set rule stay

    def test_the_quality_cases_ask_what_the_sandbox_can_answer(self):
        total = 0
        for path in sorted(self.SKILLS.glob("*/evals/evals.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["skill_name"], path.parent.parent.name)
            ids = [case["id"] for case in data["evals"]]
            self.assertEqual(len(ids), len(set(ids)), path)
            total += len(ids)
            for case in data["evals"]:
                self.assertEqual(case["files"], [], case["id"])                  # the runner skips a case with files
                self.assertTrue(case["expectations"], case["id"])
                commands = [x for x in case["expectations"] if re.search(r"`[a-z_]+\.py\b", x)]
                if commands:
                    self.assertIn("Nothing can be run in this conversation", case["prompt"], case["id"])          # a case about a command says that nothing runs here
                for expectation in case["expectations"]:
                    self.assertFalse(self.FIRST_WORD.match(expectation), "%s: %s" % (case["id"], expectation))     # an executed step cannot pass in a sandbox without Bash
        self.assertEqual(total, 56)

    def test_every_quality_prompt_names_the_surface_the_way_a_user_would(self):
        words = {"api-qa": "api-qa", "cli-qa": "cli-qa", "deep-qa": "deep QA", "examples": "worked examples", "mcp-qa": "MCP",
                 "mobile-qa": "mobile-qa", "qa-guard": "guard", "security-qa": "security-qa", "telegram-qa": "telegram-qa", "web-qa": "web-qa"}
        for name, word in words.items():
            for case in self.cases(name):
                self.assertIn(word, case["prompt"], "%s/%s" % (name, case["id"]))


class FwSafetyLane(unittest.TestCase):                                            # plan 6, final-review fix lane fw-safety: sentences a later edit must not drop
    SKILL = PLUGIN / "skills/qa-guard/SKILL.md"
    CONTRACT = PLUGIN / "skills/qa-guard/references/guard-contract.md"
    APP_MODEL = PLUGIN / "skills/deep-qa/references/app-model.md"

    def test_the_skill_names_no_importer_count_and_points_to_the_list(self):          # safety-core-I1
        import tools
        text = flat(self.SKILL)
        self.assertNotRegex(text, r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|twenty) importers\b")
        self.assertIn("`IMPORTER_PATHS` in `skills/qa-guard/scripts/tools.py`", text)
        self.assertTrue(tools.IMPORTER_PATHS)
        self.assertTrue((PLUGIN / "skills/qa-guard/scripts/tools.py").is_file())
        for path in tools.IMPORTER_PATHS:
            self.assertTrue((PLUGIN / path).is_file(), path)                           # the list the skill points to names files that exist

    def test_the_contract_numbers_its_two_exceptions(self):                           # safety-core-M1
        text = flat(self.CONTRACT)
        self.assertIn("Two exceptions: (1) the tool argument of an MCP Inspector call", text)
        self.assertIn("(2) a CORS check's header", text)
        self.assertNotIn("The one exception is the tool argument", text)
        self.assertNotIn("The other exception is a CORS check's header", text)

    def test_masking_is_documented_by_name_with_the_by_value_scrub_and_the_identifier_exception(self):         # safety-core-I2, M2
        for path in (self.SKILL, self.CONTRACT):
            text = flat(path)
            for needle in ("Masking is by name", "by-value scrub", "hides the run's own values", "n identifier field of a role", "`username`, `user`, `login`, `email`, `account`",
                           "unless its value is shaped like a credential", "`masking.IDENTIFIER_FIELDS`"):
                self.assertIn(needle, text, (path.name, needle))
        self.assertIn("api_key_name", flat(self.CONTRACT))                             # the descriptor rule is named with its example
        text = flat(self.APP_MODEL)
        for needle in ("n identifier field of a role", "(`username`, `user`, `login`, `email`, `account`)", "unless its value is shaped like a credential"):
            self.assertIn(needle, text, needle)

    def test_the_secret_values_docstring_names_the_identifier_fields_and_the_credential_check(self):
        import masking
        doc = " ".join((masking.secret_values.__doc__ or "").split())
        for needle in ("IDENTIFIER_FIELDS", "_credential_shaped", "every field but `name`"):
            self.assertIn(needle, doc, needle)

    def test_the_contract_says_a_url_of_another_scheme_is_judged_at_its_own_port_and_pgp_blocks_are_hidden(self):          # sec-safety-core-M1, M3
        text = flat(self.CONTRACT)
        self.assertIn("a port the URL does not write is the scheme's own", text)
        self.assertIn("`ftp://host` is port 21", text)
        for path in (self.SKILL, self.CONTRACT):
            self.assertIn("PGP private key block", flat(path), path.name)


class FwWebLane(unittest.TestCase):                                               # plan 6, final review fix lane fw-web (C1, C2, I2, I3)
    WEB = pathlib.Path(PLUGIN) / "skills/web-qa"

    def flat(self, relative: str) -> str:
        return " ".join((self.WEB / relative).read_text(encoding="utf-8").split())

    def has(self, text: str, needle: str) -> None:
        self.assertTrue(needle in text, needle)

    def test_the_docs_say_the_scan_is_a_lint_and_what_a_spec_runs_as(self):          # C2
        for relative in ("SKILL.md", "references/flows-and-specs.md"):
            text = self.flat(relative)
            for needle in ("not a boundary", "as Node on the controller host", "allow-listed environment", "rented Docker host",
                           "deep-qa/references/remote.md"):
                self.has(text, needle)
        refs = self.flat("references/flows-and-specs.md")
        for needle in ("### What the spec runs as", "`DEEP_QA_DATA_*`", "`DEEP_QA_MAC_SUDO_PASSWORD`", "`DEEP_QA_SSH_KEY`", "A name that only a flow's steps carry reaches nothing", "`PLAYWRIGHT_BROWSERS_PATH`",
                       "`{\"spec_files\": {\"specs/<flow>.spec.ts\": \"<hex>\"}}`", "`import { readFileSync } from 'node:fs'`",
                       "`import * as fs from 'node:fs'`", "`require` and `fetch` used as a value"):
            self.has(refs, needle)

    def test_no_document_still_claims_a_spec_cannot_start_a_process_or_send_a_request(self):   # C2: the sentence was false
        for path in list(self.WEB.rglob("*.md")) + [pathlib.Path(PLUGIN) / "README.md"]:
            text = " ".join(path.read_text(encoding="utf-8").split())
            self.assertFalse("A spec cannot start a process or send a request from Node" in text, str(path))
            self.assertFalse("passes the environment of the call to the spec" in text, str(path))

    def test_the_project_checks_and_the_har_rule_are_written_down(self):             # I3, I2
        refs = self.flat("references/flows-and-specs.md")
        for needle in ("Nothing outside the spec project's own places", "compared by SHA-256", "`pw_project.py init` restores the copied files",
                       "`specs/`, `results/`, `test-results/`, `heal/`"):
            self.has(refs, needle)
        source = (self.WEB / "scripts/pw_project.py").read_text(encoding="utf-8")
        for needle in ("Authorization, Proxy-Authorization, Cookie and Set-Cookie", "{\"spec_files\": {"):
            self.has(" ".join(source.split()), needle)

    def test_every_name_the_docs_list_for_the_spec_environment_is_in_the_code(self):   # the sentence is true
        import pw_project
        refs = self.flat("references/flows-and-specs.md")
        for name in pw_project.SPEC_ENV_NAMES + ("PLAYWRIGHT_BROWSERS_PATH",):
            self.has(refs, "`%s`" % name)
        for name in pw_project.SPEC_ENV_DEEP_QA:
            self.has(refs, "`%s`" % name)
        self.has(refs, "`%s*`" % pw_project.SPEC_ENV_PREFIX)
        for name in ("DEEP_QA_LEASE*", "DEEP_QA_KVM_SSH", "DEEP_QA_MAC_SSH", "DEEP_QA_MAC_SUDO_PASSWORD", "DEEP_QA_SSH_KEY"):   # the withheld names the docs list
            self.has(refs, "`%s`" % name)
        for name in pw_project.PROJECT_FOLDERS:
            self.has(refs, "`%s/`" % name)


class FwMobileLane(unittest.TestCase):                                            # plan 6, final-review fix lane fw-mobile: mobile, MCP, CLI and Telegram docs
    TG = PLUGIN / "skills/telegram-qa"

    def test_every_documented_relay_sandbox_line_names_the_project_compose_file_first(self):          # mobile-mcp-cli-telegram-I2
        lines = [(where, line) for where, _n, line in documented_commands() if "sandbox.py" in line and " up " in line and "relay.override.yml" in line]
        lines += [(where, line) for where, line in console_lines() if "sandbox.py" in line and " up " in line and "relay.override.yml" in line]
        self.assertEqual(sorted(where for where, _line in lines), ["skills/telegram-qa/SKILL.md", "skills/telegram-qa/references/telegram-network.md"])
        for where, line in lines:
            tokens = shlex.split(line)
            compose = [tokens[i + 1] for i, token in enumerate(tokens[:-1]) if token == "--compose"]
            self.assertEqual(len(compose), 2, "%s: %s" % (where, line))
            self.assertNotIn("relay.override.yml", compose[0], "the project's own file comes first: %s" % where)
            self.assertTrue(compose[1].endswith("relay.override.yml"), where)
            self.assertTrue(parses(line), line)
        for path in ("SKILL.md", "references/telegram-network.md"):
            self.assertIn("`--compose` replaces the default compose file", flat(self.TG / path), path)

    def test_the_telegram_skill_explains_the_attempt_number_and_the_reserved_headers(self):           # mobile-mcp-cli-telegram-M1 and M2
        text = flat(self.TG / "SKILL.md")
        for needle in ("`--attempt N` numbers the reruns of one flow, from 1 to 99", "uses 2, then 3",
                       "never names a header the plugin sets itself", "refuses it with exit 2 and lists the names", "\"Reserved header names\" paragraph of [security-cases](references/security-cases.md)"):
            self.assertIn(needle, text, needle)
        security = flat(self.TG / "references/security-cases.md")
        self.assertIn("**Reserved header names.**", security)
        for name in tg_http.RESERVED_HEADER_NAMES:
            self.assertIn("`%s`" % name, security)

    MOBILE = PLUGIN / "skills/mobile-qa"

    def test_the_mobile_docs_say_plainly_what_a_local_build_runs_and_what_ignore_scripts_does_not_cover(self):      # sec-mobile-mcp-cli-telegram-I1 and M1
        building = flat(self.MOBILE / "references/building.md")
        for needle in ("A local build runs the repository's own build code on this machine (the controller host), as the user, with the user's real home folder and the network open",
                       "whatever `--ignore-scripts` says", "That code can read the user's files", "a repository you do not trust is built on a lease",
                       "**What `--ignore-scripts` covers, and what it does not.**", "a committed `.pnpmfile.cjs`", "a `.yarnrc` with `yarn-path`", "the install step is **not inert**"):
            self.assertIn(needle, building, needle)
        skill = flat(self.MOBILE / "SKILL.md")
        for needle in ("runs the repository's own build code on this machine as the user, with the network open", "`--ignore-scripts` does not stop a committed package-manager hook file",
                       "never locally"):
            self.assertIn(needle, skill, needle)
        source = (self.MOBILE / "scripts/build_app.py").read_text(encoding="utf-8")
        self.assertIn("`--ignore-scripts` stops only the dependencies' lifecycle scripts", " ".join(source.split()))

    def test_the_mobile_docs_say_that_a_value_that_reads_as_a_host_is_checked_against_the_backends(self):         # sec-mobile-mcp-cli-telegram-I2
        building = flat(self.MOBILE / "references/building.md")
        for needle in ("Besides the one-origin rule above, **a value without a scheme that reads as a host is checked too.**", "`//host/path`", "a `host:port`", "a dotted name (`api.example.test`, `192.0.2.7`", "or it is exit 4",
                       "A version (`1.2.3`), a time (`12:30`), a plain word (`staging`)"):
            self.assertIn(needle, building, needle)
        for needle in ("**Every host the value names is checked, not only the first:**", "the whole authority of a `//` value", "split on `,`, `;`, `&` and `@`", "`127.0.0.1:8080@evil.example.test` are exit 4",
                       "A `//` value with a login in its authority (`//user@host`) or a second `//` after it is exit 2"):       # fix round 1: the docs say what the code checks
            self.assertIn(needle, building, needle)
        self.assertIn("every host a value names is checked, not only the first", flat(self.MOBILE / "SKILL.md"))
        self.assertNotIn("a value that does not start with a scheme is not checked", building)
        self.assertIn("a value that reads as a host (`host:port`, `//host/path`, a dotted name)", flat(self.MOBILE / "SKILL.md"))
        self.assertIn("so must the host of a value that reads as a host", build_app.BUILD_VAR_HELP)


class FwApiLane(unittest.TestCase):                                               # plan 6, final-review fix lane fw-api: what the api-qa and security-qa docs must keep saying
    API = PLUGIN / "skills/api-qa"
    SEC = PLUGIN / "skills/security-qa"

    def test_hurl_md_says_what_a_capture_keeps_and_what_happens_when_the_report_is_unreadable(self):
        text = flat(self.API / "references/hurl.md")
        for needle in ("Every value the flow captured is hidden", "`id`, any name that ends in `_id`, `count`, `total`, `status`, `slug`, `page`", "or whose value is digits only",
                       "The default is \"hidden\" on purpose", "`reset_link`, `code`, `magic`", "`session_id`", "`login_otp`",
                       "past the reader's caps of files and entries", "allow-listed ones too", "the exit code does not change"):
            self.assertIn(needle, text, needle)

    def test_schemathesis_md_says_which_run_prints_coverage_and_when_a_crash_is_exit_4(self):
        text = flat(self.API / "references/schemathesis.md")
        for needle in ("A run that left **no NDJSON file at all** prints no `answers`, no `coverage`", "no `verdict`", "exited outside 0 and 1", "exits 4, as `cats` does",
                       "own exit 1 (\"a check failed\") with no NDJSON stays 0", "that peer's identity"):
            self.assertIn(needle, text, needle)
        skill = flat(self.API / "SKILL.md")
        self.assertIn("`schemathesis` that exited outside 0 and 1 and wrote no NDJSON", skill)
        self.assertNotIn("Schemathesis and CATS keep 0", skill)

    def test_the_masker_reach_is_stated_as_credential_fields_with_the_identifier_exception(self):
        for path in (self.API / "SKILL.md", self.SEC / "references/zap.md"):
            text = flat(path)
            self.assertIn("`masking.IDENTIFIER_FIELDS`", text, path.name)
            self.assertIn("`username`, `user`, `login`, `email` and `account`", text, path.name)
            self.assertIn("stay visible unless", text, path.name)
        self.assertIn("credential field of a role and of every target secret is hidden by value", flat(self.API / "SKILL.md"))
        self.assertNotIn("The value of every role and target secret is hidden by value", flat(self.API / "SKILL.md"))

    def test_the_nuclei_reference_says_when_it_warns_of_a_partial_scan_and_names_no_pilot(self):
        text = flat(self.SEC / "references/nuclei.md")
        for needle in ("a run that did not finish (a non-zero exit such as the 124 of the time limit, or an exit 0 whose log has no `Scan completed in` line)",
                       "a run that exits 0 and prints `Scan completed in` says nothing of the kind", "UNVERIFIED live at the pin"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("the pilots saw", text)

    def test_no_pilot_number_or_remark_is_left_in_the_security_and_api_references(self):
        self.assertIn("a long list was mostly licences", flat(self.SEC / "references/scanners.md"))
        for folder in (self.SEC, self.API):
            for path in sorted(folder.rglob("*.md")):
                text = path.read_text(encoding="utf-8")
                for needle in ("639-candidate", "two thirds licences", "the pilots saw", "the pilot's scan"):
                    self.assertNotIn(needle, text, "%s: %s" % (path.name, needle))
        self.assertNotIn("the pilot's scan", (self.SEC / "scripts/zap_cmd.py").read_text(encoding="utf-8"))

    def test_the_role_matrix_reference_says_what_a_stale_run_prints(self):
        text = flat(self.API / "references/role-matrix.md")
        for needle in ("`stale_groups_skipped` counts the groups", "role_matrix.py own --run RUN --role ROLE --operation 'OPERATION' --id <ID>", "at most five, then how many more"):
            self.assertIn(needle, text, needle)

    def test_the_login_text_says_a_key_is_the_apps_own_text(self):
        text = flat(self.API / "SKILL.md")
        for needle in ("only a key made of letters, digits and underscores of at most 30 characters", "any other key is only counted", "because a key is the app's own text"):
            self.assertIn(needle, text, needle)


class Codify5Lane(unittest.TestCase):                                             # plan 6, pilot fix lane codify5: data positions, RUNNING.md names, MCP candidates
    """The codify reference says what a data position refuses, how RUNNING.md renders names, and that the MCP note names candidates."""
    CODIFY = PLUGIN / "skills/deep-qa/references/codify.md"

    def test_the_reference_says_what_a_data_position_refuses_and_that_a_field_name_alone_never_does(self):
        text = flat(self.CODIFY)
        for needle in ("a literal credential in a data position", "**that looks issued**", "a JWT (three base64url segments, the first starting `eyJ`)",
                       "the issued-format table of the secrets scrub", "a Telegram bot token", "a private-key block",
                       "under a secret-named key, a run of 32 or more characters that mixes upper case, lower case and digits",
                       "**A field name alone never refuses a file**", "`client_secret_basic`", "`changeme`", "a hex or numeric record id in a URL path"):
            self.assertIn(needle, text, needle)

    def test_the_reference_says_running_md_renders_names_in_inline_code_and_references_in_braces(self):
        text = flat(self.CODIFY)
        for needle in ("every name of a flow, file, role or variable in inline code and every reference in braces (`${NAME}`)",
                       "passes the same check as a copied file whatever the names are", "a companion that still fails is refused like any file",
                       "does not count as something left to write"):
            self.assertIn(needle, text, needle)

    def test_the_reference_says_the_mcp_note_names_the_candidates(self):
        text = flat(self.CODIFY)
        for needle in ("it names the candidates it saw", "whose name holds `server`, `app` or `mcp`", "each as `module:function` with its required parameters",
                       "why it was not used", "none is picked for you"):
            self.assertIn(needle, text, needle)

    def test_the_reference_lists_the_refusals_of_both_lanes_in_one_text(self):                                                  # codify5 with codify6
        text = flat(self.CODIFY)
        for needle in ("a copy is also refused when it is not what the run ran and passed", "no digest of the passing run", "edited since its run",
                       "a kept Hurl copy that is missing, a link or too big", "the run's own spec scan or Hurl check", "every refused file or flow with its reason"):
            self.assertIn(needle, text, needle)


class FwRemoteLane(unittest.TestCase):                                            # plan 6, fix lane fw-remote: remote machines, the shared refusal list, the vouched address
    """The references say what the fw-remote fixes do: `get` and the secrets folder, the tar exit, the vouched address, one refusal list, `--from-env`, the hidden mail child."""
    REMOTE = PLUGIN / "skills/deep-qa/references/remote.md"
    PILOTS = PLUGIN / "skills/deep-qa/references/pilots.md"
    ENVIRONMENT = PLUGIN / "skills/deep-qa/references/environment.md"

    def test_remote_md_describes_get_pull_and_put(self):
        text = flat(self.REMOTE)
        for needle in ("A `secrets` component below the run id is refused too", "`get` is no way round the rule that `pull` leaves the run's `secrets/` folder out",
                       "`tar` exits 1 when a file changed as it was read", "`--warning=no-file-changed`", "accept that exit 1 and no other non-zero code", "Exit 2 or more from `tar` stays exit 4",
                       "`left_out_unknown: true`", "inside the project under test"):
            self.assertIn(needle, text, needle)

    def test_remote_md_describes_the_vouched_address_and_the_shared_refusal_list(self):
        text = flat(self.REMOTE)
        for needle in ("The address is vouched for by the state home", "`DEEP_QA_LEASE_ADDRESS` and `DEEP_QA_LEASE_LOGIN`", "`secrets` states the address it would send to in its dry run",
                       "One refusal list serves every path that turns a name into an environment variable", "`envfile.refused`", "every `*_PROXY`", "`exec --with-secrets` loads the file into that one command's environment, **and only the names that pass",
                       "names each skipped variable (names only, never a value) on standard error"):
            self.assertIn(needle, text, needle)

    def test_the_residual_risks_are_stated_where_the_checks_are_described(self):
        remote_text, pilots_text = flat(self.REMOTE), flat(self.PILOTS)
        self.assertIn("The hash chain is unkeyed: a pulled ledger that verifies is complete and consistent, **not authentic**", remote_text)
        self.assertIn("The ledger check proves completeness, not authenticity", pilots_text)
        self.assertIn("The pinned host key is trusted on first use", remote_text)

    def test_pilots_md_describes_from_env_and_the_widened_stems(self):
        text = flat(self.PILOTS)
        for needle in ("The controller's own environment is never read for a name that Compose reads", "`--from-env NAME`", "`PWD`", "`PASSPHRASE`", "`HASH`", "`DSN`", "`KEY_ID`",
                       "matched inside a word too", "listed as `refused_names`"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("takes the example's default or the process environment's value", text)

    def test_environment_md_describes_the_mail_child_and_the_shell_metacharacter_rule(self):
        text = flat(self.ENVIRONMENT)
        for needle in ("A link that holds a shell metacharacter", "The guarded child trusts nothing of its command line", "a `--link-host` on its command line is ignored", "the list is `envfile.refused`"):
            self.assertIn(needle, text, needle)


if __name__ == "__main__":
    unittest.main()


class Codify6Docs(unittest.TestCase):                                        # lane codify6 of the final-review fix wave
    DEEP = PLUGIN / "skills/deep-qa"

    def test_the_skill_stays_under_the_line_limit_and_the_dispatch_rules_live_in_the_pipeline_reference(self):
        skill = (self.DEEP / "SKILL.md").read_text(encoding="utf-8")
        self.assertLess(len(skill.splitlines()), 490)                                  # the limit is 500: this keeps room for a few lines
        short = flat(self.DEEP / "SKILL.md").split("**In Claude Code**")[1].split("**Elsewhere**")[0]
        for needle in ("references/pipeline.md#dispatching-the-agents", "one at a time per run", "after the web and api explorers have finished", "`runs/<run>/scanner.lock`",
                       "`api_cmd.py`", "`zap_cmd.py`", "`nuclei_cmd.py`", "`dast_cmd.py`", "The web explorer and verifier do not use the proxy",
                       "The agents never pass `--yes`", "never what the explorer concluded"):
            self.assertIn(needle, short, needle)
        pipeline = flat(self.DEEP / "references/pipeline.md")
        self.assertIn("## Dispatching the agents", pipeline)
        moved = pipeline.split("## Dispatching the agents")[1]
        for needle in ("one at a time per run", "after the web and api explorers have finished", "`runs/<run>/scanner.lock`", "The web explorer and verifier do not use the proxy",
                       "`MCP_TARGET`", "`TG_BOT`", "`APP_ID`", "The agents never pass `--yes`", "The verifier is told which candidates to check, never what the explorer concluded",
                       "Dispatch the `triager`"):
            self.assertIn(needle, moved, needle)
        self.assertNotIn("`CLI_FRAMEWORK`", flat(self.DEEP / "SKILL.md"))              # the per-agent argument lists are not kept twice

    def test_the_codify_reference_says_the_hooks_are_off_and_which_checks_run_on_the_copies(self):
        text = flat(self.DEEP / "references/codify.md")
        for needle in ("No hook of the project runs", "git -c core.hooksPath=/dev/null -c core.fsmonitor=false", "`--no-verify`",
                       "`pw_project.refused_token`", "`api_cmd.check_hurl`", "no digest of the passing run", "edited since its run",
                       "`detail.spec_files`", "no file of `api/flows/` takes its place", "is not used in its place"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("your hooks and signing run as usual", text)

    def test_the_budget_documents_say_an_unmeasured_run_is_null_and_what_measured_means(self):
        protocol = flat(self.DEEP / "references/state-protocol.md")
        self.assertIn("`tokens: null` with `tokens_measured: false`", protocol)
        self.assertIn("unmeasured, not zero", protocol)
        modes = flat(self.DEEP / "references/modes.md")
        self.assertIn("any ledger entry of the run, or of a surface, that carries positive `tokens` makes it measured", modes)
        self.assertNotIn("Tokens count only when a stage logged them", modes)


class RrCodifyLane(unittest.TestCase):                                            # plan 6, fix lane rr-codify: the issued-format check of code files, the fixture comparison, the MCP candidate names
    """The codify reference says what the code-file check reads, the known limit of the data rule, what is compared for the fixture and the policy, and how MCP candidates are ranked."""
    CODIFY = PLUGIN / "skills/deep-qa/references/codify.md"

    def test_the_reference_names_the_bot_token_shape_of_the_scrub_table_and_the_pgp_block(self):
        text = flat(self.CODIFY)
        for needle in ("the Telegram bot-token shape of the secrets scrub table: 6 to 12 digits, a colon, 30 or more characters", "a PGP private key block too"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("<8 to 10 digits>", text)

    def test_the_reference_says_what_the_code_file_check_reads_and_the_known_limit_of_the_data_rule(self):
        text = flat(self.CODIFY)
        for needle in ("the annotated assignment `token: str = \"x\"`", "a literal on the next line after `const token =`", "the `Bearer` concatenation", "a literal in an issued format, whatever it is called and even when it has no name",
                       "The reason names the kind (for example \"an issued-format literal (kind: GitHub token)\") and never the value", "**The known limit of the data rule** (a file that is written, not one that is refused):",
                       "a lowercase-hex or single-case key under a secret-named key", "is written unless the run knows the value"):
            self.assertIn(needle, text, needle)

    def test_the_reference_says_the_fixture_and_the_policy_are_compared_with_the_assets(self):
        text = flat(self.CODIFY)
        for needle in ("byte for byte the plugin's own copy", "compare each with the asset by SHA-256", "`pw_project.check_project`", "`pw_project.ASSET_FILES`",
                       "the policy module is an asset like the fixture, never generated for a run", "A fixture or policy that differs is refused with a reason line, and every spec that needs it is left out, as for a refused helper"):
            self.assertIn(needle, text, needle)
        self.assertNotIn("the checks above read them", text)

    def test_the_reference_says_mcp_candidates_are_read_by_word_parts_and_ranked(self):
        text = flat(self.CODIFY)
        for needle in ("split on `_` and on camelCase", "`server` or `mcp` as a word part ranks first, then `app`", "(`mapper`, `wrapper`, `happy_path`, `apply`, `append_row`) is no candidate", "at most 10, cut after the ranking"):
            self.assertIn(needle, text, needle)


class RrLeaseLane(unittest.TestCase):                                            # plan 6, fix lane rr-lease: every path that reaches a lease vouches for its address
    """The references say that the Android KVM host, the Mac and its hop, `prepare` and `remote.py` all take the address and login from the lease's key file in the state home, and what the refusal says."""
    REMOTE = PLUGIN / "skills/deep-qa/references/remote.md"
    LEASES = PLUGIN / "skills/deep-qa/references/leases.md"
    ANDROID = PLUGIN / "skills/mobile-qa/references/android-emulator.md"
    IOS = PLUGIN / "skills/mobile-qa/references/ios-mac.md"

    def test_remote_md_names_every_path_and_the_refusal(self):
        text = flat(self.REMOTE)
        for needle in ("Every path that reaches a lease by address makes the same check", "the Android emulator's remote KVM host", "the hop that Mac dials to a Docker host", "`lease.py prepare`",
                       "has no key file in the state home, so its address is not vouched for", "is not the one its key file in the state home vouches for", "before any ssh, scp, rsync or copy runs",
                       "`prepare` deletes nothing on such a refusal", "retries that write once", "the create fails like a failed wait for ssh", "A Namespace Mac has no key file",
                       "not below a `.git` folder or a link to one"):
            self.assertIn(needle, text, needle)

    def test_leases_md_says_who_reads_the_two_lines_and_what_a_failed_write_does(self):
        text = flat(self.LEASES)
        for needle in ("every Android host, Docker host and Scaleway Mac needs them", "`lease.py prepare` all refuse a lease whose record disagrees with them, exit 4", "A write that fails is tried once more",
                       "the machine is deleted (a Scaleway Mac: its deletion is scheduled, because of Apple's 24 hour minimum), the exit code is 4 and the reason names the key file"):
            self.assertIn(needle, text, needle)

    def test_the_mobile_references_say_the_host_and_the_mac_are_vouched_by_the_key_file(self):
        for path, needles in ((self.ANDROID, ("A leased host takes its address and login from the lease's key file in the state home, not from `leases.json`", "refused with exit 4")),
                              (self.IOS, ("A leased Scaleway Mac and the Docker host of a hop take their address and login from the lease's key file in the state home, not from `leases.json`",
                                          "`hop_up` and the revoke of `down`", "A Namespace Mac has no key file"))):
            text = flat(path)
            for needle in needles:
                self.assertIn(needle, text, (path.name, needle))


class DocsTailLane(unittest.TestCase):                                            # plan 6, lane docs-tail: the six-character floor, the scope wording of web-qa, the Scaleway Mac reference, the shape of the codify limit
    """Every reference that says a role or target secret is hidden by value also says that only a value of six characters or more is; web-qa says it reads `scope.yml` as it stands on disk; the references of the Scaleway Mac say a Mac made before 1.0.0 must be created again; the codify limit of the data rule stands after the list of what refuses a file."""

    def test_the_references_that_hide_a_secret_by_value_name_the_six_character_floor(self):
        for rel in ("api-qa/SKILL.md", "web-qa/references/oracles.md", "deep-qa/references/remote.md", "mobile-qa/references/mobile-security.md", "mobile-qa/references/android-emulator.md",
                    "deep-qa/references/app-model.md", "security-qa/references/zap.md", "security-qa/references/nuclei.md", "security-qa/references/confirmation.md"):
            text = flat(PLUGIN / "skills" / rel)
            self.assertTrue("six characters" in text, rel)
            self.assertTrue("MIN_SECRET_LEN" in text or "masker's own rule" in text, rel)
        api = flat(PLUGIN / "skills/api-qa/SKILL.md")
        self.assertIn("a shorter value, such as a 4-digit PIN, is never hidden by value", api)
        self.assertIn("The value scrub matches exact strings", api)                                           # the README bullet that says it

    def test_web_qa_says_it_reads_scope_yml_as_it_stands_on_disk_and_not_a_scope_the_owner_confirmed(self):
        for rel in ("web-qa/scripts/pw_project.py", "web-qa/references/flows-and-specs.md", "web-qa/SKILL.md"):
            text = (PLUGIN / "skills" / rel).read_text(encoding="utf-8")
            self.assertNotIn("owner-confirmed", text, rel)
            self.assertNotIn("the confirmed scope", " ".join(text.split()), rel)
        module = " ".join((PLUGIN / "skills/web-qa/scripts/pw_project.py").read_text(encoding="utf-8").split())
        self.assertIn("as the file stands on disk, confirmed or not", module)
        self.assertIn("as it stands on disk, whether or not the owner confirmed it", module)
        self.assertIn("scope file references as it stands on disk", module)
        self.assertIn("After the scan `test` also refuses", module)
        self.assertIn("as the file stands on disk and whether or not the human confirmed it", flat(PLUGIN / "skills/web-qa/references/flows-and-specs.md"))
        self.assertIn("`pw_project.py` reads `scope.yml` as it stands on disk without checking it", flat(PLUGIN / "skills/web-qa/SKILL.md"))

    def test_the_references_of_the_scaleway_mac_say_one_made_before_1_0_0_must_be_created_again(self):
        for rel in ("mobile-qa/references/ios-mac.md", "deep-qa/references/leases.md"):
            text = flat(PLUGIN / "skills" / rel)
            self.assertIn("created before release 1.0.0 has no address in its key file", text, rel)
            self.assertIn("until it is created again", text, rel)
        self.assertIn("Namespace Mac has no key file", flat(PLUGIN / "skills/mobile-qa/references/ios-mac.md"))
        self.assertIn("the machine is deleted (a Scaleway Mac: its deletion is scheduled", flat(PLUGIN / "skills/deep-qa/references/leases.md"))
        self.assertIn("the lease's key file does not vouch for it", flat(PLUGIN / "skills/mobile-qa/references/ios-mac.md"))

    def test_the_codify_reference_puts_the_limit_of_the_data_rule_after_the_list_and_says_a_comment_is_read(self):
        text = (PLUGIN / "skills/deep-qa/references/codify.md").read_text(encoding="utf-8")
        refused = text.split("`plan` and `write` run one check, `codify.refusal`")[1].split("Any other kind of file (a bats file)")[0]
        items = [l for l in refused.splitlines() if l.startswith("- ")]
        self.assertEqual(len(items), 4, items)                                                                   # the list holds what refuses a file, and nothing that is written
        self.assertFalse(any("known limit" in item for item in items))
        after = [l for l in refused.splitlines() if l.startswith("**The known limit of the data rule**")]
        self.assertEqual(len(after), 1)
        self.assertGreater(refused.index(after[0]), refused.index(items[-1]))                                    # a sentence after the list
        flat_text = " ".join(text.split())
        for needle in ("any line of the file, a comment included,", "an example token in a comment stops the file too", "the assets of the plugin that runs `codify.py`", "a run made by an older plugin and codified after an update"):
            self.assertIn(needle, flat_text, needle)
