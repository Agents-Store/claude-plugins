"""Plan 5, task 10: `cli_discover.py`, the command tree of the CLI under test.

No test starts Docker or a target: the `RUNNER` seam answers what the guard command would have run (the recorded argument lists are read), and the parsers are fed the fixtures under
`tests/fixtures/cli/`. A probe's command is built by the real `target_run.argv`, and read by the real guard reader (`tools.required_class`) and gate (`qa_guard._gate`), never by a fake judge.
The ast-grep rules are not run here (no ast-grep binary and no Docker in the default suite): their output is read from fixtures written to the documented shape, and the live match is Task 19's."""
from __future__ import annotations

import contextlib
import io
import shutil
import stat
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_discover
import cmdkit
import detect
import provision
import qa_guard
import scope_yaml
import target_run
import tools
from scope import _DRAFT_HEADER
from test_target_run import fixture_lock

RUN = "20261204-101500-abcd"
FIX = FIXTURES / "cli"
AST = FIXTURES / "astgrep" / "cli"
IMAGE_ID = "sha256:" + "ab" * 32
CLASSES = ["observe", "mutate", "active-scan"]


def fixture(name):
    return (FIX / name).read_text(encoding="utf-8")


def scope_text(binary=True, **extra):
    target = {"id": "cli-shopctl", "kind": "cli", "match": "shopctl", "env": "local", "classes": CLASSES, "run": ["shopctl"]}
    target.update({"binary": "dist/shopctl"} if binary else {"service": "shop"})
    target.update(extra)
    doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": [target]}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)


COBRA_TREE = {
    (): ("root", ["completion", "config", "help", "serve"]),
    ("config",): ("config", ["get"]),
}


class Fake:
    """The runner seam: answers by the target's own words (what follows the image in the `docker run`), remembers every call."""

    def __init__(self):
        self.calls = []
        self.by_words = {}
        self.default = (0, "", "")
        self.rm = []

    def reply(self, words, code=0, out="", err=""):
        self.by_words[tuple(words)] = (code, out, err)

    def target_calls(self):
        return [c for c in self.calls if c["words"] is not None]

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        record = {"argv": argv, "kw": kw, "words": None, "env": {}, "docker": None}
        self.calls.append(record)
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            inner = argv[argv.index("--") + 1:]
            record["docker"] = inner
            index = next(i for i, a in enumerate(inner) if a.startswith("--entrypoint="))
            record["words"] = [inner[index].split("=", 1)[1]] + inner[index + 2:]
            record["env"] = {inner[i + 1].split("=", 1)[0]: inner[i + 1].split("=", 1)[1] for i, a in enumerate(inner) if a == "-e" and "=" in inner[i + 1]}
            program_args = tuple(inner[index + 2:])
            return self.by_words.get(program_args, self.default)
        if argv[:3] == ["docker", "rm", "-f"]:
            self.rm.append(argv[3])
            return 0, "", ""
        if argv[:2] == ["docker", "ps"]:
            return 0, "abcdef123456\n", ""
        if argv[:2] == ["docker", "inspect"]:
            return 0, IMAGE_ID + "\n", ""
        return 0, "", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "dist/shopctl": "#!/bin/sh\n", "src/app.py": "print(1)\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.fake = Fake()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.fake).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        self.out, self.err = io.StringIO(), io.StringIO()

    def ctx(self, framework=None, **kw):
        launch = target_run.Launch(name="shopctl", run=("shopctl",), binary="dist/shopctl")
        return cli_discover.Ctx(self.root, RUN, self.run_dir, launch, self.lock, os.environ, None, framework, **kw)

    def main(self, *args):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli_discover.main(["--root", str(self.root), *args])

    def tree_doc(self):
        return json.loads((self.run_dir / "cli/tree.json").read_text())

    def nodes(self, doc=None):
        return {tuple(n["path"]): n for n in (doc or self.tree_doc())["nodes"]}

    def cobra(self):
        """A Cobra CLI answering `__complete` and `--help` for the root, `config`, `config get` and `serve`."""
        f = self.fake
        f.reply(["__complete", ""], out=fixture("cobra-complete.txt"))
        f.reply(["__complete", "-"], out=fixture("cobra-complete-flags.txt"))
        f.reply(["--help"], out=fixture("help-root.txt"))
        for leaf in (("completion",), ("help",), ("config", "get")):
            f.reply(["__complete", *leaf, ""], out=":4\n")
            f.reply(["__complete", *leaf, "-"], out="--help\thelp\n:4\n")
            f.reply([*leaf, "--help"], out="Usage:\n  shopctl %s\n\nFlags:\n  -h, --help   help\n" % " ".join(leaf))
        f.reply(["__complete", "config", ""], out="get\tRead a key\n:4\n")
        f.reply(["__complete", "config", "-"], out="--help\thelp\n:4\n")
        f.reply(["config", "--help"], out="Usage:\n  shopctl config [command]\n\nAvailable Commands:\n  get   Read a key\n\nFlags:\n  -h, --help   help\n")
        f.reply(["__complete", "serve", ""], out="my-dir\n:4\n")                                  # an argument value, not a command
        f.reply(["__complete", "serve", "-"], out=fixture("cobra-complete-flags.txt"))
        f.reply(["serve", "--help"], out=fixture("help-sub.txt"))


class Parsers(Base):
    def test_cobra_output_is_parsed_with_the_directive_bits(self):                      # `:4` is NoFileComp; the stderr line is ignored
        done = cli_discover.parse_cobra_complete(fixture("cobra-complete.txt"), "Completion ended with directive: ShellCompDirectiveNoFileComp\n")
        self.assertEqual(done.directive, 4)
        self.assertEqual(cli_discover.directive_names(done.directive), ["NoFileComp"])
        self.assertEqual(done.items[0], ("completion", "Generate the autocompletion script for the specified shell"))
        self.assertEqual([v for v, _d in done.items], ["completion", "config", "help", "serve"])
        again = cli_discover.parse_cobra_complete("a\tb\n:%d\n" % (1 | 2 | 8 | 16 | 32), "garbage that would not parse")
        self.assertEqual(cli_discover.directive_names(again.directive), ["Error", "NoSpace", "FilterFileExt", "FilterDirs", "KeepOrder"])
        self.assertEqual(cli_discover.parse_cobra_complete("x\n:0").directive, 0)
        self.assertEqual(cli_discover.parse_cobra_complete(":4\n").items, [])
        for bad in ("", "x\ty", "x\n:64", "x\n:abc", "x\n:4\ntrailing", "\n\n"):
            with self.assertRaises(cli_discover.ParseError, msg=bad):
                cli_discover.parse_cobra_complete(bad)
        with self.assertRaises(cli_discover.ParseError):
            cli_discover.parse_cobra_complete("v\n" * (cli_discover.MAX_ITEMS + 1) + ":4")

    def test_argcomplete_candidates_split_on_the_vertical_tab(self):
        self.assertEqual(cli_discover.parse_argcomplete("serve\x0bconfig\x0b--verbose"), ["serve", "config", "--verbose"])
        self.assertEqual(cli_discover.parse_argcomplete(fixture("argcomplete-out.txt"), "%"), ["serve", "config", "--help", "--verbose", "-v"])
        self.assertEqual(cli_discover.parse_argcomplete(""), [])
        self.assertEqual(cli_discover.parse_argcomplete("a\x0b\x0bb\n"), ["a", "b"])
        for bad in ("", "ab", "\x0b\x0b"):
            with self.assertRaises(cli_discover.ParseError, msg=repr(bad)):
                cli_discover.parse_argcomplete("x", bad)

    def test_urfave_v3_appends_the_hidden_flag(self):
        self.assertEqual(cli_discover.probe_argv("urfave-cli", ["config"]), (["config", "--generate-shell-completion"], {}))
        self.assertEqual(cli_discover.probe_argv("urfave-cli", [], last="-"), (["-", "--generate-shell-completion"], {}))
        self.assertEqual(cli_discover.probe_argv("urfave-cli", ["a", "b"], last="-")[0], ["a", "b", "-", "--generate-shell-completion"])
        items = cli_discover.parse_urfave_completion(fixture("urfave-completion.txt"))
        self.assertEqual([n for n, _d in items], ["serve", "config", "help", "h"])
        self.assertEqual(items[0], ("serve", "Run the shop server"))
        self.assertEqual(cli_discover.parse_urfave_completion("plain\nname:with desc\n"), [("plain", ""), ("name", "with desc")])

    def test_the_empty_last_word_is_passed_as_an_argument(self):
        words, env = cli_discover.probe_argv("cobra", ["config", "get"])
        self.assertEqual((words, env), (["__complete", "config", "get", ""], {}))
        self.assertEqual(words[-1], "")
        self.assertEqual(cli_discover.probe_argv("cobra", [], last="-")[0], ["__complete", "-"])
        # and through the real runner command: the empty word is the last word of the `docker run`, after the image, unchanged
        ctx = self.ctx("cobra")
        command = cli_discover.call_command(ctx, words)
        self.assertEqual(command[-4:], ["__complete", "config", "get", ""])
        self.assertEqual(command[command.index(next(a for a in command if a.startswith("--entrypoint="))) + 1:][1:], ["__complete", "config", "get", ""])

    def test_a_probe_asks_only_plain_words_for_a_framework_that_has_one(self):
        for bad in (["-x"], ["a b"], ["a;b"], ["$(x)"], [""], "serve", ["x"] * 7):
            with self.assertRaises(ValueError, msg=bad):
                cli_discover.probe_argv("cobra", bad)
        with self.assertRaises(ValueError):
            cli_discover.probe_argv("cobra", [], last="--")
        for framework in ("click", "typer", "argparse", "commander", "yargs", "textual", "nothing"):
            with self.assertRaises(ValueError, msg=framework):
                cli_discover.probe_argv(framework, [])
        with self.assertRaises(ValueError):
            cli_discover.probe_argv("clap", ["serve"])
        for framework in ("click", "typer", "argparse", "commander", "yargs"):
            self.assertEqual(detect.CLI_DISCOVERY[framework], "help-only")           # Click and typer are help-only (PF-30), as are the three others

    def test_the_argcomplete_probe_is_what_argcompletes_documents(self):
        words, env = cli_discover.probe_argv("argcomplete", ["config"], prog="shopctl")
        self.assertEqual(words, [])
        self.assertEqual(env["_ARGCOMPLETE"], "1")
        self.assertEqual(env["COMP_LINE"], "shopctl config ")
        self.assertEqual(env["COMP_POINT"], str(len("shopctl config ")))
        self.assertEqual(env["_ARGCOMPLETE_STDOUT_FILENAME"], "/scratch/argcomplete.out")
        self.assertEqual(len(env["_ARGCOMPLETE_IFS"]), 1)                              # argcomplete refuses an IFS of any other length
        self.assertEqual(cli_discover.probe_argv("argcomplete", [], last="-", prog="p")[1]["COMP_LINE"], "p -")

    def test_clap_without_the_hook_is_reported_as_not_opted_in(self):
        self.assertTrue(cli_discover.clap_opted_in(fixture("clap-registration.sh")))
        self.assertTrue(cli_discover.clap_opted_in("# a comment\n\n_clap_complete_x() {\n}\n"))
        self.assertTrue(cli_discover.clap_opted_in("complete -F _x x\n"))
        for ordinary in ("", "shopctl 1.0\n", "Usage: shopctl [OPTIONS]\n", "error: unexpected argument\n", "hello world\n"):
            self.assertFalse(cli_discover.clap_opted_in(ordinary), ordinary)
        self.assertEqual(cli_discover.probe_argv("clap", []), ([], {"COMPLETE": "bash"}))
        f = self.fake
        f.reply(["--help"], out=fixture("help-root.txt"))
        f.reply([], out="Usage: shopctl [OPTIONS] <COMMAND>\n")
        f.default = (0, "Usage:\n  shopctl leaf\n\nFlags:\n  -h, --help   help\n", "")
        tree = cli_discover.explore(self.ctx("clap"))
        root = tree.nodes[()]
        self.assertTrue([n for n in root.notes if "not_opted_in" in n], root.notes)
        self.assertNotIn("probe", root.sources)
        self.assertTrue(tree.complete)                                                   # not opting in is an answer, not a failure
        f.reply([], out=fixture("clap-registration.sh"))
        again = cli_discover.explore(self.ctx("clap"))
        self.assertFalse([n for n in again.nodes[()].notes if "not_opted_in" in n])

    def test_help_parsing_covers_the_five_section_headers_and_flag_shapes(self):
        text = ("Usage: tool [options] <input> [extra...]\n\n"
                "Commands:\n  alpha         First\n  beta|b [opts] Second\n  gamma, g      Third\n\n"
                "Available Commands:\n  delta  Fourth\n\n"
                "Subcommands:\n  epsilon  Fifth\n    wrapped description line\n\n"
                "Options:\n  -p, --port <n>       Port\n  -o PATH, --out PATH  Output\n      --[no-]color     Colour\n  -q                   Quiet\n\n"
                "Flags:\n      --level=LEVEL   Level\n  -v, --verbose   Verbose\n\n"
                "Arguments:\n  <input>   The input\n  [extra]   More\n")
        node = cli_discover.parse_help(text)
        self.assertEqual(node.usage, "tool [options] <input> [extra...]")
        self.assertEqual([c for c, _d in node.commands], ["alpha", "beta", "gamma", "delta", "epsilon"])
        self.assertEqual(dict(node.commands)["alpha"], "First")
        names = {f.names: f.value for f in node.flags}
        self.assertEqual(names[("-p", "--port")], "<n>")
        self.assertEqual(names[("-o", "--out")], "PATH")
        self.assertEqual(names[("--color", "--no-color")], None)
        self.assertEqual(names[("-q",)], None)
        self.assertEqual(names[("--level",)], "LEVEL")
        self.assertEqual(names[("-v", "--verbose")], None)
        self.assertEqual([(p.name, p.required) for p in node.positionals], [("input", True), ("extra", False)])
        self.assertFalse(node.empty)
        self.assertTrue(cli_discover.parse_help("").empty)
        self.assertTrue(cli_discover.parse_help("hello there\nthis is not help\n").empty)
        self.assertTrue(cli_discover.parse_help("\x1b[31mnope\x1b[0m").empty)
        root = cli_discover.parse_help(fixture("help-root.txt"))
        self.assertEqual([c for c, _d in root.commands], ["completion", "config", "help", "serve"])
        self.assertEqual({f.names for f in root.flags}, {("--config",), ("-h", "--help"), ("-v", "--verbose")})
        sub = cli_discover.parse_help(fixture("help-sub.txt"))
        by = {f.names: f for f in sub.flags}
        self.assertEqual(by[("-p", "--port")].value, "int")
        self.assertEqual(by[("--timeout",)].value, "SECONDS")
        self.assertEqual(by[("-help",)].names, ("-help",))
        self.assertEqual([(p.name, p.required) for p in sub.positionals], [("dir", True), ("name", False)])
        argparse_text = "usage: tool [-h]\n\npositional arguments:\n  {serve,config}\n    serve   Run it\n    config  Config\n\noptions:\n  -h, --help  show this\n"
        self.assertEqual([c for c, _d in cli_discover.parse_help(argparse_text).commands], ["serve", "config"])
        long = "Options:\n" + "".join("  --flag%d  x\n" % i for i in range(cli_discover.MAX_FLAGS + 50))
        self.assertEqual(len(cli_discover.parse_help(long).flags), cli_discover.MAX_FLAGS)

    def test_dash_h_is_never_used_alone(self):                                            # fixture where -h means host
        host = cli_discover.parse_help(fixture("help-dash-h-host.txt"))
        self.assertEqual({f.names: f.value for f in host.flags}[("-h", "--host")], "<host>")
        f = self.fake
        f.reply(["--help"], out=fixture("help-dash-h-host.txt"))
        tree = cli_discover.explore(self.ctx("click"), depth=2)
        self.assertEqual(tree.nodes[()].flags[0].names, ("-h", "--host"))
        self.assertTrue(f.target_calls())
        for call in f.target_calls():
            self.assertNotIn("-h", call["words"])
            self.assertEqual(call["words"][1:], ["--help"])                               # the one help invocation is `--help`

    def test_a_man_page_is_read_as_roff_and_a_script_is_read_as_text(self):
        man = cli_discover.parse_man(fixture("man-sample.1"))
        self.assertEqual(man.usage, "shopctl [OPTIONS] COMMAND [ARGS]")
        self.assertEqual([c for c, _d in man.commands], ["serve", "config"])               # the SEE ALSO of another tool is not a command
        flags = {f.names: f.value for f in man.flags}
        self.assertEqual(flags[("-v", "--verbose")], None)
        self.assertEqual(flags[("-p", "--port")], "PORT")
        self.assertEqual(flags[("--config",)], "FILE")
        self.assertTrue(cli_discover.parse_man(".Dd December 1, 2026\n.Nm tool\n.Sh NAME\n").empty)                  # mdoc is not read, and says so by being empty
        found = cli_discover.parse_completion(fixture("completion.bash"))
        self.assertEqual(sorted(found), [(), ("config",), ("config", "get"), ("help",), ("serve",)])
        self.assertEqual([c for c, _d in found[()].commands], ["config", "serve", "help"])
        self.assertEqual({n for f in found[("serve",)].flags for n in f.names}, {"--port", "-p", "--tls-cert"})
        self.assertEqual([c for c, _d in found[("config",)].commands], ["get"])
        clap = ('case "${cmd}" in\n    shopctl)\n        opts="-h -V --help --version add remove help"\n        ;;\n    shopctl__add)\n        opts="-f --force -h --help <PATH>"\n        ;;\nesac\n')
        parsed = cli_discover.parse_completion(clap)
        self.assertEqual(sorted(parsed), [(), ("add",), ("help",), ("remove",)])
        self.assertEqual({n for f in parsed[("add",)].flags for n in f.names}, {"-f", "--force", "-h", "--help"})
        fish = ("complete -c shopctl -n '__fish_use_subcommand' -f -a serve -d 'Run it'\n"
                "complete -c shopctl -n '__fish_seen_subcommand_from serve' -l port -s p -d 'Port'\n")
        parsed = cli_discover.parse_completion(fish, "fish")
        self.assertEqual([c for c, _d in parsed[()].commands], ["serve"])
        self.assertEqual({n for f in parsed[("serve",)].flags for n in f.names}, {"--port", "-p"})
        self.assertEqual(cli_discover.parse_completion("whatever\n", "zsh"), {})
        self.assertEqual(cli_discover.parse_completion("not a script", "bash"), {})


