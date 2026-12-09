"""The documentation is part of the product: every skill's frontmatter is strict YAML and every command it shows exists."""
from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import unittest
from typing import Iterator, List, Optional, Tuple

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import api_cmd
import api_results
import role_matrix
import app_model
import codify
import detect
import doctor
import findings
import flows
import forwarder
import heal_check
import origins
import provision
import pw_project
import pw_results
import qa_guard
import report
import sandbox
import state
import static_import
import static_scan
import totp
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
}
RE_FENCE = re.compile(r"^[ \t]*```bash[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.S | re.M)
RE_CONSOLE = re.compile(r"^[ \t]*```console[ \t]*\n(.*?)^[ \t]*```[ \t]*$", re.S | re.M)
RE_SCRIPT = re.compile(r"\b(%s)\b" % "|".join(re.escape(name) for name in PARSERS))
RE_RUN_VARIABLE = re.compile(r"\$\{?RUN\}?")
RUN_ID = "20261203-120000-abcd"
OPERATORS = ("|", ">", ">>", "&&", "||", ";")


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


class Frontmatter(unittest.TestCase):
    """Ten of the eleven targets copy SKILL.md as written and read it with strict YAML parsers."""

    FILES = sorted(PLUGIN.glob("skills/*/SKILL.md"))

    def test_every_skill_is_known(self):
        self.assertEqual({p.parent.name for p in self.FILES}, {"deep-qa", "qa-guard", "examples", "web-qa", "api-qa", "security-qa"})
        self.assertEqual({p.name for p in PLUGIN.glob("skills/*") if p.is_dir()},
                         {"deep-qa", "qa-guard", "examples", "web-qa", "api-qa", "security-qa"})

    def test_plain_values_carry_nothing_a_strict_yaml_parser_trips_over(self):
        self.assertEqual(len(self.FILES), 6)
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


if __name__ == "__main__":
    unittest.main()