class Static(Base):
    def add_files(self):
        files = {"completions/shopctl.bash": fixture("completion.bash"), "man/shopctl.1": fixture("man-sample.1"), "man/shopctl-serve.1": fixture("man-sample.1").replace("SHOPCTL", "SHOPCTL-SERVE"),
                 "data/notes.1": "a data file that is not a man page\n", "completions/_shopctl": "#compdef shopctl\n", "node_modules/x/y.bash": "skipped\n",
                 "docs/cli.md": "# CLI\n\n```\nUsage: shopctl [options] <thing>\n\nOptions:\n  --docflag  from the docs\n```\n"}
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text, encoding="utf-8")
        return self.root

    def test_static_artifacts_are_read_before_anything_is_run(self):                       # a shipped completion script and a man page, zero runner calls
        project = self.add_files()
        marker = project / "completions" / "ran"
        (project / "completions" / "evil.bash").write_text("touch %s\n_x() { last_command=\"x\"; }\n" % marker)
        runner = mock.Mock(side_effect=AssertionError("a runner call"))
        spawn = mock.Mock(side_effect=AssertionError("a process"))
        with mock.patch.object(cli_discover, "RUNNER", runner), mock.patch.object(subprocess, "Popen", spawn), mock.patch.object(subprocess, "run", spawn), mock.patch.object(os, "system", spawn):
            found = cli_discover.static_artifacts(project)
            nodes, notes = cli_discover.artifact_nodes(found, "shopctl")
        runner.assert_not_called()
        self.assertFalse(marker.exists())                                                  # a script is text: nothing in it ran
        self.assertEqual(sorted((a.kind, a.path) for a in found), [("completion", "completions/_shopctl"), ("completion", "completions/evil.bash"), ("completion", "completions/shopctl.bash"),
                                                                    ("doc", "docs/cli.md"), ("man", "man/shopctl-serve.1"), ("man", "man/shopctl.1")])
        self.assertEqual([c for c, _d in nodes[()].commands][:3], ["config", "serve", "help"])
        self.assertIn(("config", "get"), nodes)
        self.assertIn(("serve",), nodes)
        self.assertEqual(nodes[("serve",)].usage, "shopctl [OPTIONS] COMMAND [ARGS]")      # shopctl-serve.1 is the command `serve`
        self.assertTrue([n for n in notes if "_shopctl" in n and "not read" in n], notes)  # a zsh script is said not to be read
        self.assertTrue(any("--docflag" in f.names for f in nodes[()].flags))

    def test_artifacts_are_bounded_clean_and_never_followed_through_links(self):
        project = self.add_files()
        os.symlink("../man/shopctl.1", project / "completions" / "link.bash")
        os.symlink(project / "man", project / "docs" / "manlink")
        (project / "completions" / "big.bash").write_text("# " + "x" * (cli_discover.MAX_ARTIFACT_BYTES + 10))
        (project / "completions" / "ansi.fish").write_text("complete -c shopctl -n '__fish_use_subcommand' -a '\x1b]0;x\x07serve'\n")
        found = {a.path: a for a in cli_discover.static_artifacts(project)}
        self.assertNotIn("completions/link.bash", found)
        self.assertFalse([p for p in found if p.startswith("docs/manlink")])
        self.assertTrue(found["completions/big.bash"].truncated)
        self.assertLessEqual(len(found["completions/big.bash"].text), cli_discover.MAX_ARTIFACT_BYTES)
        self.assertNotIn("\x1b", found["completions/ansi.fish"].text)
        self.assertEqual(found["completions/ansi.fish"].tainted, 1)                           # the line is blanked, not repaired into the command `serve`
        nodes, notes = cli_discover.artifact_nodes([found["completions/ansi.fish"]], "shopctl")
        self.assertNotIn(("serve",), nodes)
        self.assertEqual(nodes, {})
        self.assertTrue([n for n in notes if cli_discover.TAINTED_NOTE in n], notes)
        self.assertFalse([p for p in found if "node_modules" in p])                          # dependency folders are skipped

    def test_a_shipped_file_with_hidden_characters_makes_the_tree_incomplete(self):
        (self.root / "completions").mkdir()
        (self.root / "completions" / "x.fish").write_text("complete -c shopctl -n '__fish_use_subcommand' -a '\u202eserve'\n")
        self.fake.reply(["--help"], out="Usage:\n  shopctl\n")
        tree = cli_discover.explore(self.ctx(None), depth=1)
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.notes if "x.fish" in n and cli_discover.TAINTED_NOTE in n], tree.notes)
        self.assertEqual([p for p in tree.nodes if p], [])

    def test_the_tree_starts_from_the_artifacts_and_marks_what_only_they_know(self):
        self.add_files()
        self.fake.reply(["--help"], out=fixture("help-root.txt"))
        self.fake.default = (0, "Usage:\n  shopctl leaf\n", "")
        tree = cli_discover.explore(self.ctx(None), depth=1)
        root = tree.nodes[()]
        self.assertEqual(root.how, "static")                                                 # the man page said it first
        self.assertIn("help", root.sources)
        self.assertEqual(tree.nodes[("serve",)].how, "static")
        self.assertEqual(sorted(tree.nodes[("serve",)].sources), ["help", "static"])
        self.assertNotIn(("config", "get"), tree.nodes)                                      # depth 1: the children of `config` are not read
        self.assertIn(("completion",), tree.nodes)                                           # only the help lists it
        self.assertEqual(tree.nodes[("completion",)].how, "help")


class Explore(Base):
    def test_every_node_records_how_it_was_found(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"))
        paths_found = sorted(tree.nodes)
        self.assertEqual(paths_found, [(), ("completion",), ("config",), ("config", "get"), ("help",), ("serve",)])
        for rec in tree.nodes.values():
            self.assertIn(rec.how, cli_discover.HOWS, rec.path)
        self.assertEqual(tree.nodes[("serve",)].how, "probe")                              # the probe named it before the help did
        self.assertEqual(sorted(tree.nodes[("serve",)].sources), ["help", "probe"])
        self.assertEqual(tree.nodes[("config", "get")].how, "probe")
        self.assertEqual({n for f in tree.nodes[("serve",)].flags for n in f.names} >= {"-p", "--port", "--tls-cert", "--timeout"}, True)
        self.assertEqual(tree.nodes[()].how, "probe")                                       # the root: flags from the probe, then the help
        self.assertTrue(tree.complete, [(r.path, r.notes) for r in tree.nodes.values() if r.notes])
        # without a framework nothing is probed: every command is a `help` node
        self.fake.calls.clear()
        plain = cli_discover.explore(self.ctx(None))
        self.assertEqual({r.how for r in plain.nodes.values()}, {"help"})
        self.assertFalse([c for c in self.fake.target_calls() if c["words"][1:2] == ["__complete"]])

    def test_probed_values_are_not_commands_and_a_hidden_command_is_marked(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertNotIn(("serve", "my-dir"), tree.nodes)                                  # `serve --help` lists no commands: `my-dir` is a value
        self.assertTrue([n for n in tree.nodes[("serve",)].notes if "not commands" in n])
        self.fake.reply(["__complete", ""], out="completion\t.\nconfig\t.\nhelp\t.\nserve\t.\nsecret\tnot in the help\n:4\n")
        self.fake.reply(["secret", "--help"], out="Usage:\n  shopctl secret\n")
        self.fake.reply(["__complete", "secret", ""], out=":4\n")
        self.fake.reply(["__complete", "secret", "-"], out=":4\n")
        again = cli_discover.explore(self.ctx("cobra"))
        self.assertTrue(again.nodes[("secret",)].hidden)
        self.assertEqual(again.nodes[("secret",)].how, "probe")
        self.assertFalse(again.nodes[("serve",)].hidden)

    def test_depth_nodes_time_and_output_caps(self):
        f = self.fake
        f.default = (0, "Usage:\n  x\n\nCommands:\n  deeper  One more\n", "")
        tree = cli_discover.explore(self.ctx(None))                                         # a CLI whose every command lists a child: depth stops at 6
        self.assertEqual(max(len(p) for p in tree.nodes), cli_discover.MAX_DEPTH)
        self.assertFalse(tree.complete)
        self.assertTrue([n for r in tree.nodes.values() for n in r.notes if "depth limit" in n])
        self.assertEqual(len(tree.nodes), cli_discover.MAX_DEPTH + 1)
        shallow = cli_discover.explore(self.ctx(None), depth=2)
        self.assertEqual(max(len(p) for p in shallow.nodes), 2)
        many = "Usage:\n  x\n\nCommands:\n" + "".join("  c%03d  d\n" % i for i in range(cli_discover.MAX_NODES + 40))
        f2 = Fake()
        f2.reply(["--help"], out=many)
        f2.default = (0, "Usage:\n  leaf\n", "")
        with mock.patch.object(cli_discover, "RUNNER", f2):
            capped = cli_discover.explore(self.ctx(None))
        self.assertEqual(len(capped.nodes), cli_discover.MAX_NODES)
        self.assertFalse(capped.complete)
        self.assertTrue([n for n in capped.notes if "node limit" in n])
        f3 = Fake()
        f3.default = (0, "Usage:\n  x\n\nCommands:\n  a  b\n", "")
        with mock.patch.object(cli_discover, "RUNNER", f3):
            timed = cli_discover.explore(self.ctx(None), deadline=-1.0)
        self.assertFalse(timed.complete)
        self.assertEqual(len(f3.target_calls()), 0)                                         # the clock was already out: nothing was called
        self.assertTrue([n for n in timed.notes if "time limit" in n])
        big = Fake()
        big.default = (0, "Usage:\n  " + "x" * (cli_discover.CALL_BYTES + 5) + "\n", "")
        with mock.patch.object(cli_discover, "RUNNER", big):
            huge = cli_discover.explore(self.ctx(None))
        self.assertFalse(huge.complete)
        self.assertTrue([n for n in huge.nodes[()].notes if "more than" in n], huge.nodes[()].notes)
        self.assertEqual(cli_discover.CALL_SECONDS, 10.0)
        self.assertEqual(cli_discover.CALL_BYTES, 256 * 1024)

    def test_the_default_runner_stops_a_process_that_talks_too_long_or_for_too_long(self):
        code, out, err = cli_discover.bounded_runner([sys.executable, "-c", "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()"], timeout=20.0, limit=1000)
        self.assertLessEqual(len(out), 1001)
        self.assertGreater(len(out), 1000)
        started = time.monotonic()
        code, out, err = cli_discover.bounded_runner([sys.executable, "-c", "import time\ntime.sleep(60)"], timeout=0.5)
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(cli_discover.bounded_runner([sys.executable, "-c", "print('ok')"], timeout=20.0)[:2], (0, "ok\n"))
        self.assertEqual(cli_discover.bounded_runner(["/nonexistent/program"], timeout=5.0)[0], 127)

    def test_a_probe_that_hangs_is_a_node_note_not_a_crash(self):                         # 124
        self.cobra()
        self.fake.reply(["__complete", "serve", ""], code=124, err="timed out")
        tree = cli_discover.explore(self.ctx("cobra"))
        serve = tree.nodes[("serve",)]
        self.assertTrue([n for n in serve.notes if "probe cobra" in n and "no answer within 10 seconds" in n], serve.notes)
        self.assertFalse(tree.complete)
        self.assertIn("help", serve.sources)                                                # the help still answered
        self.assertGreater(len(serve.flags), 0)

    def test_an_answer_that_cannot_be_parsed_is_incomplete_never_an_empty_cli(self):
        f = self.fake
        f.reply(["--help"], out="\x1b[1mThis is not a help text\x1b[0m\n")
        tree = cli_discover.explore(self.ctx(None))
        self.assertFalse(tree.complete)
        self.assertTrue(tree.notes and "not an empty CLI" in tree.notes[-1])
        self.assertTrue([n for n in tree.nodes[()].notes if "not a help text" in n])
        self.cobra()
        f.reply(["__complete", ""], out="this is not cobra output\n")
        broken = cli_discover.explore(self.ctx("cobra"))
        self.assertFalse(broken.complete)
        self.assertTrue([n for n in broken.nodes[()].notes if "not in the protocol's shape" in n])
        self.assertIn(("serve",), broken.nodes)                                              # the help still gave the commands

    def test_three_refusals_in_a_row_stop_the_run(self):
        f = self.fake
        f.default = (125, "", json.dumps({"verdict": "deny", "reason": "out-of-scope"}) + "\n")
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertFalse(tree.complete)
        self.assertLessEqual(len(f.target_calls()), 4)
        self.assertTrue([n for n in tree.nodes[()].notes if "the guard refused it (out-of-scope)" in n], tree.nodes[()].notes)
        self.assertTrue(tree.notes and "not an empty CLI" in tree.notes[-1])

    def test_the_run_stops_after_three_refusals_in_a_row_and_says_what_it_did_not_try(self):
        f = self.fake
        refused = (125, "", json.dumps({"verdict": "deny", "reason": "rate-limited"}) + "\n")
        f.default = refused
        f.reply(["__complete", ""], out=fixture("cobra-complete.txt"))                      # the root answers its probes, then everything is refused
        f.reply(["__complete", "-"], out=fixture("cobra-complete-flags.txt"))
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertLessEqual(len(f.target_calls()), 6)                                        # root: 2 probes and the help; one child; no more
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.notes if "the rest was not tried" in n], tree.notes)
        self.assertEqual(sorted(p for p in tree.nodes if p), [("completion",), ("config",), ("help",), ("serve",)])      # the names the probe gave stay in the tree, marked unread
        self.assertTrue([n for n in tree.nodes[("serve",)].notes if "not read" in n or "probe cobra" in n])

    def test_no_probe_means_no_completion_call(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"), probe=False)
        self.assertFalse([c for c in self.fake.target_calls() if "__complete" in c["words"]])
        self.assertEqual({r.how for r in tree.nodes.values()}, {"help"})
        self.fake.calls.clear()
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra", "--no-probe"), 0, self.err.getvalue())
        self.assertFalse([c for c in self.fake.target_calls() if "__complete" in c["words"]])
        self.assertTrue(self.fake.target_calls())

    def test_no_probe_runs_outside_the_runner(self):                                     # Review Focus 3: RUNNER seam records argv; each starts `docker run` with `--network none`
        self.cobra()
        cli_discover.explore(self.ctx("cobra"))
        calls = self.fake.calls
        self.assertGreater(len(self.fake.target_calls()), 10)
        for call in calls:
            argv = call["argv"]
            if call["words"] is None:
                self.assertEqual(argv[:3], ["docker", "rm", "-f"], argv)                    # the only other thing the seam sees: the removal of its own container
                self.assertEqual(argv[3], "qa-%s-cli" % RUN)
                continue
            inner = call["docker"]
            self.assertEqual(inner[:3], ["docker", "run", "--rm"])
            self.assertEqual(inner[inner.index("--network") + 1], "none")
            self.assertIn("--read-only", inner)
            self.assertEqual(inner[inner.index("--cap-drop") + 1], "ALL")
            self.assertEqual(inner[inner.index("--security-opt") + 1], "no-new-privileges")
            self.assertEqual(argv[argv.index("--target") + 1], "cli:shopctl")
            self.assertEqual(argv[argv.index("--class") + 1], "observe")
            self.assertEqual(argv[argv.index("--surface") + 1], "cli")
            self.assertNotEqual(inner[inner.index("--user") + 1].split(":")[0], "0")
            self.assertEqual(call["kw"]["timeout"], cli_discover.CALL_SECONDS + cli_discover.GUARD_SLACK)
            self.assertEqual(argv[argv.index("--timeout") + 1], str(int(cli_discover.CALL_SECONDS)))
        self.assertEqual(set(self.fake.rm), {"qa-%s-cli" % RUN})

    def test_hostile_help_is_cleaned_and_masked_and_a_hostile_name_is_no_path_part(self):
        secret = "pass" + "word=" + "hunter2" + "hunter2"
        hostile = ("Usage:\n  shopctl [command]\n\nAvailable Commands:\n  serve    Run it %s\n  evil\x1b]52;c;QUJD\x07x   Hostile with a clipboard write\n"
                   "  $(touch-x)  substitution\n  --flaglike  starts with a dash\n  %s  too long\n  ok\u202eed  bidi\n\n"
                   "Flags:\n  -h, --help   help \x1b[31mred\x1b[0m\n") % (secret, "a" * 80)
        self.fake.reply(["--help"], out=hostile)
        self.fake.default = (0, "Usage:\n  leaf\n", "")
        ctx = self.ctx(None)
        tree = cli_discover.explore(ctx)
        names = sorted(p[0] for p in tree.nodes if p)
        self.assertIn("serve", names)
        self.assertNotIn("$(touch-x)", names)
        self.assertNotIn("--flaglike", names)
        self.assertFalse([n for n in names if len(n) > cli_discover.MAX_NAME])
        for path in tree.nodes:
            for word in path:
                self.assertRegex(word, cli_discover.WORD_RE.pattern)
        self.assertTrue([n for n in tree.nodes[()].notes if "not plain words" in n])
        for call in self.fake.target_calls():
            for word in call["words"][1:]:
                self.assertNotRegex(word, r"[\x00-\x1f\x1b$()]")
        document = cli_discover.tree_document(ctx, tree, 1.0)
        text = json.dumps(document)
        self.assertNotIn("hunter2hunter2", text)                                             # masked on the parsed form
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertNotIn("QUJD", text)
        raw = (self.run_dir / "cli/quarantine/1.raw")
        self.assertTrue(raw.exists())
        self.assertEqual(oct(raw.stat().st_mode & 0o777), "0o600")                           # raw bytes are kept only in a private file
        self.assertIn("hunter2hunter2", raw.read_text())
        self.assertGreater(ctx.stats.get("osc52_write", 0) + ctx.stats.get("other_escape", 0) + ctx.stats.get("hidden_format", 0), 0)       # what was removed is counted


class RealRunnerAndGuard(Base):
    def test_a_probe_the_code_builds_passes_the_real_reader_and_the_real_gate_at_observe(self):
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        ctx = self.ctx("cobra")
        for words, env in (cli_discover.probe_argv("cobra", ["serve"]), cli_discover.probe_argv("cobra", [], last="-"), (["--help"], {}), (["serve", "--help"], {}),
                           cli_discover.probe_argv("urfave-cli", ["serve"]), cli_discover.probe_argv("clap", []),
                           cli_discover.probe_argv("argcomplete", ["serve"], last="-")):
            command = cli_discover.call_command(ctx, words, env)
            guard = cli_discover.guard_command(ctx, command)
            self.assertEqual(guard[guard.index("--class") + 1], "observe")
            self.assertEqual(guard[guard.index("--target") + 1], "cli:shopctl")
            inner = guard[guard.index("--") + 1:]
            self.assertEqual(inner, command)
            self.assertIn(tools.required_class(inner), (None, "observe"), words)
            self.assertIsNone(qa_guard._gate(judge, inner, "cli:shopctl", "observe")[0], words)         # the real gate lets what the probe would run through
        scanner = cli_discover.call_command(ctx, ["nmap", "--help"])                          # a command the CLI named after a scanner is refused by the real gate, and the tree says so
        refusal = qa_guard._gate(judge, scanner, "cli:shopctl", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))

    def test_every_probe_environment_is_accepted_or_refused_exactly_as_the_runner_does(self):
        ctx = self.ctx("argcomplete")
        cases = [cli_discover.probe_argv(f, [], prog="shopctl") for f in ("cobra", "argcomplete", "urfave-cli", "clap")]
        cases += [cli_discover.probe_argv("argcomplete", ["serve"], last="-", prog="shopctl")]
        cases += [({}, {"lower": "x"}), ({}, {"HOME": "/x"}), ({}, {"MY_TOKEN": "x"}), ({}, {"X": "a b"}), ({}, {"X": "a b "}), ({}, {"X": "a\tb"}), ({}, {"X": "a;b"}), ({}, {"X": "ok/v1:2"})]
        for words, env in cases:
            problems = cli_discover.env_problems(env)
            try:
                target_run.argv(ctx.launch, words, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), env=env)
                accepted = True
            except ValueError:
                accepted = False
            self.assertEqual(accepted, not problems, (env, problems))
        _words, argcomplete_env = cli_discover.probe_argv("argcomplete", ["serve"], prog="shopctl")
        self.assertEqual(argcomplete_env["COMP_LINE"], "shopctl serve ")                           # plain spaces, one of them trailing, are a value the runner passes
        self.assertEqual(cli_discover.env_problems(argcomplete_env), [])
        for name in ("_ARGCOMPLETE", "_ARGCOMPLETE_STDOUT_FILENAME", "COMP_POINT", "_ARGCOMPLETE_IFS", "COMPLETE"):
            self.assertEqual(cli_discover.env_problems({name: argcomplete_env.get(name, "bash")}), [], name)
        for value in ("a\tb", "a\nb", "a\u00a0b", "a;b", "a $(x)"):
            self.assertTrue(cli_discover.env_problems({"COMP_LINE": value}), value)
        self.assertIn("plain spaces", cli_discover.env_problems({"COMP_LINE": "a\tb"})[0])                  # the message says what the runner takes now

    def test_a_scratch_folder_is_the_only_writable_mount_and_it_is_emptied(self):
        ctx = self.ctx("cobra")
        command = cli_discover.call_command(ctx, ["--help"])
        mounts = [command[i + 1] for i, a in enumerate(command) if a == "-v"]
        self.assertEqual(sorted(m.rsplit(":", 1)[1] for m in mounts if m.endswith(":rw")), ["rw"])
        rw = [m for m in mounts if m.endswith(":rw")][0]
        self.assertEqual(rw, "%s:/scratch:rw" % ctx.scratch)
        self.assertEqual(ctx.scratch, self.run_dir / "cli" / "scratch")
        (ctx.scratch / "left").write_text("x")
        (ctx.scratch / "dir").mkdir()
        (ctx.scratch / "dir" / "inner").write_text("y")
        os.symlink("../tree.json", ctx.scratch / "link")
        cli_discover._clear_scratch(ctx.scratch)
        self.assertEqual(list(ctx.scratch.iterdir()), [])

    def test_what_a_target_leaves_in_scratch_is_gone_after_the_call_and_argcompletes_file_is_read_first(self):
        ctx = self.ctx("argcomplete")
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)

        def target(argv, **kw):
            if argv[:2] == ["docker", "rm"]:
                return 0, "", ""
            (ctx.scratch / "argcomplete.out").write_text("serve%config%--verbose")
            (ctx.scratch / "junk").write_text("x")
            os.symlink("../tree.json", ctx.scratch / "link")
            return 0, "", ""

        with mock.patch.object(cli_discover, "RUNNER", target):
            plain = cli_discover.call(ctx, ["--help"])
            self.assertEqual(sorted(p.name for p in ctx.scratch.iterdir()), [])
            self.assertIsNone(plain.file)
            # the argcomplete probe: the runner takes the spaces of COMP_LINE, the target's output file is read after the container is gone and before the folder is emptied
            words, env = cli_discover.probe_argv("argcomplete", [], prog="shopctl")
            reply = cli_discover.call(ctx, words, env)
        self.assertEqual(reply.status, "ok")
        self.assertEqual(reply.file, "serve%config%--verbose")
        self.assertEqual(cli_discover._read_probe(ctx, "argcomplete", reply), [("serve", ""), ("config", ""), ("--verbose", "")])
        self.assertEqual(list(ctx.scratch.iterdir()), [])
        with self.assertRaises(cli_discover.ParseError):
            cli_discover._read_probe(ctx, "argcomplete", cli_discover.Reply("ok"))                # no file is not an empty candidate list


class GateFake(Fake):
    """The runner seam with the real guard gate in front of it: a guard command that the real `qa_guard._gate` refuses answers 125 and the refusal, as the guard would."""

    def __init__(self, judge):
        super().__init__()
        self.judge = judge

    def __call__(self, argv, **kw):
        answer = super().__call__(argv, **kw)
        argv = [str(a) for a in argv]
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            refusal = qa_guard._gate(self.judge, argv[argv.index("--") + 1:], "cli:shopctl", "observe")[0]
            if refusal is not None:
                return 125, "", json.dumps(refusal) + "\n"
        return answer


class QuarantineNames(Base):
    def test_two_discoveries_keep_both_raw_files_because_the_number_is_reserved_not_counted(self):          # fix round 2: `ctx.calls` restarts at 1 in every process
        answers = iter([(0, "first output\n", ""), (0, "second output\n", ""), (0, "third output\n", "")])
        self.fake.default = None
        original = self.fake.__call__

        def reply(argv, **kw):
            result = original(argv, **kw)
            if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
                return next(answers)
            return result
        with mock.patch.object(cli_discover, "RUNNER", reply):
            for _process in range(3):                                                                    # three invocations: each has a fresh context, so a counter of its own at 1
                ctx = self.ctx("cobra")
                ctx.cli_dir.mkdir(parents=True, exist_ok=True)
                self.assertEqual(cli_discover.call(ctx, ["--help"]).status, "ok")
        folder = self.run_dir / "cli/quarantine"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["1.raw", "2.raw", "3.raw"])
        for number, word in ((1, "first"), (2, "second"), (3, "third")):
            self.assertIn(word + " output", (folder / ("%d.raw" % number)).read_text())
            self.assertEqual(stat.S_IMODE((folder / ("%d.raw" % number)).stat().st_mode), 0o600)


class Scratch(Base):
    """Fix round 1: the scratch folder is emptied by the host only after the container is gone, completely, and without ever opening an entry by path."""

    def setUp(self):
        super().setUp()
        self.ctx_ = self.ctx("cobra")
        self.scratch = self.ctx_.scratch
        self.scratch.mkdir(parents=True)
        self.victim = self.root / "victim"
        self.victim.mkdir()
        (self.victim / "keep").write_text("the host's file")
        (self.victim / "sub").mkdir()
        (self.victim / "sub" / "deep").write_text("the host's file")

    def victim_intact(self):
        self.assertEqual(sorted(p.name for p in self.victim.iterdir()), ["keep", "sub"])
        self.assertEqual((self.victim / "sub" / "deep").read_text(), "the host's file")

    def plant_folder(self):
        (self.scratch / "d").mkdir()
        (self.scratch / "d" / "inner").write_text("x")

    def test_a_folder_swapped_for_a_link_after_the_listing_is_unlinked_and_never_followed(self):
        self.plant_folder()
        real = os.listdir

        def swapping(arg=None):
            names = real(arg) if arg is not None else real()
            if isinstance(arg, int) and "d" in names and not os.path.islink(str(self.scratch / "d")):
                os.rename(str(self.scratch / "d"), str(self.scratch / "d.moved"))
                os.symlink(str(self.victim), str(self.scratch / "d"))
            return names

        with mock.patch.object(os, "listdir", swapping):
            self.assertIsNone(cli_discover._clear_scratch(self.scratch))
        self.victim_intact()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_folder_swapped_for_a_link_between_the_check_and_the_open_is_unlinked_too(self):
        self.plant_folder()
        real = os.stat

        def swapping(path, *a, **kw):
            found = real(path, *a, **kw)
            if path == "d" and kw.get("dir_fd") is not None and not os.path.islink(str(self.scratch / "d")):
                os.rename(str(self.scratch / "d"), str(self.scratch / "d.moved"))
                os.symlink(str(self.victim), str(self.scratch / "d"))
            return found

        with mock.patch.object(os, "stat", swapping):
            self.assertIsNone(cli_discover._clear_scratch(self.scratch))
        self.victim_intact()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_nested_folders_many_entries_and_links_are_all_removed(self):
        deep = self.scratch
        for level in range(12):
            deep = deep / ("n%d" % level)
            deep.mkdir()
            (deep / "f").write_text("x")
        for i in range(700):                                                                # more than the 200 entries the first version left behind
            (self.scratch / ("e%03d" % i)).write_text("x")
        (self.scratch / "wide").mkdir()
        for i in range(300):
            (self.scratch / "wide" / ("w%03d" % i)).write_text("x")
        os.symlink(str(self.victim), str(self.scratch / "to-victim"))
        os.symlink("nowhere", str(self.scratch / "dangling"))
        self.assertIsNone(cli_discover._clear_scratch(self.scratch))
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.victim_intact()
        self.assertIsNone(cli_discover._clear_scratch(self.root / "no-such-folder"))          # nothing there, nothing to clear

    def test_too_deep_too_slow_and_unremovable_are_failures_that_say_so(self):
        deep = self.scratch
        for level in range(cli_discover.MAX_CLEAR_DEPTH + 3):
            deep = deep / "n"
            deep.mkdir()
        self.assertIn("nested", cli_discover._clear_scratch(self.scratch))
        shutil.rmtree(str(self.scratch / "n"))
        (self.scratch / "f").write_text("x")
        with mock.patch.object(cli_discover, "CLEAR_SECONDS", -1.0):
            self.assertIn("took more than", cli_discover._clear_scratch(self.scratch))
        with mock.patch.object(os, "unlink", side_effect=PermissionError(1, "denied")):
            self.assertIn("was not emptied", cli_discover._clear_scratch(self.scratch))
        self.assertTrue((self.scratch / "f").exists())
        link = self.root / "scratch-link"
        os.symlink(str(self.scratch), str(link))
        self.assertIn("cannot be opened", cli_discover._clear_scratch(link))                  # the folder itself is never a link that is followed

    def runner(self, rm=(0, "", ""), on_target=None):
        seen = {"rm_found": None, "order": []}

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if argv[:3] == ["docker", "rm", "-f"]:
                seen["order"].append("rm")
                seen["rm_found"] = sorted(p.name for p in self.scratch.iterdir())
                return rm
            seen["order"].append("target")
            if on_target is not None:
                on_target()
            return 0, "Usage:\n  shopctl\n", ""

        return run, seen

    def test_the_container_is_removed_before_the_host_touches_the_folder(self):
        run, seen = self.runner(on_target=lambda: (self.scratch / "left").write_text("x"))
        with mock.patch.object(cli_discover, "RUNNER", run):
            reply = cli_discover.call(self.ctx_, ["--help"])
        self.assertEqual(seen["order"], ["target", "rm"])
        self.assertEqual(seen["rm_found"], ["left"])                                           # the folder still held what the target wrote when the container was removed
        self.assertEqual((reply.status, list(self.scratch.iterdir())), ("ok", []))

    def test_a_container_that_cannot_be_removed_leaves_the_folder_alone_and_the_call_not_cleaned(self):
        run, seen = self.runner(rm=(1, "", "Error response from daemon: cannot kill"), on_target=lambda: (self.scratch / "left").write_text("x"))
        with mock.patch.object(cli_discover, "RUNNER", run):
            reply = cli_discover.call(self.ctx_, ["--help"])
        self.assertEqual(reply.status, "not_cleaned")
        self.assertIn("container could not be removed", reply.why)
        self.assertEqual([p.name for p in self.scratch.iterdir()], ["left"])                    # a running container could still write: the host did not touch it
        again, _seen = self.runner(rm=(1, "", "Error: No such container: qa-x"))
        with mock.patch.object(cli_discover, "RUNNER", again):                                   # "no such container" is a container that is gone; the leftover is cleared before this call
            reply = cli_discover.call(self.ctx_, ["--help"])
        self.assertEqual(reply.status, "ok")
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_container_that_was_never_confirmed_gone_blocks_the_next_call_until_it_is(self):
        started = []
        rm = [(1, "", "Error response from daemon: cannot kill"), (1, "", "Error response from daemon: still cannot kill"), (0, "", "")]
        removals = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if argv[:3] == ["docker", "rm", "-f"]:
                removals.append(argv[3])
                return rm[min(len(removals) - 1, len(rm) - 1)]
            started.append(argv)
            (self.scratch / "left").write_text("x")
            return 0, "Usage:\n  shopctl\n", ""

        with mock.patch.object(cli_discover, "RUNNER", run):
            first = cli_discover.call(self.ctx_, ["--help"])                                      # rm 1 fails: the container may run
            self.assertEqual((first.status, len(started), self.ctx_.container_unconfirmed), ("not_cleaned", 1, True))
            second = cli_discover.call(self.ctx_, ["--help"])                                     # rm 2 fails again: nothing is cleared, no new container is started
            self.assertEqual(second.status, "not_cleaned")
            self.assertIn("still not confirmed gone", second.why)
            self.assertEqual(len(started), 1)
            self.assertEqual([p.name for p in self.scratch.iterdir()], ["left"])
            third = cli_discover.call(self.ctx_, ["--help"])                                      # rm 3 works: the folder is cleared and the call runs
            self.assertEqual((third.status, len(started), self.ctx_.container_unconfirmed), ("ok", 2, False))
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(len(removals), 4)                                                        # one per unconfirmed pre-call check, one after each started call
        self.assertEqual(set(removals), {"qa-%s-cli" % RUN})

    def test_an_unconfirmed_container_makes_the_discovery_incomplete_and_stops_it_after_three(self):
        calls = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if argv[:3] == ["docker", "rm", "-f"]:
                return 1, "", "Error response from daemon: stuck"
            calls.append(argv)
            return 0, fixture("help-root.txt"), ""

        with mock.patch.object(cli_discover, "RUNNER", run):
            tree = cli_discover.explore(self.ctx_, probe=False)
        self.assertEqual(len(calls), 1)                                                           # the first call ran; no other container was started over it
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.nodes[()].notes if "container could not be removed" in n], tree.nodes[()].notes)

    def test_a_file_planted_for_an_earlier_call_is_not_read_by_the_next(self):
        (self.scratch / "argcomplete.out").write_text("planted%candidate")
        run, _seen = self.runner()
        words, env = cli_discover.probe_argv("argcomplete", [], prog="shopctl")
        with mock.patch.object(cli_discover, "RUNNER", run):
            reply = cli_discover.call(self.ctx_, words, env)
        self.assertEqual(reply.status, "ok")
        self.assertIsNone(reply.file)                                                             # cleared before the call: only this call's own file can be read
        self.assertEqual(list(self.scratch.iterdir()), [])
        with self.assertRaises(cli_discover.ParseError):
            cli_discover._read_probe(self.ctx_, "argcomplete", reply)

    def test_a_clear_that_fails_makes_the_call_not_cleaned_and_the_discovery_incomplete(self):
        calls = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if argv[:2] == ["docker", "rm"]:
                return 0, "", ""
            calls.append(argv)
            (self.scratch / "dir").mkdir(exist_ok=True)
            return 0, fixture("help-root.txt"), ""

        with mock.patch.object(cli_discover, "RUNNER", run), mock.patch.object(os, "rmdir", side_effect=PermissionError(1, "denied")):
            tree = cli_discover.explore(self.ctx_, depth=1, probe=False)
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.nodes[()].notes if "was not emptied" in n], tree.nodes[()].notes)
        self.assertEqual(len(calls), 1)                                                           # the next call did not start over a folder that was not empty


class GiveUp(Base):
    """Fix round 1: only a refusal of the engine, the start or the scope counts toward giving up; a command named like a scanner is skipped and the others are read."""

    def judge(self):
        return qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)

    def test_commands_named_like_scanners_are_skipped_one_by_one_and_the_rest_is_read(self):
        fake = GateFake(self.judge())
        names = ["adb", "nikto", "nmap", "sqlmap", "tmux", "zzy", "zzz"]
        fake.reply(["--help"], out="Usage:\n  shopctl\n\nCommands:\n" + "".join("  %s  A command\n" % n for n in names))
        fake.default = (0, "Usage:\n  shopctl leaf\n\nFlags:\n  -x   a flag\n", "")
        with mock.patch.object(cli_discover, "RUNNER", fake):
            tree = cli_discover.explore(self.ctx(None))
        for scanner in ("adb", "nikto", "nmap", "sqlmap", "tmux"):
            notes = tree.nodes[(scanner,)].notes
            self.assertTrue([n for n in notes if "class-too-low" in n], (scanner, notes))
        for read in ("zzy", "zzz"):
            self.assertEqual(tree.nodes[(read,)].usage, "shopctl leaf")                          # still read after five refusals in a row
            self.assertEqual(tree.nodes[(read,)].notes, [])
        self.assertFalse([n for n in tree.notes if "could not be run" in n], tree.notes)
        self.assertFalse(tree.complete)                                                          # a skipped command is a gap, said as one

    def test_refusals_of_the_engine_or_the_scope_still_stop_the_run(self):
        for refusal in ((125, "", json.dumps({"verdict": "deny", "reason": "out-of-scope"}) + "\n"), (125, "", "docker: Error response from daemon: no such image\n"), (123, "", "")):
            fake = Fake()
            fake.reply(["--help"], out="Usage:\n  shopctl\n\nCommands:\n" + "".join("  c%d  d\n" % i for i in range(8)))
            fake.default = refusal
            with mock.patch.object(cli_discover, "RUNNER", fake):
                tree = cli_discover.explore(self.ctx(None))
            self.assertTrue([n for n in tree.notes if "the rest was not tried" in n], (refusal, tree.notes))
            self.assertLess(len(fake.target_calls()), 7, refusal)
        self.assertEqual(cli_discover.PER_COMMAND_REASONS, {"class-too-low", "argv-out-of-scope"})


class Names(Base):
    """Fix round 1: a name that is dropped makes the tree incomplete; a name that `clean` would repair is dropped, not run in its repaired form."""

    def test_names_that_are_not_plain_words_make_the_tree_incomplete_and_are_counted(self):
        self.fake.reply(["--help"], out="Usage:\n  shopctl\n\nCommands:\n  serve  Run\n  c++  Compiler\n  foo@bar  Mail\n  caf\u00e9  Coffee\n")
        self.fake.default = (0, "Usage:\n  leaf\n", "")
        tree = cli_discover.explore(self.ctx(None))
        self.assertEqual(sorted(p for p in tree.nodes if p), [("serve",)])
        self.assertFalse(tree.complete)
        notes = [n for n in tree.nodes[()].notes if "3 name(s)" in n]
        self.assertTrue(notes and "commands may be missing" in notes[0], tree.nodes[()].notes)
        self.fake.reply(["__complete", ""], out="serve\tRun\nc++\tx\n:4\n")
        self.fake.reply(["__complete", "-"], out=":4\n")
        probed = cli_discover.explore(self.ctx("cobra"))
        self.assertFalse(probed.complete)
        self.assertTrue([n for n in probed.nodes[()].notes if "not plain words" in n])

    def test_a_name_on_a_line_with_hidden_characters_is_dropped_never_repaired(self):
        rlo = chr(0x202e)
        hostile = "Usage:\n  shopctl\n\nCommands:\n  serve  Run\n  %sevil  Looks like evil\n  zero\u200bwidth  Zero width\n  \x1b[31mcolour\x1b[0m  Colour only\n" % rlo
        self.fake.reply(["--help"], out=hostile)
        self.fake.default = (0, "Usage:\n  leaf\n", "")
        tree = cli_discover.explore(self.ctx(None))
        self.assertEqual(sorted(p[0] for p in tree.nodes if p), ["colour", "serve"])               # a colour sequence is nothing; the other two lines are not read
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.nodes[()].notes if cli_discover.TAINTED_NOTE in n and "2 line(s)" in n], tree.nodes[()].notes)
        for call in self.fake.target_calls():
            self.assertNotIn("evil", call["words"])
            self.assertNotIn("zerowidth", call["words"])
        text, counts = cli_discover.clean(("a\n%sb\nc\n" % rlo).encode("utf-8"))
        self.assertEqual((text, counts["tainted_lines"]), ("a\n\nc\n", 1))
        text, counts = cli_discover.clean("plain \x1b[1mbold\x1b[0m text\n")
        self.assertEqual(text, "plain bold text\n")
        self.assertNotIn("tainted_lines", counts)


class StderrHelp(Base):
    """Fix round 2: a help that a CLI prints on stderr is judged by what was removed from stderr."""

    def help_text(self):
        return "Usage:\n  shopctl\n\nCommands:\n  serve  Run\n  %sevil  Looks like evil\n" % chr(0x202e)

    def test_a_tainted_name_in_a_help_on_stderr_makes_the_tree_incomplete_like_one_on_stdout(self):
        for stream in ("out", "err"):
            fake = Fake()
            fake.default = (0, "Usage:\n  leaf\n", "")
            fake.reply(["--help"], **{stream: self.help_text()}, code=2 if stream == "err" else 0)
            with mock.patch.object(cli_discover, "RUNNER", fake):
                tree = cli_discover.explore(self.ctx(None), depth=1)
            self.assertEqual(sorted(p for p in tree.nodes if p), [("serve",)], stream)
            self.assertFalse(tree.complete, stream)
            self.assertTrue([n for n in tree.nodes[()].notes if cli_discover.TAINTED_NOTE in n and "1 line(s)" in n], (stream, tree.nodes[()].notes))

    def test_noise_on_the_stream_that_was_not_read_does_not_make_a_clean_help_incomplete(self):
        fake = Fake()
        fake.default = (0, "Usage:\n  leaf\n", "")
        fake.reply(["--help"], out="Usage:\n  shopctl\n\nCommands:\n  serve  Run\n", err="warning: %s odd\n" % chr(0x202e))
        with mock.patch.object(cli_discover, "RUNNER", fake):
            tree = cli_discover.explore(self.ctx(None), depth=1)
        self.assertTrue(tree.complete, tree.nodes[()].notes)


class Mutants(Base):
    """Fix round 1: tests for four mutants that survived the first round."""

    def test_the_state_folder_of_the_project_is_never_read_as_a_shipped_artefact(self):
        leak = self.root / ".deep-qa/runs" / RUN / "mobile"
        leak.mkdir(parents=True)
        (leak / "leak.bash").write_text("# a file of a run\n_x() { last_command=\"x\"; commands+=(\"secret\"); }\n")
        (self.root / ".deep-qa" / "runs" / RUN / "cli" / "page.1").write_text(".TH X 1\n.SH COMMANDS\n.TP\n.B hidden\n")
        (self.root / "completions").mkdir()
        (self.root / "completions" / "ok.bash").write_text(fixture("completion.bash"))
        found = [a.path for a in cli_discover.static_artifacts(self.root)]
        self.assertEqual(found, ["completions/ok.bash"])

    def test_a_cobra_error_directive_reads_as_an_incomplete_probe(self):
        f = self.fake
        f.reply(["--help"], out=fixture("help-root.txt"))
        f.reply(["__complete", ""], out="serve\tx\n:1\n")
        f.reply(["__complete", "-"], out=":4\n")
        f.default = (0, "Usage:\n  leaf\n", "")
        tree = cli_discover.explore(self.ctx("cobra"), depth=1)
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.nodes[()].notes if "probe cobra" in n and "directive says Error" in n], tree.nodes[()].notes)
        self.assertNotIn("probe", tree.nodes[()].sources)
        self.assertEqual(tree.nodes[("serve",)].how, "help")                                       # the Error answer named nothing: `serve` is there because the help said so

    def test_the_implicit_help_flag_is_ignored_on_either_side_and_only_there(self):
        self.assertEqual(vars(cli_discover.flag_drift(["--help"], [])), {"in_code_only": [], "in_help_only": []})
        self.assertEqual(vars(cli_discover.flag_drift([], ["--help"])), {"in_code_only": [], "in_help_only": []})
        self.assertEqual(cli_discover.flag_drift(["--helpful", "-h"], []).in_code_only, ["--helpful", "-h"])

    def test_the_root_man_page_is_the_only_source_of_its_commands_when_nothing_else_has_them(self):
        page = cli_discover.Artifact("man", "man/shopctl.1", fixture("man-sample.1"))
        nodes, _notes = cli_discover.artifact_nodes([page], "shopctl")
        self.assertEqual([c for c, _d in nodes[()].commands], ["serve", "config"])
        self.assertEqual({n for f in nodes[()].flags for n in f.names}, {"-v", "--verbose", "-p", "--port", "--config"})
        other, _n = cli_discover.artifact_nodes([page], "othertool")
        self.assertEqual(other, {})                                                                 # a page of another program is not this CLI's
        (self.root / "man").mkdir()
        (self.root / "man" / "shopctl.1").write_text(fixture("man-sample.1"))
        self.fake.reply(["--help"], out="Usage:\n  shopctl\n")                                      # the help lists no command at all
        self.fake.default = (0, "Usage:\n  leaf\n", "")
        tree = cli_discover.explore(self.ctx(None), depth=1)
        self.assertEqual(sorted(p for p in tree.nodes if p), [("config",), ("serve",)])
        self.assertEqual({tree.nodes[("serve",)].how, tree.nodes[("config",)].how}, {"static"})
        self.assertTrue(tree.nodes[("serve",)].hidden)                                              # the man page names it, the help does not


class ArgcompleteRuns(Base):
    def test_the_argcomplete_probe_runs_through_the_runner_seam_with_its_spaces(self):
        scratch = self.run_dir / "cli" / "scratch"
        answers = {"app ": "serve%config%--verbose%-v", "app serve ": "--port%--tls-cert", "app config ": ""}
        seen = []

        class ArgFake(Fake):
            def __call__(inner, argv, **kw):
                done = Fake.__call__(inner, argv, **kw)
                call = inner.calls[-1]
                if call["words"] is not None and "_ARGCOMPLETE" in call["env"]:
                    seen.append(call)
                    (scratch / "argcomplete.out").write_text(answers.get(call["env"]["COMP_LINE"], ""))
                    return 0, "", ""
                return done

        fake = ArgFake()
        fake.reply(["--help"], out="Usage:\n  shopctl [command]\n\nAvailable Commands:\n  serve  Run\n  config  Config\n")
        fake.reply(["serve", "--help"], out="Usage:\n  shopctl serve\n")
        fake.reply(["config", "--help"], out="Usage:\n  shopctl config\n")
        with mock.patch.object(cli_discover, "RUNNER", fake):
            tree = cli_discover.explore(self.ctx("argcomplete"), depth=1)
        self.assertEqual([c["env"]["COMP_LINE"] for c in seen], ["app ", "app config ", "app serve "])      # plain spaces, one of them trailing, reached `docker run`
        self.assertEqual(seen[0]["env"]["COMP_POINT"], "4")
        self.assertEqual(seen[0]["env"]["_ARGCOMPLETE_STDOUT_FILENAME"], "/scratch/argcomplete.out")
        self.assertEqual(seen[0]["env"]["_ARGCOMPLETE_IFS"], "%")
        for call in seen:
            self.assertEqual(call["words"][1:], [])                                                     # the program is run with no argument: everything is in the environment
            self.assertEqual(call["docker"][call["docker"].index("--network") + 1], "none")
            self.assertEqual(call["docker"][:2], ["docker", "run"])
        root = tree.nodes[()]
        self.assertIn("probe", root.sources)
        self.assertEqual(root.how, "probe")
        self.assertTrue(any("--verbose" in f.names for f in root.flags))
        self.assertIn("--port", {n for f in tree.nodes[("serve",)].flags for n in f.names})
        self.assertTrue(tree.complete, [(r.path, r.notes) for r in tree.nodes.values() if r.notes])
        self.assertFalse([n for r in tree.nodes.values() for n in r.notes if "does not take this probe" in n])


class DryRun(Base):
    def test_a_dry_run_changes_nothing_on_disk_and_prints_what_a_real_run_starts_with(self):
        chowned = []
        with mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: chowned.append(uid)), mock.patch.object(provision.os, "geteuid", lambda: 0):
            self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra", "--dry-run"), 0, self.err.getvalue())
        self.assertEqual(sorted(p.name for p in (self.run_dir / "cli").iterdir()), [])
        self.assertFalse((self.run_dir / "targets").exists())
        self.assertEqual((chowned, self.fake.calls, self.notes), ([], [], []))
        lines = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertTrue(any(a.endswith("/cli/scratch:/scratch:rw") for a in lines[0]))
        self.out.truncate(0)
        self.out.seek(0)
        self.cobra()
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra"), 0, self.err.getvalue())
        first = self.fake.calls[0]["argv"]
        self.assertEqual(first, lines[0])                                                           # the first command of a real run is the first line a dry run printed
        self.assertTrue((self.run_dir / "cli/scratch").is_dir())
        self.assertTrue((self.run_dir / "targets/shopctl/shopctl").is_file())
        folder = make_project(self, {})
        binary = folder / "ast-grep"
        binary.write_text("x")
        shutil.rmtree(str(self.run_dir / "cli"))
        with mock.patch.object(provision, "bin_path", lambda *a, **k: binary):
            self.assertEqual(self.main("flags", "--run", RUN, "--source", str(self.root / "src"), "--dry-run"), 0, self.err.getvalue())
        self.assertFalse((self.run_dir / "cli").exists())                                           # `flags --dry-run` made no folder either


class DryRunFreshRun(Base):
    """Fix round 2: `state.py new-run` makes no `cli/` folder; a dry run before the first CLI command still prints what it would run, or says why not."""

    def setUp(self):
        super().setUp()
        shutil.rmtree(str(self.run_dir / "cli"))

    def test_a_dry_run_on_a_fresh_run_prints_the_commands_and_makes_nothing(self):
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra", "--dry-run"), 0, self.err.getvalue())
        lines = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(self.err.getvalue(), "")
        self.assertTrue(any(a.endswith("/cli/scratch:/scratch:rw") for a in lines[0]))
        self.assertFalse((self.run_dir / "cli").exists())
        self.assertFalse((self.run_dir / "targets").exists())
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--dry-run"), 0)            # without a framework: the help only

    def test_a_dry_run_that_cannot_build_a_command_says_so_on_stderr_and_exits_non_zero(self):
        with mock.patch.object(target_run, "argv", side_effect=ValueError("nothing runs this")):
            self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra", "--dry-run"), 4)
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn("the runner refused the command: nothing runs this", self.err.getvalue())

    def test_the_planned_scratch_folder_is_judged_by_its_path(self):
        ctx = self.ctx("cobra", dry=True)
        self.assertTrue(cli_discover.call_command(ctx, ["--help"]))
        runs = self.run_dir
        launch = ctx.launch
        for bad in (runs / "nosuchsurface" / "scratch", runs / "cli" / ".." / "x", runs / "cli" / "a b", self.root / "elsewhere" / "scratch", runs / "cli" / "-x"):
            with self.assertRaises(ValueError, msg=str(bad)):
                target_run.argv(launch, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=bad, dry_run=True)
        (runs / "cli").mkdir()
        os.symlink(str(self.root / "src"), str(runs / "cli" / "link"))
        with self.assertRaises(ValueError):
            target_run.argv(launch, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=runs / "cli" / "link" / "deep", dry_run=True)
        shutil.rmtree(str(runs / "cli"))
        os.symlink(str(self.root / "src"), str(runs / "cli"))                                          # the surface folder itself is a link
        with self.assertRaises(ValueError):
            target_run.argv(launch, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), scratch=runs / "cli" / "scratch", dry_run=True)


class PositionsOfFlagNames(Base):
    def hit(self, kind, args, parser="cobra"):
        nodes = []
        for i, a in enumerate(args):
            if i:
                nodes.append({"text": ","})
            nodes.append({"text": a})
        record = {"file": "/src/x", "range": {"start": {"line": 0}}, "metaVariables": {"single": {"KIND": {"text": kind}}, "multi": {"ARGS": nodes}}}
        return cli_discover.flag_hits(json.dumps(record), parser)

    def test_a_cobra_name_is_read_from_its_argument_position_and_a_variable_is_not_found(self):
        self.assertEqual([h["flag"] for h in self.hit("StringVar", ['&c', '"config"', '"x.yaml"', '"help"'])], ["--config"])
        self.assertEqual(self.hit("StringVar", ['&c', 'flagName', '"config.yaml"', '"help"']), [])                    # the literal after the variable is a default, not the name
        self.assertEqual(self.hit("String", ['name', '"x"', '"help"']), [])
        self.assertEqual(self.hit("String", ['name', '""', '"help"']), [])
        self.assertEqual([(h["flag"], h["aliases"]) for h in self.hit("BoolP", ['"verbose"', '"v"', 'false', '"loud"'])], [("--verbose", ["-v"])])
        self.assertEqual([(h["flag"], h["aliases"]) for h in self.hit("IntVarP", ['&p', '"port"', '"p"', '8080', '"usage"'])], [("--port", ["-p"])])
        self.assertEqual([h["flag"] for h in self.hit("Var", ['v', '"mode"', '"usage"'])], ["--mode"])
        self.assertEqual([(h["flag"], h["aliases"]) for h in self.hit("VarP", ['v', '"mode"', '"m"', '"usage"'])], [("--mode", ["-m"])])
        self.assertEqual([h["flag"] for h in self.hit("Func", ['"hook"', '"usage"', 'fn'])], ["--hook"])
        self.assertEqual([(h["flag"], h["aliases"]) for h in self.hit("StringP", ['"name"', 'short', '"usage"'])], [("--name", [])])        # a shorthand held in a variable is not found, the name is
        self.assertEqual([h["flag"] for h in self.hit("String", ['"x"', '"default"', '"usage"'])], ["-x"])             # a one-letter name is a short flag

    def test_a_commander_name_is_the_first_argument_and_only_that(self):
        self.assertEqual([(h["flag"], h["aliases"]) for h in self.hit("", ["'-p, --port <n>'", "'desc'"], "commander")], [("--port", ["-p"])])
        self.assertEqual(self.hit("", ["spelled", "'--looks-like-a-flag'"], "commander"), [])
        self.assertEqual([h["flag"] for h in self.hit("", ["'--only'"], "commander")], ["--only"])

    def test_an_argparse_call_keeps_the_positional_literals_that_are_flags_and_no_keyword_value(self):
        hits = self.hit("", ['"--port"', '"-p"', 'type=int', 'default="--not-a-flag"', 'help="--also-not"'], "argparse")
        self.assertEqual([(h["flag"], h["aliases"]) for h in hits], [("--port", ["-p"])])
        self.assertEqual(self.hit("", ['dest', '"--late"'], "argparse")[0]["flag"], "--late")
        self.assertEqual(self.hit("", ['"dir"'], "argparse"), [])


class ProbeFrameworksAreDerived(Base):
    def test_the_framework_table_of_the_probes_is_read_from_detect_not_copied(self):
        import inspect
        self.assertEqual(cli_discover.PROBE_FRAMEWORKS, {f: m for f, m in detect.CLI_DISCOVERY.items() if m in cli_discover.PROBE_MODES})
        self.assertEqual(set(cli_discover.PROBE_FRAMEWORKS), {"cobra", "argcomplete", "urfave-cli", "clap"})
        self.assertEqual(set(cli_discover.PROBE_MODES), {m for m in detect.CLI_DISCOVERY.values() if m not in ("help-only", "tui")})
        source = inspect.getsource(cli_discover)
        self.assertNotRegex(source, r'"cobra": "cobra-complete"|"urfave-cli": "urfave-completion"|"clap": "clap-registration"')


class Drift(Base):
    EXPECTED = {"argparse": {"--config", "--verbose", "-v", "--port", "-p", "--tls-cert"}, "cobra": {"--config", "--verbose", "-v", "--port", "-p", "--tls-cert", "--level"},
                "commander": {"--config", "-c", "--verbose", "-v", "--target", "--port", "-p", "--tls-cert"}}
    SOURCES = {"argparse": "cli.py", "cobra": "root.go", "commander": "index.js"}

    def hits(self, parser):
        return cli_discover.flag_hits((AST / parser / "hits.jsonl").read_text(), parser)

    def test_flag_drift_names_both_directions_and_the_code_rules_match_their_fixtures(self):
        drift = cli_discover.flag_drift({"--port", "--only-code", "--help"}, {"--port", "--only-help", "--help"})
        self.assertEqual((drift.in_code_only, drift.in_help_only), (["--only-code"], ["--only-help"]))
        self.assertEqual(vars(cli_discover.flag_drift([], [])), {"in_code_only": [], "in_help_only": []})
        for parser, expected in self.EXPECTED.items():
            hits = self.hits(parser)
            found = {n for h in hits for n in [h["flag"], *h["aliases"]]}
            self.assertEqual(found, expected, parser)                                      # the rule's output on its fixture, read as the documented shape
            self.assertEqual({h["confidence"] for h in hits}, {"medium"})
            self.assertTrue(all(h["file"] and isinstance(h["line"], int) for h in hits), parser)
            source = (AST / parser / self.SOURCES[parser]).read_text()                     # the fixture holds each of those flags, and the flags it must not give
            for name in expected:
                self.assertIn(name.lstrip("-"), source, (parser, name))
            for hidden in ("from-variable", "through-variable", "dynamic"):
                self.assertNotIn("--" + hidden, found)
            self.assertNotIn("dir", {n.lstrip("-") for n in found})                         # a positional and a name held in a variable are not flags
        # the drift of the fixture CLI against its help: the help of `help-sub.txt` shows --port, --tls-cert and --timeout, the cobra code declares --port, --tls-cert and --level
        help_flags = {n for f in cli_discover.parse_help(fixture("help-sub.txt")).flags for n in f.names}
        drift = cli_discover.flag_drift({n for h in self.hits("cobra") for n in [h["flag"], *h["aliases"]]}, help_flags)
        self.assertIn("--level", drift.in_code_only)
        self.assertIn("--timeout", drift.in_help_only)
        self.assertNotIn("--port", drift.in_code_only + drift.in_help_only)

    def test_the_rules_are_strict_yaml_with_the_fields_ast_grep_needs(self):
        files = sorted((cli_discover.RULES_DIR).glob("*.yml"))
        self.assertEqual([f.stem for f in files], ["argparse-flags", "cobra-flags", "commander-flags"])
        self.assertEqual(set(cli_discover.RULE_OF.values()), {f.stem for f in files})
        for path in files:
            doc = scope_yaml.loads(path.read_text())
            self.assertEqual(doc["id"], path.stem)
            self.assertIn(doc["language"], ("python", "go", "javascript"))
            self.assertIn("rule", doc)
            patterns = re.findall(r"pattern:\s*(.+)", path.read_text())
            self.assertTrue(patterns, path.name)
            metas = {m for p in patterns for m in re.findall(r"\$([A-Z]+)", p)}
            for constrained in (doc.get("constraints") or {}):
                self.assertIn(constrained, metas, "%s constrains a variable its pattern does not capture" % path.name)
            self.assertIn("$$$ARGS", " ".join(patterns), path.name)                         # the reader takes the names from the captured arguments
        cobra = scope_yaml.loads((cli_discover.RULES_DIR / "cobra-flags.yml").read_text())
        for kind in ("StringVarP", "BoolP", "IntVarP", "String", "Count", "DurationVar"):
            self.assertRegex(kind, cobra["constraints"]["KIND"]["regex"])
        for kind in ("Parse", "Changed", "Set", "Lookup", "Args"):
            self.assertNotRegex(kind, cobra["constraints"]["KIND"]["regex"])
        for text in ("Flags", "PersistentFlags", "LocalFlags"):
            self.assertRegex(text, cobra["constraints"]["SET"]["regex"])
        self.assertNotRegex("Flag", cobra["constraints"]["SET"]["regex"])

    def test_hits_are_read_from_the_captured_arguments_and_nothing_else(self):
        chained = {"text": "program.option('-a, --alpha').option('-b, --beta')", "file": "/src/x.js", "range": {"start": {"line": 3}},
                   "metaVariables": {"single": {}, "multi": {"ARGS": [{"text": "'-b, --beta'"}]}}}
        hits = cli_discover.flag_hits(json.dumps(chained), "commander")
        self.assertEqual([(h["flag"], h["aliases"], h["line"]) for h in hits], [("--beta", ["-b"], 4)])      # the text holds the whole chain; only the last call's arguments count
        for bad in ("not json", "{\"a\": 1} trailing", "[1,2", "{" * 5):
            with self.assertRaises(cli_discover.ParseError, msg=bad):
                cli_discover.flag_hits(bad, "argparse")
        hostile = {"text": "x", "file": "/src/x.py", "metaVariables": {"multi": {"ARGS": [{"text": "'--ok'"}, {"text": "'--$(x)'"}, {"text": "'-- '"}, {"text": "\"--\\x1b[1m\""}, {"text": "'--" + "a" * 90 + "'"}]}}}
        self.assertEqual([h["flag"] for h in cli_discover.flag_hits(json.dumps(hostile), "argparse")], ["--ok"])
        with self.assertRaises(ValueError):
            cli_discover.flag_hits("[]", "click")


class Commands(Base):
    def run_tree(self, *extra, framework="cobra"):
        return self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", framework, *extra)

    def test_tree_writes_the_document_the_app_model_reads_and_exits_zero(self):
        self.cobra()
        self.assertEqual(self.run_tree(), 0, self.err.getvalue())
        document = self.tree_doc()
        self.assertEqual(document["schema"], "deep-qa/cli-tree@1")
        self.assertEqual((document["framework"], document["mode"], document["complete"]), ("cobra", "cobra-complete", True))
        nodes = self.nodes(document)
        self.assertEqual(sorted(nodes), [(), ("completion",), ("config",), ("config", "get"), ("help",), ("serve",)])
        for node in nodes.values():
            self.assertEqual(set(node), {"path", "how", "sources", "hidden", "flags", "args", "desc", "usage", "notes"})
        self.assertEqual(nodes[("serve",)]["args"], [{"name": "dir", "required": True}, {"name": "name", "required": False}])
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["nodes"], summary["complete"]), (6, True))
        self.assertEqual(self.notes[-1][0], "cli")
        self.assertEqual(self.notes[-1][1]["scanner"], "cli-discover")
        self.assertEqual(self.notes[-1][1]["status"], "ran")
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            self.assertEqual(cli_discover.main(["--root", str(self.root), "show", "--run", RUN]), 0)
        self.assertIn("serve", shown.getvalue())
        self.assertIn("complete: yes", shown.getvalue())
        import app_model
        done = run_main(app_model, "--root", str(self.root), "import-cli-tree", "--file", str(self.run_dir / "cli/tree.json"), cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["added"], 6)
        self.assertEqual(sorted(app_model.load(self.root)["nodes"]), ["cli:ANY:/", "cli:ANY:/completion", "cli:ANY:/config", "cli:ANY:/config/get", "cli:ANY:/help", "cli:ANY:/serve"])

    def test_nothing_answering_is_exit_4_with_an_incomplete_tree_never_an_empty_cli(self):
        self.fake.default = (0, "", "")
        self.assertEqual(self.run_tree(), 4)
        document = self.tree_doc()
        self.assertFalse(document["complete"])
        self.assertTrue(document["nodes"] and document["notes"])
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        import app_model
        done = run_main(app_model, "--root", str(self.root), "import-cli-tree", "--file", str(self.run_dir / "cli/tree.json"), cwd=self.root)
        self.assertEqual(done.returncode, 5)                                                 # the app model refuses it too
        self.assertIn("not an empty CLI", done.stderr)

    def test_dry_run_prints_the_guard_commands_and_runs_nothing(self):
        self.assertEqual(self.run_tree("--dry-run"), 0, self.err.getvalue())
        self.assertEqual(self.fake.calls, [])
        lines = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)                                                       # the root: the two probes and the help
        for line in lines:
            self.assertEqual(line[line.index("--class") + 1], "observe")
        first = lines[0]
        self.assertEqual(first[first.index("--entrypoint=shopctl") + 2:], ["__complete", ""])

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "mcp:x"), 2)
        self.assertEqual(self.main("tree", "--run", RUN, "--framework", "nothing"), 2)
        self.assertEqual(self.main("tree", "--run", RUN, "--depth", "9"), 2)
        self.assertEqual(self.main("flags", "--run", RUN, "--source", "/"), 2)
        self.assertEqual(self.main("show", "--run", RUN), 4)                                  # no tree yet
        (self.run_dir / "cli/tree.json").write_text("{not json")
        self.assertEqual(self.main("show", "--run", RUN), 5)

    def test_flags_runs_the_rule_in_debian_slim_without_network_and_compares_with_the_tree(self):
        self.cobra()
        self.assertEqual(self.run_tree(), 0)
        (self.root / "cmd").mkdir()
        tools_dir = make_project(self, {})
        env = {"DEEP_QA_TOOLS_DIR": str(tools_dir)}
        binary = tools_dir / "ast-grep"
        binary.write_text("x")
        hits = (AST / "cobra" / "hits.jsonl").read_text()
        seen = []

        def runner(argv, **kw):
            seen.append(list(argv))
            if argv[:3] == ["docker", "image", "inspect"]:
                return 0, "", ""
            return 0, hits, ""

        with mock.patch.object(cli_discover, "RUNNER", runner), mock.patch.object(provision, "bin_path", lambda *a, **k: binary), mock.patch.dict(os.environ, env):
            self.assertEqual(self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "cobra"), 0, self.err.getvalue())
        scan = seen[-1]
        self.assertEqual(scan[scan.index("--network") + 1], "none")
        self.assertEqual(scan[scan.index("--entrypoint") + 1], "/tools/ast-grep")
        self.assertIn("--read-only", scan)
        self.assertTrue(any(a.endswith(":/src:ro") for a in scan))
        self.assertTrue(any(a.endswith(":/rules:ro") for a in scan))
        self.assertIn("/rules/cobra-flags.yml", scan)
        document = json.loads((self.run_dir / "cli/flags.json").read_text())
        self.assertEqual(document["schema"], "deep-qa/cli-flags@1")
        self.assertEqual({h["confidence"] for h in document["hits"]}, {"medium"})
        self.assertIn("--level", document["drift"]["in_code_only"])
        self.assertIn("--timeout", document["drift"]["in_help_only"])
        click = self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "click")
        self.assertEqual(click, 0)
        self.assertEqual(json.loads((self.run_dir / "cli/flags.json").read_text())["unsupported"][0]["framework"], "click")
        self.assertFalse(json.loads((self.run_dir / "cli/flags.json").read_text())["complete"])

    # ---- plan 6, T4, item 28: a source that no rule reads is not a source with no flags

    def builtin_project(self):
        """The demo CLI with a hand-written flag parser (`fixtures/cli/builtin-parser`), copied below the project, and a tree whose help lists its flags."""
        source = self.root / "cmd"
        shutil.copytree(FIX / "builtin-parser", source)
        self.fake.reply(["--help"], out=(FIX / "builtin-parser" / "help.txt").read_text())
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl"), 0, self.err.getvalue())
        self.out.seek(0), self.out.truncate(), self.err.seek(0), self.err.truncate()
        return source

    def run_flags(self, source, framework, hits=""):
        tools_dir = make_project(self, {})
        binary = tools_dir / "ast-grep"
        binary.write_text("x")

        def runner(argv, **kw):
            return (0, "", "") if argv[:3] == ["docker", "image", "inspect"] else (0, hits, "")

        with mock.patch.object(cli_discover, "RUNNER", runner), mock.patch.object(provision, "bin_path", lambda *a, **k: binary), \
                mock.patch.dict(os.environ, {"DEEP_QA_TOOLS_DIR": str(tools_dir)}):
            code = self.main("flags", "--run", RUN, "--source", str(source), "--framework", framework)
        return code, json.loads((self.run_dir / "cli/flags.json").read_text())

    def test_flags_with_zero_parsed_and_a_help_with_flags_is_incomplete(self):
        source = self.builtin_project()
        code, document = self.run_flags(source, "argparse")
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertEqual(document["hits"], [])
        self.assertFalse(document["complete"])
        self.assertEqual(document["reason"], "no flag was parsed: the source may use a parser this rule does not read")
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["complete"], summary["reason"]), (False, document["reason"]))
        self.assertIn("no flag was parsed", self.err.getvalue())
        # the same source with a rule that did parse flags is complete, and a help with no flag at all does not make it incomplete
        hits = (AST / "cobra" / "hits.jsonl").read_text()
        code, document = self.run_flags(source, "cobra", hits)
        self.assertEqual(document["reason"], None)
        self.assertTrue(document["complete"])
        self.fake.reply(["--help"], out="Usage: shopctl\n\nNo options.\n")
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl"), 0)
        code, document = self.run_flags(source, "argparse")
        self.assertTrue(document["complete"])
        self.assertEqual(document["reason"], None)

    def test_framework_without_a_dependency_warns_with_the_manifest_name(self):
        source = self.builtin_project()
        code, document = self.run_flags(source, "cobra")
        self.assertEqual(code, 0)
        self.assertEqual(document["warnings"], ["--framework cobra: github.com/spf13/cobra is not in go.mod: the rule may be the wrong one for this source"])
        self.assertIn("github.com/spf13/cobra is not in go.mod", self.err.getvalue())
        self.assertNotIn(str(self.root), json.dumps(document["warnings"]))
        # a manifest that names the dependency says nothing; a framework with no dependency to name (argparse) says nothing
        (source / "go.mod").write_text("module example.test/shopctl\n\ngo 1.22\n\nrequire github.com/spf13/cobra v1.8.0\n")
        self.assertEqual(self.run_flags(source, "cobra")[1]["warnings"], [])
        self.assertEqual(self.run_flags(source, "argparse")[1]["warnings"], [])
        # no manifest of the family at all is said too, and a folder whose manifest is a link is not read
        (source / "go.mod").unlink()
        self.assertEqual(self.run_flags(source, "cobra")[1]["warnings"], ["--framework cobra: no go.mod in the source, so github.com/spf13/cobra cannot be checked"])
        (source / "elsewhere.txt").write_text("module example.test/shopctl\n\ngo 1.22\n")                                  # the link points at a file that exists (a dangling link proves nothing about the rule)
        (source / "go.mod").symlink_to("elsewhere.txt")
        self.assertTrue((source / "go.mod").resolve().is_file())
        self.assertIn("go.mod", self.run_flags(source, "cobra")[1]["warnings"][0])
        # a link to a real file that does hold the dependency: the file is there, and still it is not read through the link (T4 minor)
        (source / "go.mod").unlink()
        (source / "real-go-mod.txt").write_text("module example.test/shopctl\n\ngo 1.22\n\nrequire github.com/spf13/cobra v1.8.0\n")
        (source / "go.mod").symlink_to("real-go-mod.txt")
        self.assertEqual(self.run_flags(source, "cobra")[1]["warnings"],
                         ["--framework cobra: no go.mod in the source, so github.com/spf13/cobra cannot be checked"])    # the link is no manifest, so the warning stays

    def test_the_table_and_the_order_agree_with_detect_and_the_docs(self):
        text = (PLUGIN / "skills/cli-qa/references/discovery.md").read_text()
        rows = dict(re.findall(r"^\| ([a-z-]+) \| ([a-z-]+) \|", text, re.M))
        rows.pop("Framework", None)
        self.assertEqual(rows, detect.CLI_DISCOVERY)
        self.assertEqual(set(detect.CLI_DISCOVERY.values()), set(detect.CLI_DISCOVERY_ORDER))
        self.assertEqual(len(set(detect.CLI_DISCOVERY_ORDER)), len(detect.CLI_DISCOVERY_ORDER))
        self.assertEqual(set(cli_discover.PROBE_FRAMEWORKS), {"cobra", "argcomplete", "urfave-cli", "clap"})
        for framework, mode in cli_discover.PROBE_FRAMEWORKS.items():
            self.assertEqual(detect.CLI_DISCOVERY[framework], mode)
        self.assertIn(", ".join("`%s`" % m for m in detect.CLI_DISCOVERY_ORDER), text)
        pipeline = (PLUGIN / "skills/deep-qa/references/pipeline.md").read_text()
        self.assertIn("detect.CLI_DISCOVERY_ORDER", pipeline)
        self.assertIn("`%s`" % "`, `".join(detect.CLI_DISCOVERY_ORDER), pipeline)
        # the order is a real one: each framework against every weaker one, and the same answer in any input order
        names = sorted(detect.CLI_DISCOVERY)
        for strong in names:
            for weak in names:
                a, b = detect.CLI_DISCOVERY_ORDER.index(detect.CLI_DISCOVERY[strong]), detect.CLI_DISCOVERY_ORDER.index(detect.CLI_DISCOVERY[weak])
                if a < b:
                    self.assertEqual(detect.strongest_cli_framework([weak, strong]), strong)
                    self.assertEqual(detect.strongest_cli_framework([strong, weak]), strong)
        self.assertEqual(detect.strongest_cli_framework(["cobra", "click", "ink"]), "cobra")
        self.assertEqual(detect.strongest_cli_framework(["click", "argparse", "typer"]), "argparse")      # equal modes: the name that sorts first
        self.assertEqual(detect.strongest_cli_framework(["typer", "argparse", "click"]), "argparse")
        self.assertEqual(detect.strongest_cli_framework(["ink", "yargs"]), "yargs")                       # a TUI adds no command tree: help beats it
        self.assertIsNone(detect.strongest_cli_framework(["nothing", 3]))
        self.assertIsNone(detect.strongest_cli_framework([]))
        for name in names:
            self.assertEqual(detect.strongest_cli_framework([name]), name)


class LiveRecordings(unittest.TestCase):
    """What the real argparse, argcomplete and Cobra programs of the live fixtures printed (task 19, `tests/fixtures/cli/live/`), read by the real parsers."""

    def test_the_commands_under_an_argparse_metavar_are_commands(self):             # `add_subparsers(metavar="COMMAND")`: argparse lists them one step under the bare `COMMAND` line
        root = cli_discover.parse_help((FIX / "live/help-argparse-metavar-root.txt").read_text())
        self.assertEqual([c for c, _d in root.commands], ["greet", "echo", "config", "wait", "export", "parse"])
        self.assertEqual(dict(root.commands)["config"], "read and change the demo settings")
        config = cli_discover.parse_help((FIX / "live/help-argparse-metavar-config.txt").read_text())
        self.assertEqual([c for c, _d in config.commands], ["get", "set"])
        self.assertEqual({n for f in root.flags for n in f.names}, {"-h", "--help", "--version"})

    def test_a_wrapped_description_under_a_bare_positional_is_still_not_a_command(self):
        text = "usage: p [-h] NAME\n\npositional arguments:\n  NAME\n                        the very long description that argparse wraps under the name\n\noptions:\n  -h, --help  show this help message and exit\n"
        node = cli_discover.parse_help(text)
        self.assertEqual(node.commands, [])
        self.assertIn("NAME", [p.name for p in node.positionals])

    def test_the_parsers_short_help_alias_is_no_drift_but_a_short_flag_of_a_command_without_help_is(self):
        both = {"nodes": [{"flags": [{"names": ["--help", "-h"]}, {"names": ["-h"]}, {"names": ["--shout"]}]}]}
        self.assertEqual(cli_discover._help_flag_names(both), {"--help", "--shout"})
        host = {"nodes": [{"flags": [{"names": ["--help", "-h"]}]}, {"flags": [{"names": ["-h", "--host"]}]}]}
        self.assertEqual(cli_discover._help_flag_names(host), {"--help", "-h", "--host"})        # `-h` is `--host` of the second command: it stays

    def test_the_flag_rules_leave_out_vendored_code(self):
        ctx = mock.Mock(lock=provision.load_lock(), run_id=RUN)
        made = make_project(self, {"ast-grep": "x"})                                           # the folders and the binary a command mounts exist
        (made / "src").mkdir()
        command = cli_discover.ast_command(ctx, "cobra-flags", made / "src", made / "ast-grep")
        self.assertIn("!**/vendor/**", command)
        self.assertIn("!**/node_modules/**", command)
        self.assertLess(command.index("!**/vendor/**"), command.index("/src"))

    def test_an_option_of_the_usage_line_is_never_a_positional(self):                       # argparse's `acme greet [-h] [--shout] name` (recorded live, task 19)
        usage = "acme greet [-h] [--shout] name"
        self.assertEqual(cli_discover._usage_positionals(usage), [])
        self.assertEqual([p.name for p in cli_discover._usage_positionals("acme run [-v] [--out FILE] <image> [extra]")], ["image", "extra"])
        greet = cli_discover.parse_help("usage: " + usage + "\n\npositional arguments:\n  name        who to greet\n\noptions:\n  -h, --help  show this help message and exit\n  --shout     upper-case the greeting\n")
        self.assertEqual([p.name for p in greet.positionals], ["name"])

    def test_the_program_word_of_a_usage_is_never_an_argument_and_hostile_usages_and_helps_are_bounded(self):
        self.assertEqual([p.name for p in cli_discover._usage_positionals("ACME serve NAME")], ["NAME"])          # the first word is the program, whatever it is spelled like
        self.assertEqual(cli_discover._usage_positionals("ACME"), [])
        many = "acme " + " ".join("ARG%d" % n for n in range(20000))
        self.assertEqual(len(cli_discover._usage_positionals(many)), cli_discover.MAX_ITEMS)                  # the cap holds before the list grows, not after
        self.assertEqual(cli_discover._usage_positionals("acme " + "X" * 100000), [])                          # a word over the name limit is no placeholder
        self.assertEqual([p.name for p in cli_discover._usage_positionals("acme " + "[" * 50000 + "A" + "]" * 50000)], ["A"])      # the innermost token only, read at once

        def timed(call, argument):
            best = []
            for _ in range(3):
                began = time.process_time()                                  # process time, not wall time: a second suite on the machine does not stretch one side of the ratio
                call(argument)
                best.append(time.process_time() - began)
            return min(best)
        usage = lambda n: "acme " + " ".join("NAME%d" % (i % 7) for i in range(n))
        self.assertLessEqual(timed(cli_discover._usage_positionals, usage(40000)), 9 * max(timed(cli_discover._usage_positionals, usage(10000)), 0.01))
        # the `bare_entry` path of `parse_help`: a bare positional followed by thousands of nested lines, or by lines of any other depth
        nested = lambda n: "usage: p COMMAND\n\npositional arguments:\n  COMMAND\n" + "".join("    c%d   about %d\n" % (i, i) for i in range(n))
        node = cli_discover.parse_help(nested(20000))
        self.assertEqual(len(node.commands), cli_discover.MAX_ITEMS)
        self.assertEqual(node.commands[0][0], "c0")
        self.assertLessEqual(timed(cli_discover.parse_help, nested(8000)), 9 * max(timed(cli_discover.parse_help, nested(2000)), 0.05))
        deeper = "usage: p COMMAND\n\npositional arguments:\n  COMMAND\n      far   a description that wraps\n   odd   one column too many\n"
        self.assertEqual(cli_discover.parse_help(deeper).commands, [])                                         # only the step argparse itself uses (2 columns) makes a command
        self.assertEqual(cli_discover.parse_help("usage: p\n\npositional arguments:\n    orphan   a nested line with no bare entry above it\n").commands, [])
        self.assertEqual(cli_discover.parse_help("usage: p FILE\n\npositional arguments:\n  FILE   a file\n    wrapped   text of the description\n").commands, [])        # an entry with a description on its line has no children

    def test_a_bare_upper_case_placeholder_in_a_usage_is_a_positional(self):                  # Cobra's `Use: "greet NAME"` prints `acme greet NAME [flags]`: no brackets (recorded live, task 19)
        greet = cli_discover.parse_help((FIX / "live/help-cobra-greet.txt").read_text())
        self.assertEqual([(p.name, p.required) for p in greet.positionals], [("NAME", True)])
        self.assertEqual({n for f in greet.flags for n in f.names}, {"-h", "--help", "--shout"})
        pair = cli_discover.parse_help((FIX / "live/help-cobra-config-set.txt").read_text())
        self.assertEqual([p.name for p in pair.positionals], ["KEY", "VALUE"])
        argparse_root = cli_discover.parse_help((FIX / "live/help-argparse-metavar-root.txt").read_text())
        self.assertNotIn("FLAGS", [p.name for p in argparse_root.positionals])
        for words in ("acme run [OPTIONS] IMAGE [COMMAND] [ARG...]", "acme [flags] COMMAND ...", "acme serve ARGS"):
            self.assertEqual([p.name for p in cli_discover._usage_positionals(words) if p.name in ("COMMAND", "ARGS", "OPTIONS", "FLAGS")], [], words)       # the words that name the rest of the line are no argument

    def test_the_real_output_of_the_ast_grep_rules_on_the_live_sources_is_read(self):         # `ast-grep scan -r <rule> --json=stream` 0.51.3 on the buggy argparse program and on the Cobra one
        argparse_hits = cli_discover.flag_hits((FIXTURES / "astgrep/live/hits-argparse-live.jsonl").read_text(), "argparse")
        names = {n for h in argparse_hits for n in [h["flag"], *h["aliases"]]}
        self.assertEqual(names, {"--version", "--shout", "--seconds", "--format", "--debug-dump"})
        self.assertEqual(sorted(h["flag"] for h in argparse_hits).count("--debug-dump"), 1)               # the flag whose help the program hides is declared in code
        cobra_hits = cli_discover.flag_hits((FIXTURES / "astgrep/live/hits-cobra-live.jsonl").read_text(), "cobra")
        self.assertEqual([(h["flag"], h["aliases"]) for h in cobra_hits], [("--shout", [])])
        drift = cli_discover.flag_drift(names, {"--version", "--shout", "--seconds", "--format", "--help"})
        self.assertEqual((drift.in_code_only, drift.in_help_only), (["--debug-dump"], []))

    def test_the_live_argcomplete_answer_and_the_cobra_answers_are_read(self):
        out = (FIX / "live/argcomplete-out-live.txt").read_text()
        self.assertEqual(cli_discover.parse_argcomplete(out, ifs="%"), ["-h", "--help", "--version", "greet", "echo", "config", "wait", "export", "parse"])
        root = cli_discover.parse_cobra_complete((FIX / "live/cobra-complete-root.txt").read_text(), (FIX / "live/cobra-complete-root.stderr").read_text())
        self.assertEqual([name for name, _d in root.items], ["completion", "config", "echo", "greet", "help"])
        flags = cli_discover.parse_cobra_complete((FIX / "live/cobra-complete-greet-flags.txt").read_text())
        self.assertEqual([name for name, _d in flags.items], ["--help", "-h", "--shout"])
        self.assertEqual(flags.directive, 4)


class InstallHint(Base):
    """Plan 6, task 11, T7: a `flags` run that stops on a missing ast-grep says which command installs it."""

    def test_flags_exit_4_names_the_install_command(self):
        (self.root / "cmd").mkdir()

        def missing(*_a, **_k):
            raise provision.NotInstalled("ast-grep: not installed")
        with mock.patch.object(provision, "bin_path", missing):
            self.assertEqual(self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "cobra"), 4)
        self.assertIn("provision.py install --tool ast-grep", self.err.getvalue())
        self.assertIn("human must agree", self.err.getvalue())
        self.err.truncate(0)
        self.err.seek(0)
        with mock.patch.object(cli_discover, "RUNNER", lambda argv, **kw: (1, "", "")):
            self.assertEqual(self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "cobra"), 4)
        text = self.err.getvalue()
        self.assertIn("provision.py install --tool debian-slim", text)                               # the image's own hint is kept
        self.assertEqual(text.count("provision.py install"), 1)                                     # and not doubled


if __name__ == "__main__":
    unittest.main()
